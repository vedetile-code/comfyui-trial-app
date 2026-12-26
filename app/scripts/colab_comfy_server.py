# Google Colab (Runtime > T4 GPU): run this file in one cell with `!python colab_comfy_server.py` or paste it.
# [LEGAL-REVIEW] Personal/dev/demo use only. Respect Google Colab's Terms of Service and usage limits;
# do NOT attempt to circumvent Colab idle policies or run production workloads on Colab free tier.
from __future__ import annotations

import asyncio
import hmac
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any

import httpx
import uvicorn
import websockets
from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

ROOT = "/content/ComfyUI"
HF = "https://huggingface.co/Comfy-Org/z_image_turbo/resolve/main/split_files"
FILES = {
    "models/text_encoders/qwen_3_4b.safetensors": f"{HF}/text_encoders/qwen_3_4b.safetensors",
    "models/diffusion_models/z_image_turbo_bf16.safetensors": f"{HF}/diffusion_models/z_image_turbo_bf16.safetensors",
    "models/vae/ae.safetensors": f"{HF}/vae/ae.safetensors",
}

COMFY_HOST = "127.0.0.1"
COMFY_PORT = 8188
PROXY_HOST = "127.0.0.1"
PROXY_PORT = 8189

_HOP_BY_HOP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "x-comfy-token",
})


def _constant_time_token_ok(provided: str | None, expected: str) -> bool:
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.strip().encode("utf-8"), expected.encode("utf-8"))


class _TokenAuthASGIMiddleware:
    """Reject every HTTP request and WebSocket upgrade missing a valid X-Comfy-Token."""

    def __init__(self, app: Any, auth_token: str) -> None:
        self.app = app
        self.auth_token = auth_token

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        scope_type = scope.get("type")
        if scope_type not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        provided: str | None = None
        for k, v in scope.get("headers") or ():
            if k.lower() == b"x-comfy-token":
                provided = v.decode("latin-1")
                break

        if not _constant_time_token_ok(provided, self.auth_token):
            if scope_type == "http":
                resp = JSONResponse({"error": "unauthorized"}, status_code=401)
                await resp(scope, receive, send)
                return
            # WebSocket upgrade denial: prefer ASGI http.response.denial (HTTP 401) if supported,
            # else close with policy violation 1008.
            extensions = scope.get("extensions") or {}
            if "websocket.http.response" in extensions:
                await send({
                    "type": "websocket.http.response.start",
                    "status": 401,
                    "headers": [(b"content-type", b"application/json")],
                })
                await send({
                    "type": "websocket.http.response.body",
                    "body": b'{"error":"unauthorized"}',
                    "more_body": False,
                })
                return
            await send({"type": "websocket.close", "code": 1008, "reason": "Unauthorized"})
            return

        await self.app(scope, receive, send)


def create_proxy_app(
    upstream_http: str = f"http://{COMFY_HOST}:{COMFY_PORT}",
    upstream_ws: str = f"ws://{COMFY_HOST}:{COMFY_PORT}",
    auth_token: str = "",
) -> FastAPI:
    """Create a FastAPI reverse proxy that gates all HTTP and WebSocket traffic behind X-Comfy-Token."""
    if not auth_token:
        raise ValueError("create_proxy_app requires a non-empty auth_token")

    upstream_http = upstream_http.rstrip("/")
    upstream_ws = upstream_ws.rstrip("/")

    app = FastAPI(title="ComfyUI Token Proxy", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(_TokenAuthASGIMiddleware, auth_token=auth_token)

    @app.get("/_proxy_health")
    async def proxy_health() -> dict[str, str]:
        return {"status": "ok"}

    @app.websocket("/{full_path:path}")
    async def proxy_websocket(websocket: WebSocket, full_path: str) -> None:
        await websocket.accept()
        qs = websocket.url.query
        target = f"{upstream_ws}/{full_path}" + (f"?{qs}" if qs else "")
        try:
            async with websockets.connect(target, max_size=32 * 1024 * 1024) as up_ws:
                async def client_to_upstream() -> None:
                    try:
                        while True:
                            msg = await websocket.receive()
                            msg_type = msg.get("type")
                            if msg_type == "websocket.disconnect":
                                break
                            if msg.get("text") is not None:
                                await up_ws.send(msg["text"])
                            elif msg.get("bytes") is not None:
                                await up_ws.send(msg["bytes"])
                    except WebSocketDisconnect:
                        pass

                async def upstream_to_client() -> None:
                    async for frame in up_ws:
                        if isinstance(frame, bytes):
                            await websocket.send_bytes(frame)
                        else:
                            await websocket.send_text(frame)

                t1 = asyncio.create_task(client_to_upstream())
                t2 = asyncio.create_task(upstream_to_client())
                done, pending = await asyncio.wait(
                    {t1, t2}, return_when=asyncio.FIRST_COMPLETED
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                for task in done:
                    if not task.cancelled():
                        exc = task.exception()
                        if exc is not None and not isinstance(exc, (WebSocketDisconnect, websockets.exceptions.ConnectionClosed)):
                            raise exc
        except Exception:
            try:
                await websocket.close(code=1011)
            except Exception:
                pass
        else:
            try:
                await websocket.close()
            except Exception:
                pass

    @app.api_route(
        "/{full_path:path}",
        methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"],
    )
    async def proxy_http(request: Request, full_path: str) -> Response:
        qs = request.url.query
        target = f"{upstream_http}/{full_path}" + (f"?{qs}" if qs else "")
        fwd_headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in _HOP_BY_HOP_HEADERS
        }
        body = await request.body()
        try:
            async with httpx.AsyncClient(timeout=120.0) as client:
                up = await client.request(
                    method=request.method,
                    url=target,
                    headers=fwd_headers,
                    content=body,
                )
        except httpx.HTTPError:
            return JSONResponse({"error": "upstream_unavailable"}, status_code=502)

        resp_headers = {
            k: v
            for k, v in up.headers.items()
            if k.lower() not in _HOP_BY_HOP_HEADERS
        }
        return Response(content=up.content, status_code=up.status_code, headers=resp_headers)

    return app


def get_or_generate_token() -> str:
    env_tok = os.getenv("COMFY_AUTH_TOKEN", "").strip()
    if env_tok:
        return env_tok
    return secrets.token_urlsafe(32)


def sh(cmd: str, **kw: Any) -> None:
    print(f"$ {cmd}", flush=True)
    subprocess.run(cmd, shell=True, check=True, **kw)


def setup() -> None:
    if not os.path.isdir(ROOT):
        sh(f"git clone --depth 1 https://github.com/comfyanonymous/ComfyUI {ROOT}")
    sh(f"{sys.executable} -m pip install -q -r {ROOT}/requirements.txt")
    sh(f"{sys.executable} -m pip install -q fastapi uvicorn httpx websockets")
    for rel, url in FILES.items():
        dest = os.path.join(ROOT, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.exists(dest) and os.path.getsize(dest) > 1_000_000:
            continue
        sh(f'wget -q --show-progress -c -O "{dest}" "{url}"')


def start_comfy() -> subprocess.Popen:
    # Server-to-server behind token proxy: no wildcard CORS header.
    cmd = [sys.executable, "main.py", "--listen", COMFY_HOST, "--port", str(COMFY_PORT)]
    p = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    threading.Thread(
        target=lambda: [print("[comfy]", line, end="") for line in (p.stdout or [])],
        daemon=True,
    ).start()
    for _ in range(180):
        try:
            urllib.request.urlopen(f"http://{COMFY_HOST}:{COMFY_PORT}/system_stats", timeout=2)
            return p
        except Exception:
            time.sleep(2)
    raise RuntimeError("ComfyUI did not start within 6 minutes")


def start_proxy(auth_token: str, timeout_s: float = 20.0) -> uvicorn.Server:
    proxy_app = create_proxy_app(
        upstream_http=f"http://{COMFY_HOST}:{COMFY_PORT}",
        upstream_ws=f"ws://{COMFY_HOST}:{COMFY_PORT}",
        auth_token=auth_token,
    )
    config = uvicorn.Config(
        proxy_app,
        host=PROXY_HOST,
        port=PROXY_PORT,
        log_level="warning",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + timeout_s
    health_url = f"http://{PROXY_HOST}:{PROXY_PORT}/_proxy_health"
    while time.monotonic() < deadline:
        req = urllib.request.Request(health_url, headers={"X-Comfy-Token": auth_token})
        try:
            with urllib.request.urlopen(req, timeout=2) as resp:
                if resp.status == 200:
                    return server
        except Exception:
            time.sleep(0.5)

    print(
        f"[FATAL] ComfyUI token proxy failed to bind or respond healthy on "
        f"http://{PROXY_HOST}:{PROXY_PORT} within {timeout_s:.0f}s. Refusing to start tunnel.",
        file=sys.stderr,
        flush=True,
    )
    sys.exit(1)


def start_tunnel() -> str:
    exe = "/content/cloudflared"
    if not os.path.exists(exe):
        sh(
            f"wget -q -O {exe} "
            "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 "
            f"&& chmod +x {exe}"
        )
    # Front the authenticated token proxy on 127.0.0.1:8189 — NEVER ComfyUI (8188) directly.
    p = subprocess.Popen(
        [exe, "tunnel", "--url", f"http://{PROXY_HOST}:{PROXY_PORT}", "--no-autoupdate"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    found: list[str] = []

    def reader() -> None:
        for line in p.stdout or []:
            m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
            if m and not found:
                found.append(m.group(0))

    threading.Thread(target=reader, daemon=True).start()
    for _ in range(90):
        if found:
            return found[0]
        time.sleep(1)
    raise RuntimeError("Cloudflare tunnel URL not found")


def keep_alive() -> None:
    """Periodic local health log for personal/dev sessions.

    [LEGAL-REVIEW] This checks local ComfyUI responsiveness only; it is NOT intended
    to bypass Google Colab idle or usage policies. Respect Google's Terms of Service.
    """
    while True:
        try:
            urllib.request.urlopen(f"http://{COMFY_HOST}:{COMFY_PORT}/system_stats", timeout=5).read()
        except Exception as e:
            print("[healthcheck] warning:", e, flush=True)
        print(f"[healthcheck] {time.strftime('%H:%M:%S')}", flush=True)
        time.sleep(60)


def main() -> None:
    auth_token = get_or_generate_token()
    setup()
    start_comfy()
    start_proxy(auth_token)
    url = start_tunnel()
    ws = "wss://" + url[len("https://"):]
    print("\n" + "=" * 68)
    print("Put these in your backend .env:")
    print(f"COMFY_HTTP_URL={url}")
    print(f"COMFY_WS_URL={ws}")
    print(f"COMFY_AUTH_TOKEN={auth_token}")
    print("-" * 68)
    print("WARNING: Cloudflare Quick Tunnels (*.trycloudflare.com) are ephemeral,")
    print("         have NO uptime SLA, and rotate URLs on every restart.")
    print("NOTE [LEGAL-REVIEW]: Personal/dev/demo use only. Respect Google Colab's")
    print("         Terms of Service and idle/usage policies; do not run production")
    print("         workloads on Colab free tier.")
    print("=" * 68 + "\n", flush=True)
    threading.Thread(target=keep_alive, daemon=True).start()
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
