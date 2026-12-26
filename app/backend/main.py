import asyncio
import base64
import json
import logging
import random
import re
from contextlib import asynccontextmanager
from typing import Literal, Sequence

from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI, Request, Response
from starlette.types import ASGIApp, Receive, Scope, Send
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from backend.config import log_redacted_summary, settings
from backend.errors import (
    RequestIDMiddleware,
    get_request_id,
    make_sse_error,
    map_upstream_code,
)
from backend.limits import ImageJobQueue, MaxBodySizeMiddleware, QueueFullError, iter_queue_with_heartbeat
from backend.providers.comfy_client import ComfyClient, ComfyExecutionError, JobState
from backend.providers.llm_router import LLMRouter
from backend.security.age_gate import AGE_TTL_SECONDS, AgeGate, get_age_verification_provider
from backend.security.headers import SecurityHeadersMiddleware
from backend.security.image_store import ImageStore
from backend.security.safety_guard import ContentMode, SafetyGuard
from backend.security.trial_manager import (
    CapacityReached,
    ConsumeReceipt,
    PowRequired,
    RateLimited,
    ServerBusy,
    TrialExhausted,
    TrialManager,
)

logger = logging.getLogger("backend.main")

origins = list(settings.frontend_origins)

guard = SafetyGuard()
trial = TrialManager(settings)
age_gate = AgeGate(trial.secret, previous_secret=trial.previous_secret)
age_provider = get_age_verification_provider(settings.age_verification_provider)
router = LLMRouter()
comfy = ComfyClient(settings)
image_store = ImageStore(settings, secret=trial.secret, previous_secret=trial.previous_secret)
image_queue = ImageJobQueue(
    max_concurrent=settings.max_concurrent_images,
    max_queue_size=settings.max_image_queue_size,
)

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

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method", "").upper() not in self._MUTATING:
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
        "Authorization",
        "X-Request-ID",
    ],
    expose_headers=["X-Request-ID"],
)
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


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def exhausted(e: TrialExhausted) -> JSONResponse:
    rid = get_request_id()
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

    # R2: Server-side age gate — silently downgrade unfiltered_18_plus without valid age_ok token bound to tid
    effective_mode: ContentMode = body.content_mode
    if effective_mode == "unfiltered_18_plus":
        if not existing_tid or not age_gate.is_verified(request, existing_tid):
            effective_mode = "standard"

    _, ident, net_digest = trial.identity_for_tid(tid, request)
    try:
        status, _ = await trial.consume_for_identity(tid, ident, net_digest, "chat")
    except TrialExhausted as e:
        res = exhausted(e)
        copy_cookies(tmp, res)
        return res
    except ServerBusy as e:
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
            break
        if decision_raw.action == "support" and msg.role == "user" and idx == len(body.messages) - 1:
            support_reply = decision_raw.support_message

        cleaned_content = sanitize_history_content(msg.content)
        if cleaned_content != msg.content:
            decision_clean = guard.evaluate(cleaned_content, effective_mode)
            if decision_clean.action == "block":
                history_block_code = decision_clean.error_code or "SAFETY_BLOCKED"
                break
        sanitized_history.append({"role": msg.role, "content": cleaned_content})

    last_user = next((m["content"] for m in reversed(sanitized_history) if m["role"] == "user"), "")

    async def gen():
        try:
            async with asyncio.timeout(settings.request_deadline_s):
                yield sse(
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
                    yield sse("error", make_sse_error(history_block_code, rid))
                    yield sse("done", {})
                    return

                if support_reply is not None:
                    yield sse("token", {"text": support_reply})
                    yield sse("done", {})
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
                            logger.warning("stream_output_blocked rid=%s category=%s", rid, out_dec.category)
                            yield sse("error", make_sse_error(out_dec.error_code or "SAFETY_BLOCKED", rid))
                            yield sse("done", {})
                            return
                        yield sse("token", {"text": chunk_text})
                    elif t == "thinking":
                        chunk_text = str(ev.get("text") or "")
                        think_window = (think_window + chunk_text)[-STREAM_MOD_WINDOW_CHARS:]
                        out_dec = guard.evaluate(think_window, effective_mode)
                        if out_dec.action == "block":
                            logger.warning("stream_thinking_blocked rid=%s category=%s", rid, out_dec.category)
                            yield sse("error", make_sse_error(out_dec.error_code or "SAFETY_BLOCKED", rid))
                            yield sse("done", {})
                            return
                        yield sse("thinking", {"text": chunk_text})
                    elif t == "tool_call":
                        # R4: Ignore any tool other than generate_visual_asset; cap to 1 tool call per turn
                        if ev.get("name") == "generate_visual_asset" and tool_call_count < MAX_TOOL_CALLS_PER_TURN:
                            args = ev.get("arguments")
                            if isinstance(args, dict):
                                tool_call = args
                                tool_call_count += 1
                    elif t == "error":
                        raw_code = str(ev.get("code") or "UPSTREAM_LLM_ERROR")
                        logger.error("upstream_llm_error rid=%s code=%s detail=%s", rid, raw_code, ev.get("message"))
                        yield sse("error", make_sse_error(map_upstream_code(raw_code), rid))
                        yield sse("done", {})
                        return

                if tool_call is not None:
                    prompt = str(tool_call.get("prompt") or last_user).strip()[:MAX_TOOL_PROMPT_LEN]
                    ar = tool_call.get("aspect_ratio")
                    ar = ar if ar in ALLOWED_ASPECT_RATIOS else body.aspect_ratio
                    raw_seed = body.seed if body.seed is not None else tool_call.get("seed")
                    seed = clamp_seed(raw_seed)

                    # R4: Moderate final tool prompt with stage 1 + optional stage 2 BEFORE tool_start
                    s1 = guard.evaluate(prompt, effective_mode, is_image_intent=True)
                    if s1.action != "allow":
                        yield sse("error", make_sse_error(s1.error_code or "SAFETY_BLOCKED", rid))
                        yield sse("done", {})
                        return
                    s2 = await guard.check_stage2(prompt, effective_mode)
                    if s2.action != "allow":
                        yield sse("error", make_sse_error(s2.error_code or "SAFETY_BLOCKED", rid))
                        yield sse("done", {})
                        return

                    q: asyncio.Queue = asyncio.Queue()
                    job_state = JobState()
                    client_disconnected = False

                    async def _shielded_refund(rcpt: ConsumeReceipt | None) -> None:
                        if rcpt is None:
                            return
                        refund_task = asyncio.create_task(trial.refund(rcpt))
                        try:
                            await asyncio.shield(refund_task)
                        except asyncio.CancelledError:
                            try:
                                await asyncio.wait_for(refund_task, timeout=5.0)
                            except Exception:
                                pass
                            raise

                    async def cb(v: int, m: int) -> None:
                        await q.put(("progress", {"value": v, "max": m}))

                    async def run() -> None:
                        receipt: ConsumeReceipt | None = None
                        try:
                            async with image_queue.acquire(ident):
                                try:
                                    st2, receipt = await trial.consume_for_identity(tid, ident, net_digest, "image")
                                except TrialExhausted as e:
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
                                except asyncio.CancelledError:
                                    # R6 refund policy:
                                    # - Timeout/deadline (not client disconnect): refund
                                    # - Client disconnect BEFORE executing started: refund
                                    # - Client disconnect MID-RENDER (started_executing=True): do NOT refund
                                    if receipt is not None and ((not client_disconnected) or (not job_state.started_executing)):
                                        await _shielded_refund(receipt)
                                        receipt = None
                                    raise
                                except ComfyExecutionError as e:
                                    if receipt is not None:
                                        await _shielded_refund(receipt)
                                        receipt = None
                                    logger.error("comfy_execution_error rid=%s detail=%s", rid, e)
                                    await q.put(("error", make_sse_error("UPSTREAM_IMAGE_ERROR", rid)))
                                except Exception as e:
                                    if receipt is not None:
                                        await _shielded_refund(receipt)
                                        receipt = None
                                    logger.exception("comfy_unexpected_error rid=%s err=%s", rid, e)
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
                                yield sse(ev_name, ev_data)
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
        except TimeoutError:
            logger.warning("chat_request_deadline_exceeded rid=%s deadline_s=%s", rid, settings.request_deadline_s)
            yield sse("error", make_sse_error("REQUEST_TIMEOUT", rid))
        except Exception as e:
            logger.exception("chat_stream_internal_error rid=%s err=%s", rid, e)
            yield sse("error", make_sse_error("INTERNAL_ERROR", rid))
        yield sse("done", {})

    res = StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )
    copy_cookies(tmp, res)
    return res
