import asyncio
import json
import math
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from backend.errors import get_request_id, make_sse_error


class _BodyTooLarge(Exception):
    pass


class _BadContentLength(Exception):
    pass


class _BodyReadTimeout(Exception):
    pass


async def _send_json_error(send: Send, status_code: int, code: str) -> None:
    payload = make_sse_error(code, get_request_id())
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status_code,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body, "more_body": False})


class MaxBodySizeMiddleware:
    """Pure ASGI middleware enforcing MAX_BODY_BYTES while streaming request bodies.

    - Rejects declared Content-Length > max_body_bytes immediately with 413.
    - Rejects invalid/negative Content-Length with 400.
    - Enforces byte limit while streaming (catches chunked bodies and lying Content-Length).
    - Enforces a per-chunk / total read timeout to defend against slowloris-style slow bodies.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_body_bytes: int = 65536,
        body_read_timeout_s: float = 15.0,
    ) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes
        self.body_read_timeout_s = body_read_timeout_s

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        declared_length: int | None = None
        for k, v in scope.get("headers", ()):
            if k.lower() == b"content-length":
                try:
                    val = int(v.decode("ascii").strip())
                except Exception:
                    await _send_json_error(send, 400, "BAD_REQUEST")
                    return
                if val < 0:
                    await _send_json_error(send, 400, "BAD_REQUEST")
                    return
                if val > self.max_body_bytes:
                    await _send_json_error(send, 413, "PAYLOAD_TOO_LARGE")
                    return
                declared_length = val
                break

        bytes_received = 0
        response_started = False

        async def guarded_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        async def guarded_receive() -> Message:
            nonlocal bytes_received
            try:
                if self.body_read_timeout_s > 0:
                    msg = await asyncio.wait_for(receive(), timeout=self.body_read_timeout_s)
                else:
                    msg = await receive()
            except TimeoutError as exc:
                raise _BodyReadTimeout() from exc

            if msg["type"] == "http.request":
                chunk = msg.get("body", b"")
                bytes_received += len(chunk)
                if bytes_received > self.max_body_bytes:
                    raise _BodyTooLarge()
                if declared_length is not None and bytes_received > declared_length:
                    raise _BadContentLength()
            return msg

        try:
            await self.app(scope, guarded_receive, guarded_send)
        except _BodyTooLarge:
            if not response_started:
                await _send_json_error(send, 413, "PAYLOAD_TOO_LARGE")
        except _BadContentLength:
            if not response_started:
                await _send_json_error(send, 400, "BAD_REQUEST")
        except _BodyReadTimeout:
            if not response_started:
                await _send_json_error(send, 408, "REQUEST_TIMEOUT")


class QueueFullError(Exception):
    def __init__(self, retry_after_s: int, reason: str = "queue_full") -> None:
        super().__init__("QUEUE_FULL")
        self.retry_after_s = max(1, int(retry_after_s))
        self.reason = reason


class ImageJobQueue:
    """Fair bounded FIFO image generation queue (R5).

    - At most max_concurrent jobs run simultaneously.
    - At most max_queue_size jobs wait in FIFO order.
    - At most 1 outstanding job (running or queued) per identity.
    """

    def __init__(
        self,
        *,
        max_concurrent: int = 2,
        max_queue_size: int = 20,
        estimated_job_s: int = 8,
    ) -> None:
        self.max_concurrent = max(1, max_concurrent)
        self.max_queue_size = max(0, max_queue_size)
        self.estimated_job_s = max(1, estimated_job_s)
        self._lock = asyncio.Lock()
        self._running: int = 0
        self._active_identities: set[str] = set()
        self._waiters: deque[tuple[str, asyncio.Future[None]]] = deque()

    def _estimate_retry_after(self) -> int:
        depth = self._running + len(self._waiters)
        return max(1, math.ceil((depth + 1) / self.max_concurrent) * self.estimated_job_s)

    @property
    def running_count(self) -> int:
        return self._running

    @property
    def queued_count(self) -> int:
        return len(self._waiters)

    @asynccontextmanager
    async def acquire(self, identity_key: str) -> AsyncIterator[None]:
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[None] | None = None
        acquired = False

        async with self._lock:
            if identity_key in self._active_identities:
                raise QueueFullError(self._estimate_retry_after(), reason="identity_busy")
            if self._running < self.max_concurrent and not self._waiters:
                self._running += 1
                self._active_identities.add(identity_key)
                acquired = True
            else:
                if len(self._waiters) >= self.max_queue_size:
                    raise QueueFullError(self._estimate_retry_after(), reason="queue_full")
                waiter = loop.create_future()
                self._waiters.append((identity_key, waiter))
                self._active_identities.add(identity_key)

        try:
            if waiter is not None:
                await waiter
                acquired = True
            yield
        finally:
            async with self._lock:
                self._active_identities.discard(identity_key)
                if not acquired and waiter is not None:
                    # Removed while still waiting (e.g. cancelled or timed out)
                    for i, (_, f) in enumerate(self._waiters):
                        if f is waiter:
                            del self._waiters[i]
                            break
                    # If the future was already resolved just before cancellation, we hold a running slot
                    if waiter.done() and not waiter.cancelled() and waiter.exception() is None:
                        acquired = True
                if acquired:
                    self._running -= 1
                    # Hand off slot in strict FIFO order to the next non-cancelled waiter
                    while self._waiters and self._running < self.max_concurrent:
                        _, next_fut = self._waiters.popleft()
                        if not next_fut.done():
                            self._running += 1
                            next_fut.set_result(None)
                            break


async def iter_queue_with_heartbeat(
    q: asyncio.Queue[Any],
    heartbeat_s: float = 15.0,
) -> AsyncIterator[tuple[str, Any]]:
    """Yield items from an asyncio.Queue, emitting ('__heartbeat__', None) every heartbeat_s."""
    timeout = heartbeat_s if heartbeat_s > 0 else None
    while True:
        try:
            item = await asyncio.wait_for(q.get(), timeout=timeout)
        except TimeoutError:
            yield ("__heartbeat__", None)
            continue
        if item is None:
            break
        yield item
