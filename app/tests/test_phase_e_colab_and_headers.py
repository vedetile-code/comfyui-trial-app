"""Phase E tests: R7 (Colab token proxy), R12 (hygiene + secret rotation),
R13 (supply chain & containers), R14 (security headers & CSP)."""
from __future__ import annotations

import asyncio
import importlib.util
import socket
import struct
import zlib
from pathlib import Path

import httpx
import pytest
import uvicorn
import websockets
import yaml
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

import backend.main as main_mod
from backend.config import load_settings
from backend.security.age_gate import AgeGate
from backend.security.image_store import ImageStore, MemoryImageStore
from backend.security.trial_manager import TrialManager

REPO_ROOT = Path(__file__).resolve().parents[2]
APP_ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_valid_png(w: int = 2, h: int = 2) -> bytes:
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = _chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
    raw = b"".join(b"\x00" + b"\x00\x00\x00" * w for _ in range(h))
    idat = _chunk(b"IDAT", zlib.compress(raw))
    iend = _chunk(b"IEND", b"")
    return sig + ihdr + idat + iend


def _load_colab_module():
    path = APP_ROOT / "scripts" / "colab_comfy_server.py"
    spec = importlib.util.spec_from_file_location("colab_comfy_server", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def _start_uvicorn(app: FastAPI, port: int) -> tuple[uvicorn.Server, asyncio.Task]:
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(cfg)
    task = asyncio.create_task(server.serve())
    for _ in range(100):
        if server.started:
            return server, task
        await asyncio.sleep(0.05)
    raise RuntimeError(f"uvicorn did not start on port {port}")


# ---------------------------------------------------------------------------
# R7: Colab tunnel token proxy
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r7_colab_proxy_enforces_token_on_http_and_ws():
    colab = _load_colab_module()
    token = "test-comfy-secret-token-32bytes-ok"

    # Local echo upstream (HTTP + WS)
    upstream = FastAPI()

    @upstream.post("/prompt")
    async def echo_prompt(req: Request):
        data = await req.json()
        return JSONResponse({
            "echo": data,
            "saw_token_header": "x-comfy-token" in {k.lower() for k in req.headers},
        })

    @upstream.websocket("/ws")
    async def echo_ws(ws: WebSocket):
        await ws.accept()
        msg = await ws.receive_text()
        await ws.send_text(f"echo:{msg}")
        raw = await ws.receive_bytes()
        await ws.send_bytes(b"bin:" + raw)
        await ws.close()

    up_port = _free_port()
    px_port = _free_port()
    up_srv, up_task = await _start_uvicorn(upstream, up_port)

    proxy_app = colab.create_proxy_app(
        upstream_http=f"http://127.0.0.1:{up_port}",
        upstream_ws=f"ws://127.0.0.1:{up_port}",
        auth_token=token,
    )
    px_srv, px_task = await _start_uvicorn(proxy_app, px_port)

    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{px_port}", timeout=5.0) as client:
            # Missing token -> 401
            r_miss = await client.post("/prompt", json={"a": 1})
            assert r_miss.status_code == 401

            # Wrong token -> 401
            r_bad = await client.post("/prompt", json={"a": 1}, headers={"X-Comfy-Token": "wrong"})
            assert r_bad.status_code == 401

            # Valid token -> 200 and token stripped before upstream
            r_ok = await client.post("/prompt", json={"a": 1}, headers={"X-Comfy-Token": token})
            assert r_ok.status_code == 200
            body = r_ok.json()
            assert body["echo"] == {"a": 1}
            assert body["saw_token_header"] is False

        ws_url = f"ws://127.0.0.1:{px_port}/ws?clientId=abc"

        # WS missing token -> rejected (HTTP 401 or close 1008)
        with pytest.raises((websockets.exceptions.InvalidStatus, websockets.exceptions.ConnectionClosedError)):
            async with websockets.connect(ws_url):
                pass

        # WS wrong token -> rejected
        with pytest.raises((websockets.exceptions.InvalidStatus, websockets.exceptions.ConnectionClosedError)):
            async with websockets.connect(ws_url, additional_headers={"X-Comfy-Token": "bad"}):
                pass

        # WS valid token -> echoes both text and binary frames
        async with websockets.connect(ws_url, additional_headers={"X-Comfy-Token": token}) as ws:
            await ws.send("hello")
            assert await ws.recv() == "echo:hello"
            await ws.send(b"\x01\x02\x03")
            assert await ws.recv() == b"bin:\x01\x02\x03"
    finally:
        px_srv.should_exit = True
        up_srv.should_exit = True
        await asyncio.gather(px_task, up_task, return_exceptions=True)


def test_r7_colab_script_drops_wildcard_cors_and_fronts_proxy():
    src = (APP_ROOT / "scripts" / "colab_comfy_server.py").read_text(encoding="utf-8")
    assert "--enable-cors-header" not in src
    assert "127.0.0.1" in src
    assert "PROXY_PORT = 8189" in src
    assert "COMFY_AUTH_TOKEN" in src
    assert "sys.exit(1)" in src
    assert "[LEGAL-REVIEW]" in src


# ---------------------------------------------------------------------------
# R12: Secrets hygiene & dual-key rotation
# ---------------------------------------------------------------------------


def test_r12_gitignore_and_dockerignore_exclude_env():
    gi = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    di = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
    for text in (gi, di):
        lines = [l.strip() for l in text.splitlines() if l.strip() and not l.strip().startswith("#")]
        assert ".env" in lines
        assert ".env.*" in lines
        assert "!.env.example" in lines


@pytest.mark.asyncio
async def test_r12_dual_key_rotation_end_to_end(monkeypatch):
    secret_v1 = "a" * 64
    secret_v2 = "b" * 64

    cfg_v1 = load_settings({
        "ENV": "development",
        "TRIAL_SECRET": secret_v1,
        "FRONTEND_ORIGINS": "http://localhost:3000",
        "IMAGE_DELIVERY": "url",
    })
    trial_v1 = TrialManager(cfg_v1)
    age_v1 = AgeGate(trial_v1.secret, previous_secret=trial_v1.previous_secret)
    img_v1 = ImageStore(cfg_v1, secret=trial_v1.secret, previous_secret=trial_v1.previous_secret)

    monkeypatch.setattr(main_mod, "settings", cfg_v1)
    monkeypatch.setattr(main_mod, "trial", trial_v1)
    monkeypatch.setattr(main_mod, "age_gate", age_v1)
    monkeypatch.setattr(main_mod, "image_store", img_v1)

    png_bytes = _make_valid_png()
    image_id, signed_url = await img_v1.store_and_sign(png_bytes)

    transport = ASGITransport(app=main_mod.app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Mint trial token + age_ok token under v1
        r_trial = await client.get("/api/trial", headers={"X-Device-FP": "fp1"})
        assert r_trial.status_code == 200
        old_trial_token = r_trial.json()["trial_token"]
        tid = trial_v1._verify_raw_token(old_trial_token)
        assert tid is not None

        r_age = await client.post(
            "/api/age-confirm",
            json={"confirm18": True},
            headers={
                "Origin": "http://localhost:3000",
                "X-Device-FP": "fp1",
                "Authorization": f"Trial {old_trial_token}",
            },
        )
        assert r_age.status_code == 200
        old_age_token = r_age.json()["age_token"]

    # Rotate to v2 with v1 in TRIAL_SECRET_PREVIOUS, keeping the same backing stores
    cfg_v2 = load_settings({
        "ENV": "development",
        "TRIAL_SECRET": secret_v2,
        "TRIAL_SECRET_PREVIOUS": secret_v1,
        "FRONTEND_ORIGINS": "http://localhost:3000",
        "IMAGE_DELIVERY": "url",
    })
    trial_v2 = TrialManager(cfg_v2)
    age_v2 = AgeGate(trial_v2.secret, previous_secret=trial_v2.previous_secret)
    img_v2 = ImageStore(cfg_v2, secret=trial_v2.secret, previous_secret=trial_v2.previous_secret, backend=img_v1.backend)

    monkeypatch.setattr(main_mod, "settings", cfg_v2)
    monkeypatch.setattr(main_mod, "trial", trial_v2)
    monkeypatch.setattr(main_mod, "age_gate", age_v2)
    monkeypatch.setattr(main_mod, "image_store", img_v2)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Old trial token verifies under v2 (dual-key)
        assert trial_v2._verify_raw_token(old_trial_token) == tid

        # 2. Old age_ok token verifies under v2 (dual-key)
        assert age_v2.verify_token(old_age_token, tid) is True
        # And newly issued age_ok token is signed with v2 (rejected by v1-only verifier)
        new_age_token = age_v2.issue_token(tid)
        assert age_v2.verify_token(new_age_token, tid) is True
        assert age_v1.verify_token(new_age_token, tid) is False

        # 3. Old signed image URL still downloads under v2
        r_img = await client.get(signed_url)
        assert r_img.status_code == 200
        assert r_img.content == png_bytes


# ---------------------------------------------------------------------------
# R13: Supply chain, containers, Caddy prod compose, CI
# ---------------------------------------------------------------------------


def test_r13_containers_compose_and_pinned_requirements():
    be_df = (APP_ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
    fe_df = (APP_ROOT / "frontend" / "Dockerfile").read_text(encoding="utf-8")
    for df in (be_df, fe_df):
        assert "USER 10001:10001" in df
        assert "HEALTHCHECK" in df
        assert "UNRESOLVED: run scripts/pin_digests.sh" in df

    compose = yaml.safe_load((APP_ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    for name in ("caddy", "redis", "backend", "frontend"):
        svc = services[name]
        assert svc.get("read_only") is True, f"{name} missing read_only: true"
        assert "no-new-privileges:true" in svc.get("security_opt", []), f"{name} missing no-new-privileges"
        assert "ALL" in svc.get("cap_drop", []), f"{name} missing cap_drop: [ALL]"
        assert "healthcheck" in svc, f"{name} missing healthcheck"

    # Backend port must NOT be published externally
    assert "ports" not in services["backend"]
    assert "8000" in [str(p) for p in services["backend"].get("expose", [])]

    # Redis uses noeviction on private internal network
    redis_cmd = " ".join(str(x) for x in services["redis"]["command"])
    assert "noeviction" in redis_cmd
    assert compose["networks"]["internal"].get("internal") is True

    # Requirements pinned with == (no >=)
    reqs = (APP_ROOT / "backend" / "requirements.txt").read_text(encoding="utf-8")
    dep_lines = [l.strip() for l in reqs.splitlines() if l.strip() and not l.strip().startswith("#")]
    assert len(dep_lines) >= 8
    for line in dep_lines:
        assert ">=" not in line, f"Unpinned requirement: {line}"
        assert "==" in line, f"Requirement missing == pin: {line}"

    # Supporting files exist
    assert (APP_ROOT / "Caddyfile").is_file()
    assert (APP_ROOT / "scripts" / "pin_digests.sh").is_file()
    assert (APP_ROOT / "frontend" / "package-lock.json").is_file()
    ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    for kw in ("services:", "redis:", "gitleaks", "pip-audit", "npm audit --omit=dev", "trivy", "sbom"):
        assert kw in ci_text


# ---------------------------------------------------------------------------
# R14: Security headers & CSP
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r14_api_security_headers_dev_and_prod(monkeypatch):
    transport = ASGITransport(app=main_mod.app)

    # 1. Development mode: no HSTS, same-site CORP on /api/image
    cfg_dev = load_settings({
        "ENV": "development",
        "TRIAL_SECRET": "c" * 64,
        "FRONTEND_ORIGINS": "http://localhost:3000",
        "COOKIE_CROSS_SITE": "false",
        "IMAGE_DELIVERY": "url",
    })
    trial_dev = TrialManager(cfg_dev)
    img_dev = ImageStore(cfg_dev, secret=trial_dev.secret)
    monkeypatch.setattr(main_mod, "settings", cfg_dev)
    monkeypatch.setattr(main_mod, "trial", trial_dev)
    monkeypatch.setattr(main_mod, "image_store", img_dev)

    _, signed_url = await img_dev.store_and_sign(_make_valid_png())

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r_trial = await client.get("/api/trial", headers={"X-Device-FP": "fp1"})
        assert r_trial.status_code == 200
        assert r_trial.headers["x-content-type-options"] == "nosniff"
        assert r_trial.headers["x-frame-options"] == "DENY"
        assert r_trial.headers["referrer-policy"] == "strict-origin-when-cross-origin"
        assert "camera=()" in r_trial.headers["permissions-policy"]
        assert r_trial.headers["cross-origin-opener-policy"] == "same-origin"
        assert r_trial.headers["cross-origin-resource-policy"] == "same-site"
        assert r_trial.headers["cache-control"] == "no-store"
        assert "default-src 'none'" in r_trial.headers["content-security-policy"]
        assert "strict-transport-security" not in r_trial.headers

        r_img = await client.get(signed_url)
        assert r_img.status_code == 200
        assert r_img.headers["cross-origin-resource-policy"] == "same-site"
        assert r_img.headers["cache-control"] == "private, no-store"
        assert "strict-transport-security" not in r_img.headers

    # 2. Production mode + COOKIE_CROSS_SITE=true: HSTS present, cross-origin CORP on /api/image
    cfg_prod = load_settings({
        "ENV": "production",
        "TRIAL_SECRET": "d" * 64,
        "REDIS_URL": "redis://127.0.0.1:6379/0",
        "COOKIE_SECURE": "true",
        "COOKIE_CROSS_SITE": "true",
        "FRONTEND_ORIGINS": "https://app.example.com",
        "COMFY_HTTP_URL": "http://127.0.0.1:8188",
        "IMAGE_DELIVERY": "url",
    })
    img_prod = ImageStore(cfg_prod, secret=cfg_prod.trial_secret.encode("utf-8"), backend=MemoryImageStore())
    monkeypatch.setattr(main_mod, "settings", cfg_prod)
    monkeypatch.setattr(main_mod, "image_store", img_prod)
    _, signed_url_prod = await img_prod.store_and_sign(_make_valid_png())

    async with AsyncClient(transport=transport, base_url="https://api.example.com") as client:
        r_health = await client.get("/api/health")
        assert r_health.status_code == 200
        assert r_health.headers["strict-transport-security"] == "max-age=63072000; includeSubDomains; preload"
        assert r_health.headers["cross-origin-resource-policy"] == "same-site"

        r_chat_err = await client.post("/api/chat", json={"messages": [{"role": "user", "content": "hi"}]})
        # Even CSRF 403 error responses carry security headers + HSTS
        assert r_chat_err.status_code == 403
        assert r_chat_err.headers["strict-transport-security"] == "max-age=63072000; includeSubDomains; preload"
        assert r_chat_err.headers["x-content-type-options"] == "nosniff"

        r_img_prod = await client.get(signed_url_prod)
        assert r_img_prod.status_code == 200
        assert r_img_prod.headers["cross-origin-resource-policy"] == "cross-origin"
        assert r_img_prod.headers["strict-transport-security"] == "max-age=63072000; includeSubDomains; preload"


def test_r14_frontend_caddy_and_lovable_headers_configured():
    next_cfg = (APP_ROOT / "frontend" / "next.config.mjs").read_text(encoding="utf-8")
    assert 'output: "standalone"' in next_cfg
    assert "X-Content-Type-Options" in next_cfg
    assert "X-Frame-Options" in next_cfg
    assert "Strict-Transport-Security" in next_cfg

    mw = (APP_ROOT / "frontend" / "src" / "middleware.ts").read_text(encoding="utf-8")
    assert "x-nonce" in mw
    assert "frame-ancestors 'none'" in mw
    assert "Content-Security-Policy" in mw

    caddy = (APP_ROOT / "Caddyfile").read_text(encoding="utf-8")
    assert "Strict-Transport-Security" in caddy
    assert "X-Content-Type-Options" in caddy
    assert "reverse_proxy backend:8000" in caddy

    lovable = (REPO_ROOT / "docs" / "LOVABLE_HEADERS.md").read_text(encoding="utf-8")
    assert "Content-Security-Policy" in lovable
    assert "Cross-Origin-Resource-Policy" in lovable
