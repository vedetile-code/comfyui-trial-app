"""Phase F observability: structured JSON logging, prompt hashing, Prometheus metrics."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

from fastapi import Request
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from backend.config import Settings
from backend.errors import get_request_id

# Dedicated registry for deterministic /metrics output and clean unit testing
METRICS_REGISTRY = CollectorRegistry()

requests_total = Counter(
    "requests_total",
    "Total HTTP requests handled by the backend",
    ["method", "path", "status"],
    registry=METRICS_REGISTRY,
)

trial_exhausted_total = Counter(
    "trial_exhausted_total",
    "Total trial quota exhaustion events",
    ["kind"],
    registry=METRICS_REGISTRY,
)

safety_blocked_total = Counter(
    "safety_blocked_total",
    "Total safety moderation block events",
    ["rule"],
    registry=METRICS_REGISTRY,
)

comfy_seconds = Histogram(
    "comfy_seconds",
    "ComfyUI image generation latency in seconds",
    buckets=(0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 45.0, 90.0),
    registry=METRICS_REGISTRY,
)

llm_first_token_seconds = Histogram(
    "llm_first_token_seconds",
    "Time to first token from LLM provider in seconds",
    ["provider"],
    buckets=(0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0),
    registry=METRICS_REGISTRY,
)

llm_estimated_tokens_total = Counter(
    "llm_estimated_tokens_total",
    "Estimated LLM tokens processed by provider and direction",
    ["provider", "direction"],
    registry=METRICS_REGISTRY,
)

gpu_seconds_total = Counter(
    "gpu_seconds_total",
    "Cumulative GPU seconds consumed by image renders",
    registry=METRICS_REGISTRY,
)

daily_image_budget_remaining = Gauge(
    "daily_image_budget_remaining",
    "Remaining global daily image budget",
    registry=METRICS_REGISTRY,
)

queue_depth = Gauge(
    "queue_depth",
    "Current image generation queue depth",
    registry=METRICS_REGISTRY,
)

refunds_total = Counter(
    "refunds_total",
    "Total image/chat credit refunds issued",
    registry=METRICS_REGISTRY,
)

circuit_state = Gauge(
    "circuit_state",
    "Circuit breaker state per upstream (0=closed, 1=half_open, 2=open)",
    ["upstream"],
    registry=METRICS_REGISTRY,
)

_STANDARD_LOG_ATTRS = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "thread",
        "threadName",
        "taskName",
    }
)

_IMAGE_ID_PATH_RE = re.compile(r"^/api/image/[^/]+$")


def hash_prompt(text: str) -> str:
    """Return the first 16 hex chars of SHA-256 of the prompt."""
    return hashlib.sha256((text or "").encode("utf-8", "replace")).hexdigest()[:16]


def format_prompt_for_log(text: str, *, log_prompts: bool = False) -> dict[str, str]:
    """Return hashed prompt metadata by default; include plaintext ONLY when LOG_PROMPTS=true."""
    out: dict[str, str] = {"prompt_sha256": hash_prompt(text)}
    if log_prompts:
        out["prompt"] = text
    return out


def estimate_tokens(text: str) -> int:
    """Deterministic lightweight token estimate (~4 chars/token)."""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def normalize_metric_path(path: str) -> str:
    if _IMAGE_ID_PATH_RE.match(path):
        return "/api/image/{image_id}"
    return path or "/"


class JsonLogFormatter(logging.Formatter):
    """Structured single-line JSON log formatter with UTC timestamp and request_id."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=UTC).isoformat().replace("+00:00", "Z")
        payload: dict[str, Any] = {
            "timestamp": ts,
            "level": record.levelname,
            "logger": record.name,
            "request_id": getattr(record, "request_id", None) or get_request_id(),
            "message": record.getMessage(),
        }
        extra: dict[str, Any] = {}
        for k, v in record.__dict__.items():
            if k in _STANDARD_LOG_ATTRS or k == "request_id" or k.startswith("_"):
                continue
            extra[k] = v
        if extra:
            payload["extra"] = extra
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, ensure_ascii=False)


def configure_json_logging(level: str = "INFO") -> None:
    """Configure root logger with structured JSON formatting."""
    numeric = getattr(logging, (level or "INFO").upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(numeric)
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(JsonLogFormatter())
        root.addHandler(handler)
    else:
        for h in root.handlers:
            h.setFormatter(JsonLogFormatter())


def _is_loopback_peer(host: str | None) -> bool:
    if not host:
        return False
    cleaned = host.split("%", 1)[0].strip()
    try:
        addr = ipaddress.ip_address(cleaned)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        return addr.is_loopback
    except ValueError:
        return False


def verify_metrics_auth(request: Request, cfg: Settings) -> bool:
    """Allow /metrics with valid METRICS_TOKEN (constant-time) OR loopback peer in development."""
    expected = (cfg.metrics_token or "").strip()
    if expected:
        auth = (request.headers.get("authorization") or "").strip()
        provided = ""
        if auth.lower().startswith("bearer "):
            provided = auth[7:].strip()
        if not provided:
            provided = (request.headers.get("x-metrics-token") or "").strip()
        return bool(provided) and hmac.compare_digest(provided, expected)

    if cfg.env == "development":
        peer = request.client.host if request.client else None
        return _is_loopback_peer(peer)

    return False


def render_metrics() -> tuple[bytes, str]:
    return generate_latest(METRICS_REGISTRY), CONTENT_TYPE_LATEST


class MetricsMiddleware:
    """Pure ASGI middleware incrementing requests_total without buffering SSE streams."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method") or "GET").upper()
        path = normalize_metric_path(str(scope.get("path") or "/"))
        status_code = 500

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 200))
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            requests_total.labels(method=method, path=path, status=str(status_code)).inc()
