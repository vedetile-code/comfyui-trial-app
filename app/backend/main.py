import asyncio
import json
import logging
import random
import re
from contextlib import asynccontextmanager
from typing import Literal

from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI, Request, Response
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
from backend.providers.comfy_client import ComfyClient, ComfyExecutionError
from backend.providers.llm_router import LLMRouter
from backend.security.age_gate import AGE_TTL_SECONDS, AgeGate, get_age_verification_provider
from backend.security.safety_guard import ContentMode, SafetyGuard
from backend.security.trial_manager import TrialExhausted, TrialManager

logger = logging.getLogger("backend.main")

origins = list(settings.frontend_origins)

guard = SafetyGuard()
trial = TrialManager()
age_gate = AgeGate(trial.secret)
age_provider = get_age_verification_provider(settings.age_verification_provider)
router = LLMRouter()
comfy = ComfyClient()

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


@asynccontextmanager
async def lifespan(app: FastAPI):
    summary = log_redacted_summary(settings, logger)
    print(f"[boot] env={summary['env']} provider={router.provider} origins={origins} moderation_stage2={summary['moderation_stage2']}")
    yield


app = FastAPI(title="Grok-Style Open Assistant", lifespan=lifespan)
app.add_middleware(RequestIDMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-Device-FP", "X-Age-Token", "Authorization", "X-Request-ID"],
    expose_headers=["X-Request-ID"],
)


class Msg(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=8000)


class ChatRequest(BaseModel):
    messages: list[Msg] = Field(min_length=1, max_length=40)
    content_mode: ContentMode = "standard"
    aspect_ratio: Literal["1:1", "16:9", "9:16", "4:5"] = "1:1"
    seed: int | None = Field(default=None, ge=0, lt=2**64)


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


@app.get("/api/trial")
async def trial_status(request: Request):
    tmp = Response()
    st = await trial.peek(request, tmp)
    res = JSONResponse(st.to_dict())
    copy_cookies(tmp, res)
    return res


@app.post("/api/age-confirm")
async def age_confirm(body: AgeConfirmRequest, request: Request):
    rid = get_request_id()
    verified, reason_code = await age_provider.verify(request, body.model_dump())
    if not verified:
        return JSONResponse(make_sse_error(reason_code, rid), status_code=400)
    tmp = Response()
    tid = trial.ensure_tid(request, tmp)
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
            "expires_in": AGE_TTL_SECONDS,
            "provider": age_provider.provider_name,
            "request_id": rid,
        }
    )
    copy_cookies(tmp, res)
    return res


@app.post("/api/chat")
async def chat(body: ChatRequest, request: Request):
    rid = get_request_id()
    tmp = Response()
    existing_tid = trial.read_tid(request)

    # R2: Server-side age gate — silently downgrade unfiltered_18_plus without valid age_ok token bound to tid
    effective_mode: ContentMode = body.content_mode
    if effective_mode == "unfiltered_18_plus":
        if not existing_tid or not age_gate.is_verified(request, existing_tid):
            effective_mode = "standard"

    try:
        status = await trial.verify_and_consume(request, tmp, "chat")
    except TrialExhausted as e:
        res = exhausted(e)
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
        yield sse(
            "session",
            {
                "trial": status.to_dict(),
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

        try:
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

                try:
                    st2 = await trial.verify_and_consume(request, tmp, "image")
                except TrialExhausted as e:
                    yield sse(
                        "error",
                        make_sse_error("TRIAL_EXHAUSTED", rid, extra={"reset_in_seconds": e.reset_in_seconds}),
                    )
                    yield sse("done", {})
                    return

                yield sse("tool_start", {"name": "generate_visual_asset", "prompt": prompt, "aspect_ratio": ar, "seed": seed})
                q: asyncio.Queue = asyncio.Queue()

                async def cb(v: int, m: int) -> None:
                    await q.put(("progress", {"value": v, "max": m}))

                async def run() -> None:
                    try:
                        url, s, w, h = await comfy.generate_image(prompt, ar, seed, cb)
                        await q.put(
                            (
                                "image_complete",
                                {
                                    "image": url,
                                    "seed": s,
                                    "width": w,
                                    "height": h,
                                    "prompt": prompt,
                                    "aspect_ratio": ar,
                                    "trial": st2.to_dict(),
                                },
                            )
                        )
                    except ComfyExecutionError as e:
                        logger.error("comfy_execution_error rid=%s detail=%s", rid, e)
                        await q.put(("error", make_sse_error("UPSTREAM_IMAGE_ERROR", rid)))
                    except Exception as e:
                        logger.exception("comfy_unexpected_error rid=%s err=%s", rid, e)
                        await q.put(("error", make_sse_error("UPSTREAM_IMAGE_ERROR", rid)))
                    await q.put(None)

                task = asyncio.create_task(run())
                try:
                    while True:
                        item = await q.get()
                        if item is None:
                            break
                        yield sse(item[0], item[1])
                finally:
                    task.cancel()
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
