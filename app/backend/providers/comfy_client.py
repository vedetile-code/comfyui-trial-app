import asyncio
import base64
import json
import logging
import os
import random
import struct
import time
import uuid
import zlib
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import websockets
from websockets.exceptions import PayloadTooBig

from backend.config import Settings, load_settings
from backend.providers.circuit_breaker import CircuitBreaker, CircuitOpenError

logger = logging.getLogger("backend.providers.comfy_client")

ASPECTS = {"1:1": (1024, 1024), "16:9": (1344, 768), "9:16": (768, 1344), "4:5": (896, 1152)}
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
WORKFLOW_PATH = Path(__file__).resolve().parent.parent / "workflows" / "z_image_turbo_api.json"

MAX_PNG_DIMENSION = 8192
MAX_PNG_PIXELS = 4096 * 4096  # 16.7 MP ceiling against decompression-bomb IHDR claims
_MIN_PNG_BYTES = 8 + 25 + 12  # signature + IHDR chunk + IEND chunk


class ComfyExecutionError(Exception):
    pass


class ComfyValidationError(ComfyExecutionError):
    pass


@dataclass
class JobState:
    prompt_id: str | None = None
    started_executing: bool = False
    completed: bool = False


def http_to_ws(url: str) -> str:
    url = url.rstrip("/")
    if url.startswith("https://"):
        return "wss://" + url[8:]
    if url.startswith("http://"):
        return "ws://" + url[7:]
    return url


def validate_png_bytes(
    data: bytes,
    expected_width: int,
    expected_height: int,
    max_bytes: int,
) -> tuple[int, int]:
    """Strictly validate PNG signature, size, IHDR dimensions/CRC, and chunk structure (R11)."""
    if not data:
        raise ComfyValidationError("Empty image payload.")
    if len(data) > max_bytes:
        raise ComfyValidationError(f"PNG payload exceeds MAX_IMAGE_BYTES ({len(data)} > {max_bytes}).")
    if not data.startswith(PNG_MAGIC):
        raise ComfyValidationError("Payload does not start with valid PNG signature.")
    if len(data) < _MIN_PNG_BYTES:
        raise ComfyValidationError("PNG payload is truncated.")

    ihdr_len, ihdr_type = struct.unpack(">I4s", data[8:16])
    if ihdr_len != 13 or ihdr_type != b"IHDR":
        raise ComfyValidationError("PNG missing valid IHDR chunk.")

    ihdr_crc_expected = struct.unpack(">I", data[29:33])[0]
    ihdr_crc_actual = zlib.crc32(data[12:29]) & 0xFFFFFFFF
    if ihdr_crc_actual != ihdr_crc_expected:
        raise ComfyValidationError("PNG IHDR CRC mismatch.")

    width, height, _bit_depth, _color_type, comp, filt, interlace = struct.unpack(">IIBBBBB", data[16:29])
    if width <= 0 or height <= 0:
        raise ComfyValidationError("PNG IHDR has non-positive dimensions.")
    if width > MAX_PNG_DIMENSION or height > MAX_PNG_DIMENSION or (width * height) > MAX_PNG_PIXELS:
        raise ComfyValidationError(f"PNG IHDR dimensions exceed safety limit ({width}x{height}).")
    if (width, height) != (expected_width, expected_height):
        raise ComfyValidationError(
            f"PNG dimensions {width}x{height} do not match requested {expected_width}x{expected_height}."
        )
    if comp != 0 or filt != 0 or interlace not in (0, 1):
        raise ComfyValidationError("PNG IHDR contains invalid compression/filter/interlace fields.")

    # Walk all chunks to verify structural bounds, CRCs, and IEND termination
    pos = 8
    total_len = len(data)
    saw_iend = False
    while pos < total_len:
        if pos + 12 > total_len:
            raise ComfyValidationError("PNG chunk header is truncated.")
        clen, ctype = struct.unpack(">I4s", data[pos : pos + 8])
        chunk_end = pos + 12 + clen
        if chunk_end > total_len:
            raise ComfyValidationError(f"PNG chunk {ctype!r} is truncated.")
        crc_expected = struct.unpack(">I", data[pos + 8 + clen : chunk_end])[0]
        crc_actual = zlib.crc32(data[pos + 4 : pos + 8 + clen]) & 0xFFFFFFFF
        if crc_actual != crc_expected:
            raise ComfyValidationError(f"PNG chunk {ctype!r} CRC mismatch.")
        if ctype == b"IEND":
            if clen != 0:
                raise ComfyValidationError("PNG IEND chunk must have zero length.")
            saw_iend = True
            break
        pos = chunk_end

    if not saw_iend:
        raise ComfyValidationError("PNG is truncated (missing IEND chunk).")

    return width, height


def _extract_queue_prompt_ids(entries: Any) -> set[str]:
    ids: set[str] = set()
    if not isinstance(entries, list):
        return ids
    for item in entries:
        if isinstance(item, list) and len(item) >= 2 and isinstance(item[1], str):
            ids.add(item[1])
        elif isinstance(item, dict) and isinstance(item.get("prompt_id"), str):
            ids.add(item["prompt_id"])
    return ids


class ComfyClient:
    def __init__(self, cfg: Settings | None = None) -> None:
        if cfg is None:
            try:
                cfg = load_settings()
            except Exception:
                cfg = None
        if cfg is not None:
            self.http_url = cfg.comfy_http_url.rstrip("/")
            ws = cfg.comfy_ws_url.strip()
            self.total_timeout = float(cfg.comfy_timeout)
            self.auth_token = cfg.comfy_auth_token
            self.max_image_bytes = int(cfg.max_image_bytes)
            cb_thresh = int(cfg.cb_failure_threshold)
            cb_timeout = float(cfg.cb_recovery_timeout_s)
        else:
            self.http_url = os.getenv("COMFY_HTTP_URL", "http://127.0.0.1:8188").rstrip("/")
            ws = os.getenv("COMFY_WS_URL", "").strip()
            self.total_timeout = float(os.getenv("COMFY_TIMEOUT", "90"))
            self.auth_token = os.getenv("COMFY_AUTH_TOKEN", "").strip()
            self.max_image_bytes = int(os.getenv("MAX_IMAGE_BYTES", str(12 * 1024 * 1024)))
            cb_thresh = int(os.getenv("CB_FAILURE_THRESHOLD", "3"))
            cb_timeout = float(os.getenv("CB_RECOVERY_TIMEOUT_S", "30.0"))
        self.ws_base = (http_to_ws(ws) if ws else http_to_ws(self.http_url)).removesuffix("/ws")
        self.drain = 3.0
        self.terminal_node = "10"
        self.breaker = CircuitBreaker("comfyui", failure_threshold=cb_thresh, recovery_timeout_s=cb_timeout)

    def _auth_headers(self) -> dict[str, str]:
        if self.auth_token:
            return {"X-Comfy-Token": self.auth_token}
        return {}

    def _build(self, prompt: str, aspect_ratio: str, seed: int) -> tuple[dict, int, int]:
        wf = json.loads(WORKFLOW_PATH.read_text())
        w, h = ASPECTS.get(aspect_ratio, ASPECTS["1:1"])
        wf["5"]["inputs"]["width"] = w
        wf["5"]["inputs"]["height"] = h
        wf["6"]["inputs"]["text"] = prompt
        wf["8"]["inputs"]["seed"] = seed
        return wf, w, h

    async def cancel_job(self, prompt_id: str) -> str:
        """Cancel a running or pending ComfyUI job (R6).

        Checks GET /queue first:
        - If prompt_id is in queue_running: POST /interrupt once.
        - If prompt_id is in queue_pending: POST /queue {"delete": [prompt_id]}.
        - If GET /queue fails defensively: POST /interrupt once.
        - If prompt_id is neither running nor pending: no-op.
        """
        headers = self._auth_headers()
        async with httpx.AsyncClient(timeout=5.0, headers=headers) as http:
            running_ids: set[str] | None = None
            pending_ids: set[str] | None = None
            try:
                q_res = await http.get(f"{self.http_url}/queue")
                if q_res.status_code == 200:
                    payload = q_res.json()
                    if isinstance(payload, dict):
                        running_ids = _extract_queue_prompt_ids(payload.get("queue_running"))
                        pending_ids = _extract_queue_prompt_ids(payload.get("queue_pending"))
            except Exception as e:
                logger.warning("comfy_queue_check_failed prompt_id=%s err=%s", prompt_id, e)

            if running_ids is None or pending_ids is None:
                try:
                    await http.post(f"{self.http_url}/interrupt")
                except Exception as e:
                    logger.warning("comfy_interrupt_fallback_failed prompt_id=%s err=%s", prompt_id, e)
                return "interrupted_fallback"

            if prompt_id in running_ids:
                await http.post(f"{self.http_url}/interrupt")
                return "interrupted"

            if prompt_id in pending_ids:
                await http.post(f"{self.http_url}/queue", json={"delete": [prompt_id]})
                return "deleted"

            return "not_found"

    async def _safe_cancel_job(self, prompt_id: str) -> None:
        try:
            action = await self.cancel_job(prompt_id)
            logger.info("comfy_cancel_job prompt_id=%s action=%s", prompt_id, action)
        except Exception as e:
            logger.warning("comfy_cancel_job_error prompt_id=%s err=%s", prompt_id, e)

    async def generate_image_bytes(
        self,
        prompt: str,
        aspect_ratio: str,
        seed: int | None,
        progress_cb: Callable[[int, int], Awaitable[None]],
        *,
        job_state: JobState | None = None,
    ) -> tuple[bytes, int, int, int]:
        seed = seed if isinstance(seed, int) and 0 <= seed < 2**64 else random.getrandbits(64)
        wf, width, height = self._build(prompt, aspect_ratio, seed)
        client_id = uuid.uuid4().hex
        deadline = time.monotonic() + self.total_timeout
        if not self.breaker.allow_request():
            raise CircuitOpenError("comfyui", retry_after_s=self.breaker.retry_after_s())
        state = job_state if job_state is not None else JobState()
        headers = self._auth_headers()
        ws_max_size = self.max_image_bytes + 64

        try:
            async with websockets.connect(
                f"{self.ws_base}/ws?clientId={client_id}",
                max_size=ws_max_size,
                open_timeout=10,
                ping_interval=20,
                additional_headers=headers or None,
            ) as ws:
                async with httpx.AsyncClient(timeout=15.0, headers=headers) as http:
                    r = await http.post(
                        f"{self.http_url}/prompt",
                        json={"prompt": wf, "client_id": client_id},
                    )
                if r.status_code != 200:
                    raise ComfyExecutionError(f"ComfyUI rejected workflow (HTTP {r.status_code}): {r.text[:400]}")
                prompt_id = r.json().get("prompt_id")
                if not prompt_id:
                    raise ComfyExecutionError("ComfyUI returned no prompt_id.")
                state.prompt_id = str(prompt_id)

                current_node: str | None = None
                saw_terminal_node = False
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
                            raise ComfyExecutionError(
                                "Execution finished but no PNG frame arrived (is SaveImageWebsocket available?)."
                            )
                    try:
                        frame = await asyncio.wait_for(ws.recv(), timeout=wait)
                    except TimeoutError:
                        continue
                    except PayloadTooBig as e:
                        raise ComfyValidationError(f"ComfyUI WebSocket frame exceeded max_size ({ws_max_size}).") from e

                    if isinstance(frame, bytes):
                        accept_binary = current_node == self.terminal_node or (execution_done and saw_terminal_node)
                        if accept_binary:
                            if captured_png is not None:
                                logger.warning("comfy_extra_binary_frame_ignored prompt_id=%s", state.prompt_id)
                                continue
                            if len(frame) <= 8:
                                raise ComfyValidationError("Truncated binary image frame from ComfyUI.")
                            struct.unpack(">II", frame[:8])
                            png = frame[8:]
                            validate_png_bytes(png, width, height, self.max_image_bytes)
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
                        raise ComfyExecutionError(
                            f"{mtype}: {data.get('exception_message', 'workflow failed')} "
                            f"(node {data.get('node_id', data.get('node', '?'))})"
                        )
                    if mtype == "executing":
                        raw_node = data.get("node")
                        if raw_node is None:
                            current_node = None
                            execution_done = True
                            done_at = time.monotonic()
                        else:
                            state.started_executing = True
                            current_node = str(raw_node)
                            if current_node == self.terminal_node:
                                saw_terminal_node = True
                    elif mtype == "execution_success":
                        execution_done = True
                        done_at = done_at or time.monotonic()
                    elif mtype == "progress":
                        await progress_cb(int(data.get("value", 0)), int(data.get("max", 0)))

                if captured_png is None:
                    raise ComfyExecutionError("No image bytes received from ComfyUI.")
                state.completed = True
                self.breaker.record_success()
                return captured_png, seed, width, height
        except ComfyExecutionError:
            self.breaker.record_failure()
            raise
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.breaker.record_failure()
            raise ComfyExecutionError(f"Could not reach ComfyUI at {self.http_url}: {e}") from e
        finally:
            if state.prompt_id and not state.completed:
                cleanup_task = asyncio.create_task(self._safe_cancel_job(state.prompt_id))
                try:
                    await asyncio.shield(cleanup_task)
                except asyncio.CancelledError:
                    with suppress(Exception):
                        await asyncio.wait_for(cleanup_task, timeout=5.0)
                    raise

    async def generate_image(
        self,
        prompt: str,
        aspect_ratio: str,
        seed: int | None,
        progress_cb: Callable[[int, int], Awaitable[None]],
        *,
        job_state: JobState | None = None,
    ) -> tuple[str, int, int, int]:
        png, s, w, h = await self.generate_image_bytes(
            prompt,
            aspect_ratio,
            seed,
            progress_cb,
            job_state=job_state,
        )
        return "data:image/png;base64," + base64.b64encode(png).decode("ascii"), s, w, h

    async def health(self) -> tuple[bool, str]:
        try:
            async with httpx.AsyncClient(timeout=3.0, headers=self._auth_headers()) as http:
                r = await http.get(f"{self.http_url}/system_stats")
                return (r.status_code == 200, self.http_url if r.status_code == 200 else f"HTTP {r.status_code}")
        except Exception as e:
            return False, str(e)
