import asyncio
import base64
import json
import os
import random
import struct
import time
import uuid
from pathlib import Path
from typing import Awaitable, Callable

import httpx
import websockets

ASPECTS = {"1:1": (1024, 1024), "16:9": (1344, 768), "9:16": (768, 1344), "4:5": (896, 1152)}
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
WORKFLOW_PATH = Path(__file__).resolve().parent.parent / "workflows" / "z_image_turbo_api.json"


class ComfyExecutionError(Exception):
    pass


def http_to_ws(url: str) -> str:
    url = url.rstrip("/")
    if url.startswith("https://"):
        return "wss://" + url[8:]
    if url.startswith("http://"):
        return "ws://" + url[7:]
    return url


class ComfyClient:
    def __init__(self) -> None:
        self.http_url = os.getenv("COMFY_HTTP_URL", "http://127.0.0.1:8188").rstrip("/")
        ws = os.getenv("COMFY_WS_URL", "").strip()
        self.ws_base = (http_to_ws(ws) if ws else http_to_ws(self.http_url)).removesuffix("/ws")
        self.total_timeout = float(os.getenv("COMFY_TIMEOUT", "90"))
        self.drain = 3.0
        self.terminal_node = "10"

    def _build(self, prompt: str, aspect_ratio: str, seed: int) -> tuple[dict, int, int]:
        wf = json.loads(WORKFLOW_PATH.read_text())
        w, h = ASPECTS.get(aspect_ratio, ASPECTS["1:1"])
        wf["5"]["inputs"]["width"] = w
        wf["5"]["inputs"]["height"] = h
        wf["6"]["inputs"]["text"] = prompt
        wf["8"]["inputs"]["seed"] = seed
        return wf, w, h

    async def generate_image(
        self,
        prompt: str,
        aspect_ratio: str,
        seed: int | None,
        progress_cb: Callable[[int, int], Awaitable[None]],
    ) -> tuple[str, int, int, int]:
        seed = seed if isinstance(seed, int) and 0 <= seed < 2**64 else random.getrandbits(64)
        wf, width, height = self._build(prompt, aspect_ratio, seed)
        client_id = uuid.uuid4().hex
        deadline = time.monotonic() + self.total_timeout
        try:
            async with websockets.connect(f"{self.ws_base}/ws?clientId={client_id}", max_size=64 * 1024 * 1024, open_timeout=10, ping_interval=20) as ws:
                async with httpx.AsyncClient(timeout=15.0) as http:
                    r = await http.post(f"{self.http_url}/prompt", json={"prompt": wf, "client_id": client_id})
                if r.status_code != 200:
                    raise ComfyExecutionError(f"ComfyUI rejected workflow (HTTP {r.status_code}): {r.text[:400]}")
                prompt_id = r.json().get("prompt_id")
                if not prompt_id:
                    raise ComfyExecutionError("ComfyUI returned no prompt_id.")

                current_node: str | None = None
                captured_png: bytes | None = None
                execution_done = False
                done_at: float | None = None

                while True:
                    now = time.monotonic()
                    if captured_png is not None and execution_done:
                        break
                    if now >= deadline:
                        raise ComfyExecutionError("ComfyUI timed out waiting for the image.")
                    wait = deadline - now
                    if done_at is not None:
                        wait = min(wait, done_at + self.drain - now)
                        if wait <= 0:
                            raise ComfyExecutionError("Execution finished but no PNG frame arrived (is SaveImageWebsocket available?).")
                    try:
                        frame = await asyncio.wait_for(ws.recv(), timeout=wait)
                    except asyncio.TimeoutError:
                        continue
                    if isinstance(frame, bytes):
                        if current_node == self.terminal_node and len(frame) > 8:
                            struct.unpack(">II", frame[:8])
                            png = frame[8:]
                            if png.startswith(PNG_MAGIC):
                                captured_png = png
                        continue
                    try:
                        msg = json.loads(frame)
                    except json.JSONDecodeError:
                        continue
                    data = msg.get("data") or {}
                    mtype = msg.get("type")
                    if data.get("prompt_id") != prompt_id:
                        continue
                    if mtype in ("execution_error", "execution_interrupted"):
                        raise ComfyExecutionError(f"{mtype}: {data.get('exception_message', 'workflow failed')} (node {data.get('node_id', data.get('node', '?'))})")
                    if mtype == "executing":
                        current_node = data.get("node")
                        if current_node is None:
                            execution_done = True
                            done_at = time.monotonic()
                        else:
                            current_node = str(current_node)
                    elif mtype == "execution_success":
                        execution_done = True
                        done_at = done_at or time.monotonic()
                    elif mtype == "progress":
                        await progress_cb(int(data.get("value", 0)), int(data.get("max", 0)))
        except ComfyExecutionError:
            raise
        except (websockets.WebSocketException, httpx.HTTPError, OSError) as e:
            raise ComfyExecutionError(f"Cannot reach ComfyUI at {self.http_url}: {e}") from e
        data_url = "data:image/png;base64," + base64.b64encode(captured_png).decode()
        return data_url, seed, width, height
