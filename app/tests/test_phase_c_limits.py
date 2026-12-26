import asyncio
import json

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

import backend.main as main_mod
from backend.config import load_settings
from backend.errors import RequestIDMiddleware
from backend.limits import ImageJobQueue, MaxBodySizeMiddleware, QueueFullError
from backend.security.trial_manager import MemoryBackend, TrialManager


def _parse_sse(raw: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    ev_name = None
    for line in raw.splitlines():
        if line.startswith("event: "):
            ev_name = line[7:].strip()
        elif line.startswith("data: ") and ev_name is not None:
            events.append((ev_name, json.loads(line[6:])))
            ev_name = None
    return events


@pytest.mark.asyncio
async def test_r5_max_body_size_rejects_oversized_content_length_413():
    transport = ASGITransport(app=main_mod.app)
    async with AsyncClient(transport=transport, base_url="http://test", headers={"X-Device-FP": "fp-1"}) as client:
        huge = "x" * (70 * 1024)
        r = await client.post("/api/chat", content=huge, headers={"Content-Type": "application/json"})
        assert r.status_code == 413
        body = r.json()
        assert body["code"] == "PAYLOAD_TOO_LARGE"
        assert "request_id" in body


@pytest.mark.asyncio
async def test_r5_max_body_size_streamed_chunked_and_lying_content_length():
    mini = FastAPI()

    @mini.post("/echo")
    async def echo(req: Request):
        data = await req.body()
        return {"len": len(data)}

    mini.add_middleware(MaxBodySizeMiddleware, max_body_bytes=64, body_read_timeout_s=2.0)
    mini.add_middleware(RequestIDMiddleware)

    # 1. Chunked (no Content-Length) exceeding 64 bytes -> 413
    messages_sent: list[dict] = []
    chunks = [b"a" * 30, b"b" * 30, b"c" * 30]
    idx = 0

    async def receive_chunked():
        nonlocal idx
        if idx < len(chunks):
            c = chunks[idx]
            idx += 1
            return {"type": "http.request", "body": c, "more_body": idx < len(chunks)}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send_collect(msg):
        messages_sent.append(msg)

    scope = {"type": "http", "method": "POST", "path": "/echo", "query_string": b"", "headers": []}
    await mini(scope, receive_chunked, send_collect)
    start = next(m for m in messages_sent if m["type"] == "http.response.start")
    assert start["status"] == 413

    # 2. Lying Content-Length (claims 10, sends 30) -> 400
    messages_sent2: list[dict] = []
    sent_once = False

    async def receive_lying():
        nonlocal sent_once
        if not sent_once:
            sent_once = True
            return {"type": "http.request", "body": b"z" * 30, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    scope2 = {
        "type": "http",
        "method": "POST",
        "path": "/echo",
        "query_string": b"", "headers": [(b"content-length", b"10")],
    }
    await mini(scope2, receive_lying, lambda m: asyncio.sleep(0, result=messages_sent2.append(m)))
    start2 = next(m for m in messages_sent2 if m["type"] == "http.response.start")
    assert start2["status"] == 400

    # 3. Malformed Content-Length -> 400
    messages_sent3: list[dict] = []
    scope3 = {
        "type": "http",
        "method": "POST",
        "path": "/echo",
        "query_string": b"", "headers": [(b"content-length", b"not-a-number")],
    }
    await mini(scope3, receive_lying, lambda m: asyncio.sleep(0, result=messages_sent3.append(m)))
    start3 = next(m for m in messages_sent3 if m["type"] == "http.response.start")
    assert start3["status"] == 400


@pytest.mark.asyncio
async def test_r5_slowloris_slow_body_times_out_408():
    mini = FastAPI()

    @mini.post("/slow")
    async def slow(req: Request):
        await req.body()
        return {"ok": True}

    mini.add_middleware(MaxBodySizeMiddleware, max_body_bytes=1024, body_read_timeout_s=0.08)

    messages_sent: list[dict] = []

    async def slow_receive():
        await asyncio.sleep(0.5)
        return {"type": "http.request", "body": b"a", "more_body": False}

    async def collect(msg):
        messages_sent.append(msg)

    scope = {"type": "http", "method": "POST", "path": "/slow", "query_string": b"", "headers": []}
    await mini(scope, slow_receive, collect)
    start = next(m for m in messages_sent if m["type"] == "http.response.start")
    assert start["status"] == 408


@pytest.mark.asyncio
async def test_r5_request_deadline_timeout_emits_sse_error(monkeypatch):
    cfg = load_settings(
        {
            "ENV": "development",
            "TRIAL_SECRET": "b" * 40,
            "REQUEST_DEADLINE_S": "0.1",
            "SSE_HEARTBEAT_S": "5.0",
        }
    )
    monkeypatch.setattr(main_mod, "settings", cfg)
    monkeypatch.setattr(main_mod, "trial", TrialManager(cfg, backend=MemoryBackend()))

    async def hanging_stream(messages, content_mode):
        yield {"type": "token", "text": "starting..."}
        await asyncio.sleep(1.0)
        yield {"type": "token", "text": "never"}

    monkeypatch.setattr(main_mod.router, "stream_chat_or_tool", hanging_stream)

    transport = ASGITransport(app=main_mod.app)
    async with AsyncClient(transport=transport, base_url="http://test", headers={"X-Device-FP": "fp-t"}) as client:
        r = await client.post("/api/chat", json={"messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 200
        events = _parse_sse(r.text)
        err_events = [d for name, d in events if name == "error"]
        assert len(err_events) == 1
        assert err_events[0]["code"] == "REQUEST_TIMEOUT"
        assert events[-1][0] == "done"


@pytest.mark.asyncio
async def test_r5_500_connection_burst_fair_queue_and_retry_after_s(monkeypatch):
    """R5: 500-connection burst against a fake ComfyUI with bounded ImageJobQueue."""
    cfg = load_settings(
        {
            "ENV": "development",
            "TRIAL_SECRET": "c" * 40,
            "TRIAL_CHAT_LIMIT": "1000",
            "TRIAL_IMAGE_LIMIT": "1000",
            "TRIAL_SUBNET_MULTIPLIER": "10",
            "SUBNET_CHAT_RPM": "10000",
            "GLOBAL_IMAGE_BUDGET_PER_DAY": "10000",
            "MAX_CONCURRENT_IMAGES": "2",
            "MAX_IMAGE_QUEUE_SIZE": "10",
            "REQUEST_DEADLINE_S": "30",
            "SSE_HEARTBEAT_S": "5.0",
        }
    )
    queue = ImageJobQueue(max_concurrent=2, max_queue_size=10, estimated_job_s=2)
    monkeypatch.setattr(main_mod, "settings", cfg)
    monkeypatch.setattr(main_mod, "trial", TrialManager(cfg, backend=MemoryBackend()))
    monkeypatch.setattr(main_mod, "image_queue", queue)

    async def tool_stream(messages, content_mode):
        yield {"type": "tool_call", "name": "generate_visual_asset", "arguments": {"prompt": "a red lighthouse"}}

    monkeypatch.setattr(main_mod.router, "stream_chat_or_tool", tool_stream)

    in_flight = 0
    peak_in_flight = 0

    async def fake_comfy(prompt, ar, seed, cb):
        nonlocal in_flight, peak_in_flight
        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        try:
            await asyncio.sleep(0.03)
            return ("data:image/png;base64,iVBORw0KGgo=", seed, 512, 512)
        finally:
            in_flight -= 1

    monkeypatch.setattr(main_mod.comfy, "generate_image", fake_comfy)

    transport = ASGITransport(app=main_mod.app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async def fire(i: int):
            r = await client.post(
                "/api/chat",
                json={"messages": [{"role": "user", "content": f"draw lighthouse {i}"}]},
                headers={"X-Device-FP": f"fp-{i}"},
            )
            return _parse_sse(r.text)

        results = await asyncio.gather(*(fire(i) for i in range(500)))

    completed = 0
    queue_full = 0
    for evs in results:
        names = [n for n, _ in evs]
        if "image_complete" in names:
            completed += 1
        for n, d in evs:
            if n == "error" and d.get("code") == "QUEUE_FULL":
                queue_full += 1
                assert isinstance(d.get("retry_after_s"), int) and d["retry_after_s"] >= 1

    assert peak_in_flight <= 2, f"Concurrency exceeded semaphore: peak={peak_in_flight}"
    assert completed >= 2
    assert queue_full > 0
    assert completed + queue_full == 500
    assert queue.running_count == 0
    assert queue.queued_count == 0


@pytest.mark.asyncio
async def test_r5_same_identity_limited_to_one_outstanding_job():
    q = ImageJobQueue(max_concurrent=2, max_queue_size=5)
    async with q.acquire("ident-1"):
        with pytest.raises(QueueFullError) as exc_info:
            async with q.acquire("ident-1"):
                pass
        assert exc_info.value.reason == "identity_busy"
        assert exc_info.value.retry_after_s >= 1


@pytest.mark.asyncio
async def test_r5_sse_heartbeat_emitted_while_waiting(monkeypatch):
    cfg = load_settings(
        {
            "ENV": "development",
            "TRIAL_SECRET": "d" * 40,
            "SSE_HEARTBEAT_S": "0.04",
            "REQUEST_DEADLINE_S": "10",
        }
    )
    monkeypatch.setattr(main_mod, "settings", cfg)
    monkeypatch.setattr(main_mod, "trial", TrialManager(cfg, backend=MemoryBackend()))
    monkeypatch.setattr(main_mod, "image_queue", ImageJobQueue(max_concurrent=2, max_queue_size=5))

    async def tool_stream(messages, content_mode):
        yield {"type": "tool_call", "name": "generate_visual_asset", "arguments": {"prompt": "calm ocean"}}

    async def slow_comfy(prompt, ar, seed, cb):
        await asyncio.sleep(0.15)
        return ("data:image/png;base64,iVBORw0KGgo=", seed, 512, 512)

    monkeypatch.setattr(main_mod.router, "stream_chat_or_tool", tool_stream)
    monkeypatch.setattr(main_mod.comfy, "generate_image", slow_comfy)

    transport = ASGITransport(app=main_mod.app)
    async with AsyncClient(transport=transport, base_url="http://test", headers={"X-Device-FP": "fp-hb"}) as client:
        r = await client.post("/api/chat", json={"messages": [{"role": "user", "content": "draw ocean"}]})
        assert r.status_code == 200
        assert ": heartbeat\n\n" in r.text
        events = _parse_sse(r.text)
        assert any(n == "image_complete" for n, _ in events)
