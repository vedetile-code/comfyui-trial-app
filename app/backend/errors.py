import contextvars
import re
import uuid
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

_REQUEST_ID_VAR: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="")
_SAFE_RID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

ERROR_MESSAGES: dict[str, str] = {
    "RATE_LIMITED": "Too many requests. Please wait a moment and try again.",
    "TRIAL_EXHAUSTED": "Free trial limit reached. Please wait for your quota to reset.",
    "CAPACITY_REACHED": "Daily image generation capacity has been reached. Please try again later.",
    "POW_REQUIRED": "Proof-of-work verification is required for this request.",
    "SAFETY_BLOCKED": "This request cannot be fulfilled under our safety policy.",
    "SAFETY_BLOCKED_MINORS": "Blocked: content sexualizing minors is never permitted.",
    "SAFETY_BLOCKED_REAL_PERSON": "Blocked: non-consensual or real-person likeness content is not permitted.",
    "SAFETY_BLOCKED_VIOLENCE": "Blocked: extreme violence or self-harm instruction content is not permitted.",
    "SAFETY_BLOCKED_NSFW": "Explicit content is disabled in Standard mode. Enable Unfiltered (18+) after confirming your age.",
    "QUEUE_FULL": "The image generation queue is currently full. Please try again shortly.",
    "UPSTREAM_LLM_ERROR": "The language model service encountered an error. Please try again.",
    "UPSTREAM_RATE_LIMITED": "The language model provider is temporarily rate limited. Please try again later.",
    "UPSTREAM_TIMEOUT": "The language model request timed out. Please try again.",
    "UPSTREAM_UNAVAILABLE": "The language model service is temporarily unavailable.",
    "UPSTREAM_IMAGE_ERROR": "Image generation failed. Please try again.",
    "IMAGE_FAILED": "Image generation failed. Please try again.",
    "BAD_REQUEST": "Invalid request.",
    "INTERNAL_ERROR": "An unexpected internal error occurred.",
    "REQUEST_TIMEOUT": "The request timed out.",
    "PAYLOAD_TOO_LARGE": "Request payload exceeds the allowed size limit.",
    "ORIGIN_FORBIDDEN": "Request origin is not permitted.",
    "SERVER_BUSY": "The server is temporarily busy. Please try again shortly.",
    "AGE_REQUIRED": "Age confirmation is required before using Unfiltered (18+) mode.",
    "MODEL_NOT_FOUND": "The configured language model is currently unavailable.",
    "CONFIG_ERROR": "The service is temporarily misconfigured.",
    "FORBIDDEN": "Access denied or link expired.",
    "NOT_FOUND": "The requested resource was not found or has expired.",
    "IDEMPOTENCY_CONFLICT": "A request with this Idempotency-Key is already in progress.",
    "IMAGES_DISABLED": "Image generation is temporarily disabled.",
    "CIRCUIT_OPEN": "This upstream service is temporarily unavailable. Please try again shortly.",
    "MAINTENANCE_MODE": "The service is temporarily in maintenance mode. Please try again later.",
}

_UPSTREAM_CODE_MAP: dict[str, str] = {
    "UPSTREAM_ERROR": "UPSTREAM_LLM_ERROR",
    "UPSTREAM_LLM_ERROR": "UPSTREAM_LLM_ERROR",
    "UPSTREAM_RATE_LIMITED": "UPSTREAM_RATE_LIMITED",
    "UPSTREAM_TIMEOUT": "UPSTREAM_TIMEOUT",
    "UPSTREAM_UNAVAILABLE": "UPSTREAM_UNAVAILABLE",
    "MODEL_NOT_FOUND": "MODEL_NOT_FOUND",
    "CONFIG_ERROR": "CONFIG_ERROR",
    "IMAGE_FAILED": "UPSTREAM_IMAGE_ERROR",
    "UPSTREAM_IMAGE_ERROR": "UPSTREAM_IMAGE_ERROR",
    "CIRCUIT_OPEN": "CIRCUIT_OPEN",
}

_ALLOWED_EXTRA_KEYS = frozenset({"reset_in_seconds", "kind", "retry_after", "retry_after_s", "reason"})


def generate_request_id() -> str:
    return uuid.uuid4().hex[:16]


def get_request_id() -> str:
    rid = _REQUEST_ID_VAR.get()
    return rid if rid else generate_request_id()


def set_request_id(rid: str) -> contextvars.Token[str]:
    return _REQUEST_ID_VAR.set(rid)


def sanitize_request_id(raw: str | None) -> str:
    if raw:
        candidate = raw.strip()
        if _SAFE_RID_RE.match(candidate):
            return candidate
    return generate_request_id()


def map_upstream_code(raw_code: str | None) -> str:
    if not raw_code:
        return "INTERNAL_ERROR"
    if raw_code in _UPSTREAM_CODE_MAP:
        return _UPSTREAM_CODE_MAP[raw_code]
    if raw_code in ERROR_MESSAGES:
        return raw_code
    return "INTERNAL_ERROR"


def make_sse_error(
    code: str,
    request_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    canonical = code if code in ERROR_MESSAGES else map_upstream_code(code)
    if canonical not in ERROR_MESSAGES:
        canonical = "INTERNAL_ERROR"
    rid = sanitize_request_id(request_id) if request_id else get_request_id()
    payload: dict[str, Any] = {
        "code": canonical,
        "message": ERROR_MESSAGES[canonical],
        "request_id": rid,
    }
    if extra:
        for k, v in extra.items():
            if k in _ALLOWED_EXTRA_KEYS and isinstance(v, (int, float, str)):
                payload[k] = v
    return payload


class RequestIDMiddleware:
    """Pure ASGI middleware that attaches a request ID without buffering SSE streams."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        incoming: str | None = None
        for k, v in scope.get("headers", ()):
            if k.lower() == b"x-request-id":
                try:
                    incoming = v.decode("ascii", "ignore")
                except Exception:
                    incoming = None
                break

        rid = sanitize_request_id(incoming)
        token = _REQUEST_ID_VAR.set(rid)

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers = [(k, v) for (k, v) in headers if k.lower() != b"x-request-id"]
                headers.append((b"x-request-id", rid.encode("ascii")))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            _REQUEST_ID_VAR.reset(token)
