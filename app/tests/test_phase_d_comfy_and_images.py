import asyncio
import base64
import json
import socket
import struct
import time
import uuid
import zlib
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlparse

import fakeredis.aioredis
import pytest
import pytest_asyncio
import uvicorn
from fastapi import FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from httpx import ASGITransport, AsyncClient

import backend.main as main_mod
from backend.config import load_settings
from backend.limits import ImageJobQueue
from backend.providers.comfy_client import (
    ComfyClient,
    ComfyExecutionError,
    ComfyValidationError,
    JobState,
    validate_png_bytes,
)
from backend.security.image_store import ImageStore, MemoryImageStore, RedisImageStore
from backend.security.trial_manager import MemoryBackend, TrialManager


# ---------------------------------------------------------------------------
# PNG builder helpers
# ---------------------------------------------------------------------------


def _png_chunk(ctype: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)


def make_valid_png(width: int, height: int, *, pad_bytes: int = 0) -> bytes:
    """Build a tiny, structurally valid PNG with exact IHDR dimensions."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    # 1 minimal IDAT payload (doesn't need full pixel rows for header/chunk validation)
    idat = zlib.compress(b"\x00" * 16)
    chunks = [b"\x89PNG\r\n\x1a\n", _png_chunk(b"IHDR", ihdr), _png_chunk(b"IDAT", idat)]
    if pad_bytes > 0:
        chunks.append(_png_chunk(b"tEXt", b"pad\x00" + (b"A" * pad_bytes)))
    chunks.append(_png_chunk(b"IEND", b""))
    return b"".join(chunks)


def _parse_sse(text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    cur_event: str | None = None
    for line in text.splitlines():
        if line.startswith("event:"):
            cur_event = line.split(":", 1)[1].strip()
        elif line.startswith("data:") and cur_event is not None:
            raw = line.split(":", 1)[1].strip()
            try:
                events.append((cur_event, json.loads(raw)))
            except json.JSONDecodeError:
                events.append((cur_event, {"raw": raw}))
            cur_event = None
    return events


# ---------------------------------------------------------------------------
# Real in-process Fake ComfyUI HTTP + WebSocket Server
# ---------------------------------------------------------------------------


@dataclass
class FakeComfyState:
    required_token: str = ""
    scenario: str = "normal"
    queue_http_error: bool = False
    interrupt_calls: int = 0
    queue_delete_calls: list[list[str]] = field(default_factory=list)
    queue_get_calls: int = 0
    prompt_calls: int = 0
    ws_tokens_seen: list[str | None] = field(default_factory=list)
    queue_running: list[list[Any]] = field(default_factory=list)
    queue_pending: list[list[Any]] = field(default_factory=list)
    ws_by_client: dict[str, WebSocket] = field(default_factory=dict)
    started_executing_evt: asyncio.Event = field(default_factory=asyncio.Event)
    prompt_queued_evt: asyncio.Event = field(default_factory=asyncio.Event)
    cancel_evt: asyncio.Event = field(default_factory=asyncio.Event)
    active_tasks: list[asyncio.Task] = field(default_factory=list)

    def reset(self, *, scenario: str = "normal", required_token: str = "", queue_http_error: bool = False) -> None:
        self.scenario = scenario
        self.required_token = required_token
        self.queue_http_error = queue_http_error
        self.interrupt_calls = 0
        self.queue_delete_calls.clear()
        self.queue_get_calls = 0
        self.prompt_calls = 0
        self.ws_tokens_seen.clear()
        self.queue_running.clear()
        self.queue_pending.clear()
        self.started_executing_evt = asyncio.Event()
        self.prompt_queued_evt = asyncio.Event()
        self.cancel_evt = asyncio.Event()


def build_fake_comfy_app(state: FakeComfyState) -> FastAPI:
    fapp = FastAPI()

    def _check_auth(x_comfy_token: str | None) -> None:
        if state.required_token and x_comfy_token != state.required_token:
            raise HTTPException(status_code=401, detail="unauthorized")

    @fapp.get("/system_stats")
    async def system_stats(x_comfy_token: str | None = Header(default=None)):
        _check_auth(x_comfy_token)
        return {"system": {"comfyui_version": "fake-1.0"}}

    @fapp.get("/queue")
    async def get_queue(x_comfy_token: str | None = Header(default=None)):
        _check_auth(x_comfy_token)
        state.queue_get_calls += 1
        if state.queue_http_error:
            raise HTTPException(status_code=500, detail="queue unavailable")
        return {
            "queue_running": list(state.queue_running),
            "queue_pending": list(state.queue_pending),
        }

    @fapp.post("/interrupt")
    async def post_interrupt(x_comfy_token: str | None = Header(default=None)):
        _check_auth(x_comfy_token)
        state.interrupt_calls += 1
        state.queue_running.clear()
        state.cancel_evt.set()
        return {"ok": True}

    @fapp.post("/queue")
    async def post_queue(request: Request, x_comfy_token: str | None = Header(default=None)):
        _check_auth(x_comfy_token)
        body = await request.json()
        to_delete = body.get("delete") or []
        state.queue_delete_calls.append(list(to_delete))
        state.queue_pending = [item for item in state.queue_pending if item[1] not in to_delete]
        state.cancel_evt.set()
        return {"ok": True}

    @fapp.post("/prompt")
    async def post_prompt(request: Request, x_comfy_token: str | None = Header(default=None)):
        _check_auth(x_comfy_token)
        state.prompt_calls += 1
        body = await request.json()
        wf = body.get("prompt") or {}
        client_id = str(body.get("client_id") or "")
        w = int(wf.get("5", {}).get("inputs", {}).get("width", 1024))
        h = int(wf.get("5", {}).get("inputs", {}).get("height", 1024))
        prompt_id = f"pid-{uuid.uuid4().hex[:10]}"

        async def _drive() -> None:
            ws = state.ws_by_client.get(client_id)
            if ws is None:
                return
            scen = state.scenario
            try:
                if scen == "slow_pending":
                    state.queue_pending.append([1, prompt_id])
                    state.prompt_queued_evt.set()
                    await asyncio.wait_for(state.cancel_evt.wait(), timeout=10.0)
                    return

                if scen == "slow_running":
                    state.queue_running.append([1, prompt_id])
                    await ws.send_json({"type": "executing", "data": {"prompt_id": prompt_id, "node": "8"}})
                    await ws.send_json({"type": "progress", "data": {"prompt_id": prompt_id, "value": 1, "max": 4}})
                    state.started_executing_evt.set()
                    try:
                        await asyncio.wait_for(state.cancel_evt.wait(), timeout=10.0)
                    except asyncio.TimeoutError:
                        pass
                    return

                state.queue_running.append([1, prompt_id])
                await ws.send_json({"type": "executing", "data": {"prompt_id": prompt_id, "node": "8"}})
                await ws.send_json({"type": "progress", "data": {"prompt_id": prompt_id, "value": 2, "max": 4}})

                if scen == "upstream_error":
                    await ws.send_json(
                        {
                            "type": "execution_error",
                            "data": {"prompt_id": prompt_id, "node_id": "8", "exception_message": "OOM on GPU"},
                        }
                    )
                    return

                await ws.send_json({"type": "executing", "data": {"prompt_id": prompt_id, "node": "10"}})
                hdr = struct.pack(">II", 1, 2)

                if scen == "normal":
                    await ws.send_bytes(hdr + make_valid_png(w, h))
                    await ws.send_json({"type": "executing", "data": {"prompt_id": prompt_id, "node": None}})
                elif scen == "late_binary_frame":
                    await ws.send_json({"type": "executing", "data": {"prompt_id": prompt_id, "node": None}})
                    await asyncio.sleep(0.03)
                    await ws.send_bytes(hdr + make_valid_png(w, h))
                elif scen == "second_binary_frame":
                    await ws.send_bytes(hdr + make_valid_png(w, h))
                    await ws.send_bytes(hdr + make_valid_png(w, h, pad_bytes=32))
                    await ws.send_json({"type": "executing", "data": {"prompt_id": prompt_id, "node": None}})
                elif scen == "missing_binary_frame":
                    await ws.send_json({"type": "executing", "data": {"prompt_id": prompt_id, "node": None}})
                elif scen == "oversize_frame":
                    await ws.send_bytes(hdr + make_valid_png(w, h, pad_bytes=200_000))
                    await ws.send_json({"type": "executing", "data": {"prompt_id": prompt_id, "node": None}})
                elif scen == "wrong_dimensions":
                    await ws.send_bytes(hdr + make_valid_png(512, 512))
                    await ws.send_json({"type": "executing", "data": {"prompt_id": prompt_id, "node": None}})
                elif scen == "decompression_bomb":
                    await ws.send_bytes(hdr + make_valid_png(16384, 16384))
                    await ws.send_json({"type": "executing", "data": {"prompt_id": prompt_id, "node": None}})
                elif scen == "truncated_png":
                    full = make_valid_png(w, h)
                    await ws.send_bytes(hdr + full[:-16])
                    await ws.send_json({"type": "executing", "data": {"prompt_id": prompt_id, "node": None}})
                elif scen == "non_png_bytes":
                    await ws.send_bytes(hdr + b"\xff\xd8\xff\xe0" + b"JFIF" * 20)
                    await ws.send_json({"type": "executing", "data": {"prompt_id": prompt_id, "node": None}})
            except Exception:
                pass
            finally:
                state.queue_running = [item for item in state.queue_running if item[1] != prompt_id]

        t = asyncio.create_task(_drive())
        state.active_tasks.append(t)
        return {"prompt_id": prompt_id}

    @fapp.websocket("/ws")
    async def ws_endpoint(ws: WebSocket):
        token = ws.headers.get("x-comfy-token")
        state.ws_tokens_seen.append(token)
        if state.required_token and token != state.required_token:
            await ws.close(code=1008)
            return
        client_id = ws.query_params.get("clientId", "")
        await ws.accept()
        state.ws_by_client[client_id] = ws
        try:
            while True:
                await ws.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            state.ws_by_client.pop(client_id, None)

    return fapp


class RunningFakeComfy:
    def __init__(self, state: FakeComfyState, port: int, server: uvicorn.Server, task: asyncio.Task, sock: socket.socket):
        self.state = state
        self.port = port
        self.http_url = f"http://127.0.0.1:{port}"
        self._server = server
        self._task = task
        self._sock = sock

    async def stop(self) -> None:
        for t in self.state.active_tasks:
            t.cancel()
        self._server.should_exit = True
        try:
            await asyncio.wait_for(self._task, timeout=3.0)
        except Exception:
            pass
        self._sock.close()


@pytest_asyncio.fixture
async def fake_comfy():
    state = FakeComfyState()
    fapp = build_fake_comfy_app(state)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(32)
    port = sock.getsockname()[1]

    config = uvicorn.Config(fapp, host="127.0.0.1", port=port, log_level="error", lifespan="off")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        await asyncio.sleep(0.01)

    running = RunningFakeComfy(state, port, server, task, sock)
    try:
        yield running
    finally:
        await running.stop()


# ---------------------------------------------------------------------------
# Config tests for Phase D R11 fields
# ---------------------------------------------------------------------------


def test_phase_d_config_defaults_and_validation():
    dev = load_settings({"ENV": "development"})
    assert dev.image_delivery == "inline"
    assert dev.max_image_bytes == 12 * 1024 * 1024
    assert dev.image_url_ttl_s == 300
    assert dev.image_store_max_bytes == 128 * 1024 * 1024

    prod = load_settings(
        {
            "ENV": "production",
            "TRIAL_SECRET": "x" * 40,
            "REDIS_URL": "redis://localhost:6379/0",
            "COOKIE_SECURE": "true",
            "FRONTEND_ORIGINS": "https://app.example.com",
        }
    )
    assert prod.image_delivery == "url"

    with pytest.raises(ValueError, match="IMAGE_DELIVERY"):
        load_settings({"ENV": "development", "IMAGE_DELIVERY": "ftp"})

    with pytest.raises(ValueError, match="MAX_IMAGE_BYTES"):
        load_settings({"ENV": "development", "MAX_IMAGE_BYTES": "100"})

    with pytest.raises(ValueError, match="IMAGE_STORE_MAX_BYTES"):
        load_settings(
            {
                "ENV": "development",
                "MAX_IMAGE_BYTES": "100000",
                "IMAGE_STORE_MAX_BYTES": "50000",
            }
        )


# ---------------------------------------------------------------------------
# R6: Auth header, cancellation (/interrupt vs /queue delete), and refunds
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r6_comfy_auth_header_enforced_http_and_ws(fake_comfy: RunningFakeComfy):
    fake_comfy.state.reset(scenario="normal", required_token="secret-comfy-token-123")

    # Wrong token fails health & generate
    bad_cfg = load_settings(
        {
            "ENV": "development",
            "COMFY_HTTP_URL": fake_comfy.http_url,
            "COMFY_AUTH_TOKEN": "wrong-token",
            "COMFY_TIMEOUT": "5",
        }
    )
    bad_client = ComfyClient(bad_cfg)
    ok, _ = await bad_client.health()
    assert ok is False
    with pytest.raises(ComfyExecutionError):
        await bad_client.generate_image_bytes("a cat", "1:1", 42, lambda v, m: asyncio.sleep(0))

    # Correct token succeeds on HTTP + WS + health
    good_cfg = load_settings(
        {
            "ENV": "development",
            "COMFY_HTTP_URL": fake_comfy.http_url,
            "COMFY_AUTH_TOKEN": "secret-comfy-token-123",
            "COMFY_TIMEOUT": "5",
        }
    )
    good_client = ComfyClient(good_cfg)
    ok, _ = await good_client.health()
    assert ok is True
    png, seed, w, h = await good_client.generate_image_bytes("a cat", "1:1", 42, lambda v, m: asyncio.sleep(0))
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert (seed, w, h) == (42, 1024, 1024)
    assert "secret-comfy-token-123" in fake_comfy.state.ws_tokens_seen


@pytest.mark.asyncio
async def test_r6_cancel_running_job_calls_interrupt_once(fake_comfy: RunningFakeComfy):
    """Named R6 regression test: cancelling a running ComfyUI job calls POST /interrupt exactly once."""
    fake_comfy.state.reset(scenario="slow_running")
    cfg = load_settings(
        {
            "ENV": "development",
            "COMFY_HTTP_URL": fake_comfy.http_url,
            "COMFY_TIMEOUT": "10",
        }
    )
    client = ComfyClient(cfg)
    state = JobState()

    async def noop_cb(v: int, m: int) -> None:
        return None

    task = asyncio.create_task(client.generate_image_bytes("slow render", "1:1", 7, noop_cb, job_state=state))
    await asyncio.wait_for(fake_comfy.state.started_executing_evt.wait(), timeout=3.0)
    await asyncio.sleep(0.05)
    assert state.started_executing is True
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert fake_comfy.state.queue_get_calls >= 1
    assert fake_comfy.state.interrupt_calls == 1
    assert fake_comfy.state.queue_delete_calls == []


@pytest.mark.asyncio
async def test_r6_cancel_pending_job_calls_queue_delete(fake_comfy: RunningFakeComfy):
    """Cancelling a queued (pending) ComfyUI job deletes it from /queue without calling /interrupt."""
    fake_comfy.state.reset(scenario="slow_pending")
    cfg = load_settings(
        {
            "ENV": "development",
            "COMFY_HTTP_URL": fake_comfy.http_url,
            "COMFY_TIMEOUT": "10",
        }
    )
    client = ComfyClient(cfg)
    state = JobState()

    async def noop_cb(v: int, m: int) -> None:
        return None

    task = asyncio.create_task(client.generate_image_bytes("pending render", "1:1", 8, noop_cb, job_state=state))
    await asyncio.wait_for(fake_comfy.state.prompt_queued_evt.wait(), timeout=3.0)
    await asyncio.sleep(0.05)
    assert state.started_executing is False
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert fake_comfy.state.interrupt_calls == 0
    assert len(fake_comfy.state.queue_delete_calls) == 1
    assert state.prompt_id in fake_comfy.state.queue_delete_calls[0]


@pytest.mark.asyncio
async def test_r6_cancel_queue_failure_falls_back_to_interrupt(fake_comfy: RunningFakeComfy):
    fake_comfy.state.reset(scenario="slow_running", queue_http_error=True)
    cfg = load_settings(
        {
            "ENV": "development",
            "COMFY_HTTP_URL": fake_comfy.http_url,
            "COMFY_TIMEOUT": "0.3",
        }
    )
    client = ComfyClient(cfg)
    with pytest.raises(ComfyExecutionError, match="timed out"):
        await client.generate_image_bytes("timeout render", "1:1", 9, lambda v, m: asyncio.sleep(0))
    assert fake_comfy.state.interrupt_calls == 1


def _patch_main_for_fake_comfy(
    monkeypatch,
    fake_comfy: RunningFakeComfy,
    *,
    image_delivery: str = "inline",
    max_image_bytes: int = 12 * 1024 * 1024,
    comfy_timeout: float = 5.0,
):
    cfg = load_settings(
        {
            "ENV": "development",
            "TRIAL_SECRET": "d" * 40,
            "TRIAL_SECRET_PREVIOUS": "p" * 40,
            "COMFY_HTTP_URL": fake_comfy.http_url,
            "COMFY_AUTH_TOKEN": fake_comfy.state.required_token,
            "COMFY_TIMEOUT": str(comfy_timeout),
            "MAX_IMAGE_BYTES": str(max_image_bytes),
            "IMAGE_DELIVERY": image_delivery,
            "IMAGE_URL_TTL_S": "300",
            "IMAGE_STORE_MAX_BYTES": str(max(max_image_bytes * 4, 1024 * 1024)),
            "TRIAL_IMAGE_LIMIT": "5",
            "TRIAL_CHAT_LIMIT": "30",
        }
    )
    tm = TrialManager(cfg, backend=MemoryBackend())
    store = ImageStore(cfg, secret=tm.secret, previous_secret=tm.previous_secret, backend=MemoryImageStore(cfg.image_store_max_bytes))
    comfy = ComfyClient(cfg)
    comfy.drain = 0.2

    monkeypatch.setattr(main_mod, "settings", cfg)
    monkeypatch.setattr(main_mod, "trial", tm)
    monkeypatch.setattr(main_mod, "image_store", store)
    monkeypatch.setattr(main_mod, "comfy", comfy)
    monkeypatch.setattr(main_mod, "image_queue", ImageJobQueue(max_concurrent=2, max_queue_size=10))

    async def tool_stream(messages, content_mode):
        yield {
            "type": "tool_call",
            "name": "generate_visual_asset",
            "arguments": {"prompt": "a scenic lighthouse", "aspect_ratio": "1:1", "seed": 123},
        }

    monkeypatch.setattr(main_mod.router, "stream_chat_or_tool", tool_stream)
    return cfg, tm, store, comfy


@pytest.mark.asyncio
async def test_r6_refund_on_upstream_error(monkeypatch, fake_comfy: RunningFakeComfy):
    fake_comfy.state.reset(scenario="upstream_error")
    _patch_main_for_fake_comfy(monkeypatch, fake_comfy)

    transport = ASGITransport(app=main_mod.app)
    async with AsyncClient(transport=transport, base_url="http://test", headers={"X-Device-FP": "fp-err"}) as client:
        st0 = (await client.get("/api/trial")).json()
        assert st0["images_remaining"] == 5

        r = await client.post("/api/chat", json={"messages": [{"role": "user", "content": "draw lighthouse"}]})
        assert r.status_code == 200
        evs = _parse_sse(r.text)
        assert any(name == "error" and data.get("code") == "UPSTREAM_IMAGE_ERROR" for name, data in evs)

        st1 = (await client.get("/api/trial")).json()
        assert st1["images_remaining"] == 5, "Image credit must be refunded on upstream ComfyUI error"


@pytest.mark.asyncio
async def test_r6_refund_on_disconnect_before_executing(monkeypatch, fake_comfy: RunningFakeComfy):
    """Client disconnects while job is pending (before executing started) -> /queue delete + credit REFUNDED."""
    fake_comfy.state.reset(scenario="slow_pending")
    _patch_main_for_fake_comfy(monkeypatch, fake_comfy)

    disconnected = False

    async def fake_is_disconnected(self):
        return disconnected

    monkeypatch.setattr(Request, "is_disconnected", fake_is_disconnected)

    async def trigger_disconnect():
        nonlocal disconnected
        await asyncio.wait_for(fake_comfy.state.prompt_queued_evt.wait(), timeout=3.0)
        await asyncio.sleep(0.05)
        disconnected = True

    transport = ASGITransport(app=main_mod.app)
    async with AsyncClient(transport=transport, base_url="http://test", headers={"X-Device-FP": "fp-pend"}) as client:
        st0 = (await client.get("/api/trial")).json()
        assert st0["images_remaining"] == 5

        trig = asyncio.create_task(trigger_disconnect())
        r = await client.post("/api/chat", json={"messages": [{"role": "user", "content": "draw lighthouse"}]})
        await trig
        assert r.status_code == 200

        st1 = (await client.get("/api/trial")).json()
        assert st1["images_remaining"] == 5, "Credit must be refunded when disconnected before executing started"
        assert len(fake_comfy.state.queue_delete_calls) == 1
        assert fake_comfy.state.interrupt_calls == 0


@pytest.mark.asyncio
async def test_r6_no_refund_on_disconnect_mid_render(monkeypatch, fake_comfy: RunningFakeComfy):
    """Client disconnects mid-render (after executing started) -> /interrupt called once + credit NOT refunded."""
    fake_comfy.state.reset(scenario="slow_running")
    _patch_main_for_fake_comfy(monkeypatch, fake_comfy)

    disconnected = False

    async def fake_is_disconnected(self):
        return disconnected

    monkeypatch.setattr(Request, "is_disconnected", fake_is_disconnected)

    async def trigger_disconnect():
        nonlocal disconnected
        await asyncio.wait_for(fake_comfy.state.started_executing_evt.wait(), timeout=3.0)
        await asyncio.sleep(0.05)
        disconnected = True

    transport = ASGITransport(app=main_mod.app)
    async with AsyncClient(transport=transport, base_url="http://test", headers={"X-Device-FP": "fp-mid"}) as client:
        st0 = (await client.get("/api/trial")).json()
        assert st0["images_remaining"] == 5

        trig = asyncio.create_task(trigger_disconnect())
        r = await client.post("/api/chat", json={"messages": [{"role": "user", "content": "draw lighthouse"}]})
        await trig
        assert r.status_code == 200

        st1 = (await client.get("/api/trial")).json()
        assert st1["images_remaining"] == 4, "Credit must NOT be refunded when client disconnects mid-render"
        assert fake_comfy.state.interrupt_calls == 1


# ---------------------------------------------------------------------------
# R11: PNG IHDR validation, fault scenarios, inline/url delivery & ImageStore
# ---------------------------------------------------------------------------


def test_r11_png_validation_rejects_bad_payloads():
    """Named R11 regression test: strict PNG validation rejects oversize, wrong dims, bomb, truncated, non-PNG."""
    good = make_valid_png(1024, 1024)
    assert validate_png_bytes(good, 1024, 1024, 1024 * 1024) == (1024, 1024)

    with pytest.raises(ComfyValidationError, match="Empty"):
        validate_png_bytes(b"", 1024, 1024, 1024 * 1024)

    with pytest.raises(ComfyValidationError, match="MAX_IMAGE_BYTES"):
        validate_png_bytes(good, 1024, 1024, len(good) - 1)

    with pytest.raises(ComfyValidationError, match="PNG signature"):
        validate_png_bytes(b"\xff\xd8\xff\xe0" + b"0" * 100, 1024, 1024, 1024 * 1024)

    with pytest.raises(ComfyValidationError, match="truncated"):
        validate_png_bytes(good[:-10], 1024, 1024, 1024 * 1024)

    with pytest.raises(ComfyValidationError, match="do not match"):
        validate_png_bytes(make_valid_png(512, 512), 1024, 1024, 1024 * 1024)

    with pytest.raises(ComfyValidationError, match="safety limit"):
        validate_png_bytes(make_valid_png(16384, 16384), 16384, 16384, 1024 * 1024)

    # Corrupt IHDR CRC
    bad_crc = bytearray(good)
    bad_crc[30] ^= 0xFF
    with pytest.raises(ComfyValidationError, match="IHDR CRC"):
        validate_png_bytes(bytes(bad_crc), 1024, 1024, 1024 * 1024)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario,expect_ok",
    [
        ("normal", True),
        ("late_binary_frame", True),
        ("second_binary_frame", True),
        ("missing_binary_frame", False),
        ("oversize_frame", False),
        ("wrong_dimensions", False),
        ("decompression_bomb", False),
        ("truncated_png", False),
        ("non_png_bytes", False),
        ("upstream_error", False),
    ],
)
async def test_r11_fake_comfy_fault_scenarios(fake_comfy: RunningFakeComfy, scenario: str, expect_ok: bool):
    fake_comfy.state.reset(scenario=scenario)
    cfg = load_settings(
        {
            "ENV": "development",
            "COMFY_HTTP_URL": fake_comfy.http_url,
            "COMFY_TIMEOUT": "3",
            "MAX_IMAGE_BYTES": "65536",
            "IMAGE_STORE_MAX_BYTES": "262144",
        }
    )
    client = ComfyClient(cfg)
    client.drain = 0.2

    if expect_ok:
        png, seed, w, h = await client.generate_image_bytes("test", "1:1", 99, lambda v, m: asyncio.sleep(0))
        assert png.startswith(b"\x89PNG\r\n\x1a\n")
        assert (seed, w, h) == (99, 1024, 1024)
    else:
        with pytest.raises(ComfyExecutionError):
            await client.generate_image_bytes("test", "1:1", 99, lambda v, m: asyncio.sleep(0))


@pytest.mark.asyncio
async def test_r11_image_delivery_inline_end_to_end(monkeypatch, fake_comfy: RunningFakeComfy):
    fake_comfy.state.reset(scenario="normal")
    _patch_main_for_fake_comfy(monkeypatch, fake_comfy, image_delivery="inline")

    transport = ASGITransport(app=main_mod.app)
    async with AsyncClient(transport=transport, base_url="http://test", headers={"X-Device-FP": "fp-inline"}) as client:
        r = await client.post("/api/chat", json={"messages": [{"role": "user", "content": "draw lighthouse"}]})
        assert r.status_code == 200
        evs = _parse_sse(r.text)
        img_evs = [d for n, d in evs if n == "image_complete"]
        assert len(img_evs) == 1
        ev = img_evs[0]
        assert ev["delivery"] == "inline"
        assert ev["mime"] == "image/png"
        assert "image_b64" in ev and "image_url" not in ev
        raw = base64.b64decode(ev["image_b64"])
        assert validate_png_bytes(raw, 1024, 1024, 12 * 1024 * 1024) == (1024, 1024)


@pytest.mark.asyncio
async def test_r11_image_delivery_url_end_to_end_and_security(monkeypatch, fake_comfy: RunningFakeComfy):
    fake_comfy.state.reset(scenario="normal")
    _, _, store, _ = _patch_main_for_fake_comfy(monkeypatch, fake_comfy, image_delivery="url")

    transport = ASGITransport(app=main_mod.app)
    async with AsyncClient(transport=transport, base_url="http://test", headers={"X-Device-FP": "fp-url"}) as client:
        r = await client.post("/api/chat", json={"messages": [{"role": "user", "content": "draw lighthouse"}]})
        assert r.status_code == 200
        evs = _parse_sse(r.text)
        img_evs = [d for n, d in evs if n == "image_complete"]
        assert len(img_evs) == 1
        ev = img_evs[0]
        assert ev["delivery"] == "url"
        assert ev["mime"] == "image/png"
        assert "image_b64" not in ev
        signed_url = ev["image_url"]
        assert signed_url.startswith("/api/image/")

        # Valid signed URL returns raw PNG with security headers
        img_res = await client.get(signed_url)
        assert img_res.status_code == 200
        assert img_res.headers["content-type"] == "image/png"
        assert img_res.headers["cache-control"] == "private, no-store"
        assert img_res.headers["x-content-type-options"] == "nosniff"
        assert validate_png_bytes(img_res.content, 1024, 1024, 12 * 1024 * 1024) == (1024, 1024)

        # Tampered signature -> 403
        parsed = urlparse(signed_url)
        qs = parse_qs(parsed.query)
        bad_sig_url = f"{parsed.path}?exp={qs['exp'][0]}&sig=tampered"
        assert (await client.get(bad_sig_url)).status_code == 403

        # Expired timestamp -> 403
        image_id = parsed.path.rsplit("/", 1)[-1]
        expired_url = store.sign_url(image_id, int(time.time()) - 10)
        assert (await client.get(expired_url)).status_code == 403

        # Valid signature for missing/evicted image -> 404
        missing_id = uuid.uuid4().hex
        missing_url = store.sign_url(missing_id, int(time.time()) + 300)
        assert (await client.get(missing_url)).status_code == 404

        # Dual-key rotation: URL signed with previous secret still verifies
        prev_store = ImageStore(secret=b"p" * 40, backend=store.backend)
        prev_url = prev_store.sign_url(image_id, int(time.time()) + 300)
        assert (await client.get(prev_url)).status_code == 200


@pytest.mark.asyncio
async def test_r11_image_store_memory_and_redis_parity():
    mem = MemoryImageStore(max_bytes=4096)
    fake_r = fakeredis.aioredis.FakeRedis(decode_responses=False)
    red = RedisImageStore(max_bytes=4096, client=fake_r)

    blob_a = b"A" * 2048
    blob_b = b"B" * 2048
    blob_c = b"C" * 2048

    for backend in (mem, red):
        now = time.time()
        id_a = await backend.put(blob_a, ttl_s=60, now=now)
        id_b = await backend.put(blob_b, ttl_s=60, now=now + 1)
        assert await backend.get(id_a, now=now + 1) == blob_a
        assert await backend.get(id_b, now=now + 1) == blob_b

        # Third 2048-byte blob exceeds 4096 cap -> evicts oldest (id_a)
        id_c = await backend.put(blob_c, ttl_s=60, now=now + 2)
        assert await backend.get(id_a, now=now + 2) is None
        assert await backend.get(id_b, now=now + 2) == blob_b
        assert await backend.get(id_c, now=now + 2) == blob_c

        assert await backend.delete(id_b) is True
        assert await backend.get(id_b, now=now + 2) is None

        # Oversized single blob rejected
        with pytest.raises(ValueError, match="exceeds"):
            await backend.put(b"X" * 5000, ttl_s=60, now=now + 3)

    # Memory TTL expiration
    t0 = 1_700_000_000.0
    exp_id = await mem.put(b"Z" * 100, ttl_s=10, now=t0)
    assert await mem.get(exp_id, now=t0 + 5) == b"Z" * 100
    assert await mem.get(exp_id, now=t0 + 11) is None
    await fake_r.aclose()


@pytest.mark.asyncio
async def test_comfy_client_helpers_and_validation_edges(fake_comfy: RunningFakeComfy):
    from backend.providers.comfy_client import _extract_queue_prompt_ids, http_to_ws

    assert http_to_ws("https://comfy.example.com/") == "wss://comfy.example.com"
    assert http_to_ws("http://127.0.0.1:8188/") == "ws://127.0.0.1:8188"
    assert http_to_ws("ws://127.0.0.1:8188") == "ws://127.0.0.1:8188"

    assert _extract_queue_prompt_ids("not-a-list") == set()
    assert _extract_queue_prompt_ids([[1, "p1"], {"prompt_id": "p2"}]) == {"p1", "p2"}

    # PNG validation edge cases
    # 1. Missing IHDR as first chunk
    bad_first = b"\x89PNG\r\n\x1a\n" + _png_chunk(b"tEXt", b"k\x00v" + b"x" * 20) + _png_chunk(b"IEND", b"")
    with pytest.raises(ComfyValidationError, match="IHDR"):
        validate_png_bytes(bad_first, 1024, 1024, 1024 * 1024)

    # 2. Zero dimensions in IHDR
    zero_ihdr = struct.pack(">IIBBBBB", 0, 1024, 8, 2, 0, 0, 0)
    zero_png = b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", zero_ihdr) + _png_chunk(b"IEND", b"")
    with pytest.raises(ComfyValidationError, match="non-positive"):
        validate_png_bytes(zero_png, 0, 1024, 1024 * 1024)

    # 3. Invalid compression/filter/interlace byte in IHDR
    bad_comp_ihdr = struct.pack(">IIBBBBB", 1024, 1024, 8, 2, 1, 0, 0)
    bad_comp_png = b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", bad_comp_ihdr) + _png_chunk(b"IEND", b"")
    with pytest.raises(ComfyValidationError, match="compression"):
        validate_png_bytes(bad_comp_png, 1024, 1024, 1024 * 1024)

    # 4. Corrupt non-IHDR chunk CRC
    good = make_valid_png(1024, 1024)
    corrupt_idat = bytearray(good)
    corrupt_idat[40] ^= 0xFF
    with pytest.raises(ComfyValidationError, match="CRC mismatch"):
        validate_png_bytes(bytes(corrupt_idat), 1024, 1024, 1024 * 1024)

    # 5. Non-zero IEND length
    ihdr_ok = struct.pack(">IIBBBBB", 1024, 1024, 8, 2, 0, 0, 0)
    bad_iend = b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr_ok) + _png_chunk(b"IEND", b"x")
    with pytest.raises(ComfyValidationError, match="zero length"):
        validate_png_bytes(bad_iend, 1024, 1024, 1024 * 1024)

    # 6. Truncated before IEND (valid IHDR + valid IDAT, no IEND)
    no_iend = b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr_ok) + _png_chunk(b"IDAT", zlib.compress(b"\x00" * 16))
    with pytest.raises(ComfyValidationError, match="missing IEND"):
        validate_png_bytes(no_iend, 1024, 1024, 1024 * 1024)

    # 7. generate_image data-URL wrapper + cancel_job not_found + health unreachable
    fake_comfy.state.reset(scenario="normal")
    cfg = load_settings({"ENV": "development", "COMFY_HTTP_URL": fake_comfy.http_url, "COMFY_TIMEOUT": "5"})
    client = ComfyClient(cfg)
    data_url, seed, w, h = await client.generate_image("sunset", "1:1", 55, lambda v, m: asyncio.sleep(0))
    assert data_url.startswith("data:image/png;base64,")
    assert (seed, w, h) == (55, 1024, 1024)

    assert await client.cancel_job("nonexistent-prompt-id") == "not_found"

    dead_cfg = load_settings({"ENV": "development", "COMFY_HTTP_URL": "http://127.0.0.1:1"})
    dead_client = ComfyClient(dead_cfg)
    ok, _ = await dead_client.health()
    assert ok is False


@pytest.mark.asyncio
async def test_comfy_client_protocol_edges(fake_comfy: RunningFakeComfy, monkeypatch):
    # Default ComfyClient() constructor without cfg
    monkeypatch.setenv("COMFY_HTTP_URL", fake_comfy.http_url)
    default_client = ComfyClient()
    assert default_client.http_url == fake_comfy.http_url

    # Truncated binary frame (<= 8 bytes) on terminal node
    fake_comfy.state.reset(scenario="normal")
    # Also test validate_png_bytes truncated < 45 bytes
    with pytest.raises(ComfyValidationError, match="truncated"):
        validate_png_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 10, 1024, 1024, 1024 * 1024)

    # Test cancel_job when ComfyUI is unreachable (hits queue check error + interrupt fallback error cleanly)
    dead_cfg = load_settings({"ENV": "development", "COMFY_HTTP_URL": "http://127.0.0.1:1"})
    dead_client = ComfyClient(dead_cfg)
    assert await dead_client.cancel_job("pid-dead") == "interrupted_fallback"
