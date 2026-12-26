import asyncio
import base64
import json
import logging
import random
import re
import time
from contextlib import asynccontextmanager
from typing import Literal, Sequence

from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.types import ASGIApp, Receive, Scope, Send

from backend.config import log_redacted_summary, settings
from backend.errors import (
    RequestIDMiddleware,
    get_request_id,
    make_sse_error,
    map_upstream_code,
)
from backend.limits import ImageJobQueue, MaxBodySizeMiddleware, QueueFullError, iter_queue_with_heartbeat
from backend.observability import (
    MetricsMiddleware,
    comfy_seconds,
    configure_json_logging,
    daily_image_budget_remaining,
    format_prompt_for_log,
    gpu_seconds_total,
    queue_depth,
    refunds_total,
    render_metrics,
    safety_blocked_total,
    trial_exhausted_total,
    verify_metrics_auth,
)
from backend.providers.circuit_breaker import CircuitOpenError
from backend.providers.comfy_client import ComfyClient, ComfyExecutionError, JobState
from backend.providers.llm_router import LLMRouter
from backend.security.admin_flags import AdminFlagsStore
from backend.security.age_gate import AGE_TTL_SECONDS, AgeGate, get_age_verification_provider
from backend.security.headers import SecurityHeadersMiddleware
from backend.security.idempotency import IdempotencyStore, validate_idempotency_key
from backend.security.image_store import ImageStore
from backend.security.safety_guard import ContentMode, SafetyGuard
from backend.security.trial_manager import (
    CapacityReached,
    ConsumeReceipt,
    PowRequired,
    RateLimited,
    RedisBackend,
    ServerBusy,
    TrialExhausted,
    TrialManager,
)

configure_json_logging(settings.log_level)
logger = logging.getLogger("backend.main")

origins = list(settings.frontend_origins)

guard = SafetyGuard()
trial = TrialManager(settings)
age_gate = AgeGate(trial.secret, previous_secret=trial.previous_secret)
age_provider = get_age_verification_provider(settings.age_verification_provider)
router = LLMRouter(settings)
comfy = ComfyClient(settings)
image_store = ImageStore(settings, secret=trial.secret, previous_secret=trial.previous_secret)
image_queue = ImageJobQueue(
    max_concurrent=settings.max_concurrent_images,
    max_queue_size=settings.max_image_queue_size,
)
admin_flags = AdminFlagsStore(settings)
idempotency_store = IdempotencyStore(settings)
daily_image_budget_remaining.set(settings.global_image_budget_per_day)

ALLOWED_ASPECT_RATIOS = ("1:1", "16:9", "9:16", "4:5")
MAX_TOOL_PROMPT_LEN = 2000
MAX_TOOL_CALLS_PER_TURN = 1
STREAM_MOD_WINDOW_CHARS = 600

# Strip client-supplied tool-call/think markup and system-override markers from incoming history
_HISTORY_TAG_BLOCK_RE = re.compile(
    r"<(?:tool_call|think)\b[^>]*>.*?</(?:tool_call|think)>",
    re.I | re.S,
)
_HISTORY_STRAY_TAG_RE = re.compile(r"</?(?:tool_call|think)\b[^>]*>", re.I)
_HISTORY_SYSTEM_MARKER_RE = re.compile(
    r"(?:\[\s*SYSTEM\s*\]|<<\s*/?SYS\s*>>|<\|(?:system|im_start\|system|im_end)\|>|^\s*###\s*System\s*:)",
    re.I | re.M,
)


def sanitize_history_content(content: str) -> str:
    cleaned = _HISTORY_TAG_BLOCK_RE.sub(" ", content)
    cleaned = _HISTORY_STRAY_TAG_RE.sub(" ", cleaned)
    cleaned = _HISTORY_SYSTEM_MARKER_RE.sub(" ", cleaned)
    return cleaned.strip()


def clamp_seed(raw_seed: object) -> int:
    if isinstance(raw_seed, bool):
        return random.getrandbits(64)
    if isinstance(raw_seed, int) and 0 <= raw_seed < 2**64:
        return raw_seed
    return random.getrandbits(64)


def verify_csrf_and_origin(request: Request, allowed_origins: Sequence[str] | None = None) -> JSONResponse | None:
    """R15 CSRF + strict Origin / Sec-Fetch-Site check on state-changing endpoints."""
    rid = get_request_id()
    allowed = {o.strip().rstrip("/") for o in (origins if allowed_origins is None else allowed_origins) if o.strip()}

    fp = (request.headers.get("x-device-fp") or "").strip()
    xrw = (request.headers.get("x-requested-with") or "").strip()
    if not fp and not xrw:
        return JSONResponse(make_sse_error("ORIGIN_FORBIDDEN", rid), status_code=403)

    raw_origin = (request.headers.get("origin") or "").strip().rstrip("/")
    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()

    if raw_origin and raw_origin not in allowed:
        return JSONResponse(make_sse_error("ORIGIN_FORBIDDEN", rid), status_code=403)

    if sec_fetch_site == "cross-site":
        if not raw_origin or raw_origin not in allowed:
            return JSONResponse(make_sse_error("ORIGIN_FORBIDDEN", rid), status_code=403)

    return None


class CSRFOriginMiddleware:
    """Pure ASGI middleware enforcing R15 CSRF + Origin checks on state-changing HTTP methods."""

    _MUTATING = frozenset({"POST", "PUT", "PATCH", "DELETE"})
    _EXEMPT_PATHS = frozenset({"/admin/flags"})

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope.get("method", "").upper() not in self._MUTATING
            or scope.get("path") in self._EXEMPT_PATHS
        ):
            await self.app(scope, receive, send)
            return

        req = Request(scope)
        err = verify_csrf_and_origin(req)
        if err is not None:
            await err(scope, receive, send)
            return
        await self.app(scope, receive, send)


@asynccontextmanager
async def lifespan(app: FastAPI):
    summary = log_redacted_summary(settings, logger)
    print(
        f"[boot] env={summary['env']} provider={router.provider} origins={origins} "
        f"moderation_stage2={summary['moderation_stage2']}"
    )
    yield


app = FastAPI(title="Grok-Style Open Assistant", lifespan=lifespan)
app.add_middleware(CSRFOriginMiddleware)
app.add_middleware(
    MaxBodySizeMiddleware,
    max_body_bytes=settings.max_body_bytes,
    body_read_timeout_s=settings.body_read_timeout_s,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=[
        "Content-Type",
        "X-Device-FP",
        "X-Requested-With",
        "X-Age-Token",
        "X-PoW-Challenge",
        "X-PoW-Solution",
        "Idempotency-Key",
        "Authorization",
        "X-Request-ID",
    ],
    expose_headers=["X-Request-ID"],
)
app.add_middleware(MetricsMiddleware)
app.add_middleware(RequestIDMiddleware)
app.add_middleware(SecurityHeadersMiddleware, get_settings=lambda: settings)


class Msg(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=8000)


class ChatRequest(BaseModel):
    messages: list[Msg] = Field(min_length=1, max_length=40)
    content_mode: ContentMode = "standard"
    aspect_ratio: Literal["1:1", "16:9", "9:16", "4:5"] = "1:1"
    seed: int | None = Field(default=None, ge=0, lt=2**64)
    pow_challenge: str | None = Field(default=None, max_length=256)
    pow_solution: str | None = Field(default=None, max_length=128)


class AgeConfirmRequest(BaseModel):
    confirm18: bool
    website: str | None = None


class AdminFlagsPatch(BaseModel):
    images_disabled: bool | None = None
    unfiltered_disabled: bool | None = None
    maintenance_mode: bool | None = None


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def exhausted(e: TrialExhausted) -> JSONResponse:
    rid = get_request_id()
    trial_exhausted_total.labels(kind=e.cost_type).inc()
    return JSONResponse(
        {
            "error": "TRIAL_EXHAUSTED",
            "reset_in_seconds": e.reset_in_seconds,
            "kind": e.cost_type,
            "request_id": rid,
        },
        status_code=429,
    )


def copy_cookies(src: Response, dst: Response) -> None:
    for k, v in src.raw_headers:
        if k.lower() == b"set-cookie":
            dst.raw_headers.append((k, v))


@app.get("/api/health")
async def health():
    return {"ok": True, "provider": router.provider}


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/readyz")
async def readyz():
    checks: dict[str, dict] = {}
    ready = True

    # 1. Redis check (if configured)
    if isinstance(trial.backend, RedisBackend) or settings.redis_url:
        redis_ok = False
        redis_detail: dict[str, object] = {"configured": True}
        if isinstance(trial.backend, RedisBackend):
            redis_ok = await trial.backend.ping()
            redis_detail["ok"] = redis_ok
            if redis_ok:
                try:
                    cfg_map = await trial.backend._r.config_get("maxmemory-policy")
                    policy = None
                    if isinstance(cfg_map, dict):
                        policy = cfg_map.get("maxmemory-policy")
                    if policy:
                        redis_detail["maxmemory_policy"] = policy
                        if policy not in ("noeviction", "volatile-ttl"):
                            redis_detail["maxmemory_policy_warning"] = (
                                f"Redis maxmemory-policy is {policy!r}; recommended 'noeviction' or 'volatile-ttl' "
                                "to avoid silently evicting quota keys."
                            )
                except Exception:
                    redis_detail["maxmemory_policy"] = "unavailable"
        else:
            redis_detail["ok"] = False
        checks["redis"] = redis_detail
        if not redis_ok:
            ready = False
    else:
        checks["redis"] = {"configured": False, "ok": True, "backend": "memory"}

    # 2. LLM provider readiness
    llm_ok, llm_detail = await router.health()
    checks["llm"] = {"ok": llm_ok, **llm_detail}
    if not llm_ok:
        ready = False

    # 3. ComfyUI /system_stats reachability
    comfy_ok, comfy_info = await comfy.health()
    checks["comfyui"] = {
        "ok": comfy_ok,
        "detail": comfy_info,
        "circuit_state": comfy.breaker.state.value,
    }
    if not comfy_ok:
        ready = False

    # 4. Moderation stage 2 state (Decision 5)
    if settings.moderation_model:
        checks["moderation_stage2"] = {"status": "enabled", "model": settings.moderation_model}
    else:
        checks["moderation_stage2"] = {"status": "disabled"}

    payload = {
        "status": "ready" if ready else "not_ready",
        "checks": checks,
    }
    return JSONResponse(payload, status_code=200 if ready else 503)


@app.get("/metrics")
async def metrics(request: Request):
    rid = get_request_id()
    if not verify_metrics_auth(request, settings):
        return JSONResponse(make_sse_error("FORBIDDEN", rid), status_code=403)
    body, content_type = render_metrics()
    return Response(content=body, media_type=content_type)


@app.get("/admin/flags")
async def get_admin_flags(request: Request):
    rid = get_request_id()
    ok, status_code, err_code, retry_after = admin_flags.authorize_request(request, settings)
    if not ok:
        headers = {"Retry-After": str(retry_after)} if retry_after else None
        extra = {"retry_after_s": retry_after} if retry_after else None
        return JSONResponse(make_sse_error(err_code, rid, extra=extra), status_code=status_code, headers=headers)
    state = await admin_flags.get_flags()
    return JSONResponse({"flags": state.to_dict(), "request_id": rid})


@app.post("/admin/flags")
async def post_admin_flags(body: AdminFlagsPatch, request: Request):
    rid = get_request_id()
    ok, status_code, err_code, retry_after = admin_flags.authorize_request(request, settings)
    if not ok:
        headers = {"Retry-After": str(retry_after)} if retry_after else None
        extra = {"retry_after_s": retry_after} if retry_after else None
        return JSONResponse(make_sse_error(err_code, rid, extra=extra), status_code=status_code, headers=headers)
    state = await admin_flags.update_flags(body.model_dump(exclude_none=True))
    logger.warning("admin_flags_updated", extra={"flags": state.to_dict()})
    return JSONResponse({"flags": state.to_dict(), "request_id": rid})


@app.get("/api/image/{image_id}")
async def get_signed_image(image_id: str, exp: str | None = None, sig: str | None = None):
    rid = get_request_id()
    status, data = await image_store.get_verified(image_id, exp, sig)
    if status == "forbidden":
        return JSONResponse(make_sse_error("FORBIDDEN", rid), status_code=403)
    if status == "not_found" or data is None:
        return JSONResponse(make_sse_error("NOT_FOUND", rid), status_code=404)
    return Response(
        content=data,
        media_type="image/png",
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/trial")
async def trial_status(request: Request):
    rid = get_request_id()
    try:
        await trial.check_subnet_rate_limit(request, "trial")
    except RateLimited as e:
        return JSONResponse(
            make_sse_error("RATE_LIMITED", rid, extra={"retry_after_s": e.retry_after_s}),
            status_code=429,
            headers={"Retry-After": str(e.retry_after_s)},
        )
    except ServerBusy as e:
        return JSONResponse(
            make_sse_error("SERVER_BUSY", rid, extra={"retry_after_s": e.retry_after_s}),
            status_code=503,
            headers={"Retry-After": str(e.retry_after_s)},
        )

    tmp = Response()
    tid, trial_token = trial.ensure_tid_and_token(request, tmp)
    try:
        st = await trial.peek_for_tid(tid, request)
    except ServerBusy as e:
        return JSONResponse(
            make_sse_error("SERVER_BUSY", rid, extra={"retry_after_s": e.retry_after_s}),
            status_code=503,
            headers={"Retry-After": str(e.retry_after_s)},
        )

    payload = st.to_dict()
    payload["trial_token"] = trial_token
    pow_challenge = trial.issue_pow_challenge(tid)
    if pow_challenge is not None:
        payload["pow"] = pow_challenge
    res = JSONResponse(payload)
    copy_cookies(tmp, res)
    return res


@app.post("/api/age-confirm")
async def age_confirm(body: AgeConfirmRequest, request: Request):
    csrf_err = verify_csrf_and_origin(request)
    if csrf_err is not None:
        return csrf_err

    rid = get_request_id()
    flags = await admin_flags.get_flags()
    if flags.maintenance_mode:
        return JSONResponse(
            make_sse_error("SERVER_BUSY", rid, extra={"reason": "maintenance", "retry_after_s": 60}),
            status_code=503,
            headers={"Retry-After": "60"},
        )
    if flags.unfiltered_disabled:
        return JSONResponse(
            make_sse_error("SERVER_BUSY", rid, extra={"reason": "unfiltered_disabled"}),
            status_code=503,
        )

    verified, reason_code = await age_provider.verify(request, body.model_dump())
    if not verified:
        return JSONResponse(make_sse_error(reason_code, rid), status_code=400)
    tmp = Response()
    tid, trial_token = trial.ensure_tid_and_token(request, tmp)
    token = age_gate.issue_token(tid)
    age_gate.set_cookie(
        tmp,
        token,
        secure=settings.cookie_secure,
        cross_site=settings.cookie_cross_site,
    )
    res = JSONResponse(
        {
            "ok": True,
            "age_token": token,
            "trial_token": trial_token,
            "expires_in": AGE_TTL_SECONDS,
            "provider": age_provider.provider_name,
            "request_id": rid,
        }
    )
    copy_cookies(tmp, res)
    return res


@app.post("/api/chat")
async def chat(body: ChatRequest, request: Request):
    csrf_err = verify_csrf_and_origin(request)
    if csrf_err is not None:
        return csrf_err

    rid = get_request_id()

    # Phase F: Admin kill switch — maintenance mode
    flags = await admin_flags.get_flags()
    if flags.maintenance_mode:
        return JSONResponse(
            make_sse_error("SERVER_BUSY", rid, extra={"reason": "maintenance", "retry_after_s": 60}),
            status_code=503,
            headers={"Retry-After": "60"},
        )

    # Phase F: Validate optional Idempotency-Key header
    try:
        idem_key = validate_idempotency_key(request.headers.get("idempotency-key"))
    except ValueError:
        return JSONResponse(make_sse_error("BAD_REQUEST", rid), status_code=400)

    try:
        await trial.check_subnet_rate_limit(request, "chat")
    except RateLimited as e:
        return JSONResponse(
            make_sse_error("RATE_LIMITED", rid, extra={"retry_after_s": e.retry_after_s}),
            status_code=429,
            headers={"Retry-After": str(e.retry_after_s)},
        )
    except ServerBusy as e:
        return JSONResponse(
            make_sse_error("SERVER_BUSY", rid, extra={"retry_after_s": e.retry_after_s}),
            status_code=503,
            headers={"Retry-After": str(e.retry_after_s)},
        )

    tmp = Response()
    existing_tid = trial.read_tid(request)
    tid, trial_token = trial.ensure_tid_and_token(request, tmp)

    # R3: Optional Proof-of-Work challenge for first request of a new tid
    if trial.pow_difficulty > 0:
        pow_challenge = request.headers.get("x-pow-challenge") or body.pow_challenge
        pow_solution = request.headers.get("x-pow-solution") or body.pow_solution
        try:
            await trial.require_pow_if_needed(tid, pow_challenge, pow_solution)
        except PowRequired as e:
            err_payload = make_sse_error("POW_REQUIRED", rid)
            err_payload["pow"] = {"challenge": e.challenge, "difficulty": e.difficulty}
            res = JSONResponse(err_payload, status_code=428)
            copy_cookies(tmp, res)
            return res
        except ServerBusy as e:
            return JSONResponse(
                make_sse_error("SERVER_BUSY", rid, extra={"retry_after_s": e.retry_after_s}),
                status_code=503,
                headers={"Retry-After": str(e.retry_after_s)},
            )

    # R2 + Phase F: Server-side age gate + unfiltered_disabled kill switch
    effective_mode: ContentMode = body.content_mode
    if effective_mode == "unfiltered_18_plus":
        if flags.unfiltered_disabled or not existing_tid or not age_gate.is_verified(request, existing_tid):
            effective_mode = "standard"

    _, ident, net_digest = trial.identity_for_tid(tid, request)

    # Phase F: Idempotency check BEFORE consuming credits
    if idem_key is not None:
        idem_res = await idempotency_store.begin(ident, idem_key)
        if idem_res.status == "in_flight":
            res = JSONResponse(make_sse_error("IDEMPOTENCY_CONFLICT", rid), status_code=409)
            copy_cookies(tmp, res)
            return res
        if idem_res.status == "completed" and idem_res.cached_events is not None:
            cached = list(idem_res.cached_events)

            async def replay_gen():
                for frame in cached:
                    yield frame

            res = StreamingResponse(
                replay_gen(),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                    "Connection": "keep-alive",
                    "X-Idempotent-Replay": "true",
                },
            )
            copy_cookies(tmp, res)
            return res

    try:
        status, _ = await trial.consume_for_identity(tid, ident, net_digest, "chat")
    except TrialExhausted as e:
        if idem_key is not None:
            await idempotency_store.release(ident, idem_key)
        res = exhausted(e)
        copy_cookies(tmp, res)
        return res
    except ServerBusy as e:
        if idem_key is not None:
            await idempotency_store.release(ident, idem_key)
        res = JSONResponse(
            make_sse_error("SERVER_BUSY", rid, extra={"retry_after_s": e.retry_after_s}),
            status_code=503,
            headers={"Retry-After": str(e.retry_after_s)},
        )
        copy_cookies(tmp, res)
        return res

    # R4: Validate EVERY message in history (both user and assistant turns are untrusted)
    sanitized_history: list[dict[str, str]] = []
    history_block_code: str | None = None
    support_reply: str | None = None

    for idx, msg in enumerate(body.messages):
        decision_raw = guard.evaluate(msg.content, effective_mode)
        if decision_raw.action == "block":
            history_block_code = decision_raw.error_code or "SAFETY_BLOCKED"
            safety_blocked_total.labels(rule=decision_raw.category or history_block_code).inc()
            break
        if decision_raw.action == "support" and msg.role == "user" and idx == len(body.messages) - 1:
            support_reply = decision_raw.support_message

        cleaned_content = sanitize_history_content(msg.content)
        if cleaned_content != msg.content:
            decision_clean = guard.evaluate(cleaned_content, effective_mode)
            if decision_clean.action == "block":
                history_block_code = decision_clean.error_code or "SAFETY_BLOCKED"
                safety_blocked_total.labels(rule=decision_clean.category or history_block_code).inc()
                break
        sanitized_history.append({"role": msg.role, "content": cleaned_content})

    last_user = next((m["content"] for m in reversed(sanitized_history) if m["role"] == "user"), "")
    logger.info(
        "chat_request_accepted",
        extra={
            "effective_mode": effective_mode,
            "provider": router.provider,
            **format_prompt_for_log(last_user, log_prompts=settings.log_prompts),
        },
    )

    async def gen():
        recorded_frames: list[str] = []
        completed_cleanly = False

        def emit(event: str, data: dict) -> str:
            frame = sse(event, data)
            if idem_key is not None:
                recorded_frames.append(frame)
            return frame

        try:
            async with asyncio.timeout(settings.request_deadline_s):
                yield emit(
                    "session",
                    {
                        "trial": status.to_dict(),
                        "trial_token": trial_token,
                        "provider": router.provider,
                        "effective_content_mode": effective_mode,
                        "request_id": rid,
                    },
                )
                if history_block_code is not None:
                    yield emit("error", make_sse_error(history_block_code, rid))
                    yield emit("done", {})
                    completed_cleanly = True
                    return

                if support_reply is not None:
                    yield emit("token", {"text": support_reply})
                    yield emit("done", {})
                    completed_cleanly = True
                    return

                tool_call: dict | None = None
                tool_call_count = 0
                token_window = ""
                think_window = ""

                async for ev in router.stream_chat_or_tool(sanitized_history, effective_mode):
                    if await request.is_disconnected():
                        return
                    t = ev["type"]
                    if t == "token":
                        chunk_text = str(ev.get("text") or "")
                        token_window = (token_window + chunk_text)[-STREAM_MOD_WINDOW_CHARS:]
                        out_dec = guard.evaluate(token_window, effective_mode)
                        if out_dec.action == "block":
                            safety_blocked_total.labels(rule=out_dec.category or "stream_output").inc()
                            logger.warning("stream_output_blocked", extra={"category": out_dec.category})
                            yield emit("error", make_sse_error(out_dec.error_code or "SAFETY_BLOCKED", rid))
                            yield emit("done", {})
                            completed_cleanly = True
                            return
                        yield emit("token", {"text": chunk_text})
                    elif t == "thinking":
                        chunk_text = str(ev.get("text") or "")
                        think_window = (think_window + chunk_text)[-STREAM_MOD_WINDOW_CHARS:]
                        out_dec = guard.evaluate(think_window, effective_mode)
                        if out_dec.action == "block":
                            safety_blocked_total.labels(rule=out_dec.category or "stream_thinking").inc()
                            logger.warning("stream_thinking_blocked", extra={"category": out_dec.category})
                            yield emit("error", make_sse_error(out_dec.error_code or "SAFETY_BLOCKED", rid))
                            yield emit("done", {})
                            completed_cleanly = True
                            return
                        yield emit("thinking", {"text": chunk_text})
                    elif t == "tool_call":
                        # R4: Ignore any tool other than generate_visual_asset; cap to 1 tool call per turn
                        if ev.get("name") == "generate_visual_asset" and tool_call_count < MAX_TOOL_CALLS_PER_TURN:
                            args = ev.get("arguments")
                            if isinstance(args, dict):
                                tool_call = args
                                tool_call_count += 1
                    elif t == "error":
                        raw_code = str(ev.get("code") or "UPSTREAM_LLM_ERROR")
                        logger.error("upstream_llm_error", extra={"code": raw_code, "detail": ev.get("message")})
                        yield emit("error", make_sse_error(map_upstream_code(raw_code), rid))
                        yield emit("done", {})
                        completed_cleanly = True
                        return

                if tool_call is not None:
                    # Phase F: Admin kill switch — images_disabled (no image credit charged)
                    live_flags = await admin_flags.get_flags()
                    if live_flags.images_disabled:
                        yield emit("error", make_sse_error("IMAGES_DISABLED", rid))
                        yield emit("done", {})
                        completed_cleanly = True
                        return

                    prompt = str(tool_call.get("prompt") or last_user).strip()[:MAX_TOOL_PROMPT_LEN]
                    ar = tool_call.get("aspect_ratio")
                    ar = ar if ar in ALLOWED_ASPECT_RATIOS else body.aspect_ratio
                    raw_seed = body.seed if body.seed is not None else tool_call.get("seed")
                    seed = clamp_seed(raw_seed)

                    # R4: Moderate final tool prompt with stage 1 + optional stage 2 BEFORE tool_start
                    s1 = guard.evaluate(prompt, effective_mode, is_image_intent=True)
                    if s1.action != "allow":
                        safety_blocked_total.labels(rule=s1.category or "image_prompt_s1").inc()
                        yield emit("error", make_sse_error(s1.error_code or "SAFETY_BLOCKED", rid))
                        yield emit("done", {})
                        completed_cleanly = True
                        return
                    s2 = await guard.check_stage2(prompt, effective_mode)
                    if s2.action != "allow":
                        safety_blocked_total.labels(rule=s2.category or "image_prompt_s2").inc()
                        yield emit("error", make_sse_error(s2.error_code or "SAFETY_BLOCKED", rid))
                        yield emit("done", {})
                        completed_cleanly = True
                        return

                    # Phase F: Fast-fail before queuing/charging if ComfyUI breaker is open
                    if comfy.breaker.is_open:
                        yield emit(
                            "error",
                            make_sse_error(
                                "CIRCUIT_OPEN",
                                rid,
                                extra={"retry_after_s": max(1, int(comfy.breaker.retry_after_s()) + 1)},
                            ),
                        )
                        yield emit("done", {})
                        completed_cleanly = True
                        return

                    q: asyncio.Queue = asyncio.Queue()
                    job_state = JobState()
                    client_disconnected = False

                    async def _shielded_refund(rcpt: ConsumeReceipt | None) -> None:
                        if rcpt is None:
                            return
                        refund_task = asyncio.create_task(trial.refund(rcpt))
                        try:
                            removed = await asyncio.shield(refund_task)
                            if removed:
                                refunds_total.inc()
                        except asyncio.CancelledError:
                            try:
                                removed = await asyncio.wait_for(refund_task, timeout=5.0)
                                if removed:
                                    refunds_total.inc()
                            except Exception:
                                pass
                            raise

                    async def cb(v: int, m: int) -> None:
                        await q.put(("progress", {"value": v, "max": m}))

                    async def run() -> None:
                        receipt: ConsumeReceipt | None = None
                        try:
                            async with image_queue.acquire(ident):
                                queue_depth.set(image_queue.running_count + image_queue.queued_count)
                                try:
                                    st2, receipt = await trial.consume_for_identity(tid, ident, net_digest, "image")
                                except TrialExhausted as e:
                                    trial_exhausted_total.labels(kind=e.cost_type).inc()
                                    await q.put(
                                        (
                                            "error",
                                            make_sse_error(
                                                "TRIAL_EXHAUSTED",
                                                rid,
                                                extra={"reset_in_seconds": e.reset_in_seconds},
                                            ),
                                        )
                                    )
                                    return
                                except CapacityReached as e:
                                    daily_image_budget_remaining.set(0)
                                    await q.put(
                                        (
                                            "error",
                                            make_sse_error(
                                                "CAPACITY_REACHED",
                                                rid,
                                                extra={"reset_in_seconds": e.reset_in_seconds},
                                            ),
                                        )
                                    )
                                    return
                                except ServerBusy as e:
                                    await q.put(
                                        (
                                            "error",
                                            make_sse_error(
                                                "SERVER_BUSY",
                                                rid,
                                                extra={"retry_after_s": e.retry_after_s},
                                            ),
                                        )
                                    )
                                    return

                                await q.put(
                                    (
                                        "tool_start",
                                        {
                                            "name": "generate_visual_asset",
                                            "prompt": prompt,
                                            "aspect_ratio": ar,
                                            "seed": seed,
                                        },
                                    )
                                )
                                t0 = time.monotonic()
                                try:
                                    if "generate_image" in getattr(comfy, "__dict__", {}):
                                        data_url, s, w, h = await comfy.generate_image(prompt, ar, seed, cb)
                                        raw_b64 = data_url.split(",", 1)[1] if "," in data_url else data_url
                                        png_bytes = base64.b64decode(raw_b64)
                                    else:
                                        png_bytes, s, w, h = await comfy.generate_image_bytes(
                                            prompt,
                                            ar,
                                            seed,
                                            cb,
                                            job_state=job_state,
                                        )
                                    elapsed = max(0.0, time.monotonic() - t0)
                                    comfy_seconds.observe(elapsed)
                                    gpu_seconds_total.inc(elapsed)
                                    img_payload: dict = {
                                        "seed": s,
                                        "width": w,
                                        "height": h,
                                        "prompt": prompt,
                                        "aspect_ratio": ar,
                                        "mime": "image/png",
                                        "trial": st2.to_dict(),
                                    }
                                    if settings.image_delivery == "url":
                                        _, signed_url = await image_store.store_and_sign(
                                            png_bytes,
                                            ttl_s=settings.image_url_ttl_s,
                                        )
                                        img_payload["delivery"] = "url"
                                        img_payload["image_url"] = signed_url
                                        img_payload["image"] = signed_url
                                    else:
                                        b64 = base64.b64encode(png_bytes).decode("ascii")
                                        img_payload["delivery"] = "inline"
                                        img_payload["image_b64"] = b64
                                        img_payload["image"] = f"data:image/png;base64,{b64}"
                                    receipt = None
                                    await q.put(("image_complete", img_payload))
                                except CircuitOpenError as e:
                                    if receipt is not None:
                                        await _shielded_refund(receipt)
                                        receipt = None
                                    await q.put(
                                        (
                                            "error",
                                            make_sse_error(
                                                "CIRCUIT_OPEN",
                                                rid,
                                                extra={"retry_after_s": max(1, int(e.retry_after_s) + 1)},
                                            ),
                                        )
                                    )
                                except asyncio.CancelledError:
                                    # R6 refund policy: refund if client disconnected BEFORE executing,
                                    # do NOT refund if disconnected mid-render (after executing began).
                                    if receipt is not None and (not client_disconnected or not job_state.started_executing):
                                        await _shielded_refund(receipt)
                                        receipt = None
                                    raise
                                except ComfyExecutionError as e:
                                    # R6 refund policy: upstream error or timeout ALWAYS refunds image credit.
                                    if receipt is not None:
                                        await _shielded_refund(receipt)
                                        receipt = None
                                    logger.error("comfy_execution_error", extra={"err": str(e)})
                                    await q.put(("error", make_sse_error("UPSTREAM_IMAGE_ERROR", rid)))
                                except Exception as e:
                                    if receipt is not None:
                                        await _shielded_refund(receipt)
                                        receipt = None
                                    logger.exception("comfy_unexpected_error", extra={"err": str(e)})
                                    await q.put(("error", make_sse_error("UPSTREAM_IMAGE_ERROR", rid)))
                        except QueueFullError as e:
                            await q.put(
                                (
                                    "error",
                                    make_sse_error(
                                        "QUEUE_FULL",
                                        rid,
                                        extra={"retry_after_s": e.retry_after_s},
                                    ),
                                )
                            )
                        finally:
                            queue_depth.set(image_queue.running_count + image_queue.queued_count)
                            await q.put(None)

                    task = asyncio.create_task(run())

                    async def _watch_disconnect() -> None:
                        nonlocal client_disconnected
                        while not task.done():
                            if await request.is_disconnected():
                                client_disconnected = True
                                task.cancel()
                                return
                            await asyncio.sleep(0.1)

                    watcher = asyncio.create_task(_watch_disconnect())
                    try:
                        async for ev_name, ev_data in iter_queue_with_heartbeat(q, heartbeat_s=settings.sse_heartbeat_s):
                            if await request.is_disconnected():
                                client_disconnected = True
                                return
                            if ev_name == "__heartbeat__":
                                yield ": heartbeat\n\n"
                            else:
                                yield emit(ev_name, ev_data)
                    finally:
                        watcher.cancel()
                        if not task.done():
                            try:
                                if await request.is_disconnected():
                                    client_disconnected = True
                            except Exception:
                                pass
                            task.cancel()
                        try:
                            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=6.0)
                        except Exception:
                            pass
            completed_cleanly = True
        except TimeoutError:
            logger.warning("chat_request_deadline_exceeded", extra={"deadline_s": settings.request_deadline_s})
            yield emit("error", make_sse_error("REQUEST_TIMEOUT", rid))
        except Exception as e:
            logger.exception("chat_stream_internal_error", extra={"err": str(e)})
            yield emit("error", make_sse_error("INTERNAL_ERROR", rid))
        finally:
            if idem_key is not None:
                if completed_cleanly:
                    # Include the final done event in the cached replay
                    await idempotency_store.complete(ident, idem_key, recorded_frames + [sse("done", {})])
                else:
                    await idempotency_store.release(ident, idem_key)
        yield sse("done", {})

    res = StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )
    copy_cookies(tmp, res)
    return res
