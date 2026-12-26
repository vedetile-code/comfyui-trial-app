import json
import os
import time
from typing import AsyncGenerator

import httpx

from backend.config import Settings
from backend.observability import estimate_tokens, llm_estimated_tokens_total, llm_first_token_seconds
from backend.providers.circuit_breaker import CircuitBreaker

VISUAL_TOOL = {
    "type": "function",
    "function": {
        "name": "generate_visual_asset",
        "description": "Generate an image from a dense, expanded diffusion prompt. Call this whenever the user asks to draw, create, generate, picture, render or visualize something.",
        "parameters": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Dense diffusion prompt: subject details, pose, lighting, lens (35mm/85mm), composition, textures, mood."},
                "aspect_ratio": {"type": "string", "enum": ["1:1", "16:9", "9:16", "4:5"]},
                "seed": {"type": "integer", "description": "Optional seed for reproducibility."},
            },
            "required": ["prompt"],
        },
    },
}

SYSTEM_PROMPT = """You are Grok-style assistant: witty, direct, helpful and concise. Answer normally in Markdown.
When the user wants a picture, illustration, photo, logo, wallpaper or any visual, do NOT ask clarifying questions. First silently expand their casual request into ONE dense, high-aesthetic English diffusion prompt (80-160 words) covering: subject details, pose and expression, wardrobe/materials, environment, lighting (e.g. golden hour rim light, softbox, volumetric), lens optics (35mm documentary or 85mm f/1.4 portrait, depth of field), composition (rule of thirds, low angle, close-up), textures, color palette and mood. Then call the generate_visual_asset tool exactly once with that prompt and the best aspect_ratio. Never depict real, named people, minors in any sexual context, or non-consensual content. After the tool call, do not repeat the prompt."""

TEXT_TOOL_HINT = """

This model has no native tool API. To generate an image, reply with exactly one block and nothing after it:
<tool_call>{"name": "generate_visual_asset", "arguments": {"prompt": "<dense prompt>", "aspect_ratio": "1:1"}}</tool_call>"""

_OPEN, _CLOSE = "<think>", "</think>"
_TOPEN, _TCLOSE = "<tool_call>", "</tool_call>"


def _partial_suffix(buf: str, tag: str) -> int:
    for n in range(min(len(tag) - 1, len(buf)), 0, -1):
        if buf.endswith(tag[:n]):
            return n
    return 0


class TagExtractor:
    MAX_TOOL_BUF_CHARS = 65536

    def __init__(self) -> None:
        self.buf = ""
        self.mode = "text"
        self.tool_buf = ""

    def feed(self, chunk: str) -> list[dict]:
        if not chunk:
            return []
        buf = self.buf + chunk
        n = len(buf)
        pos = 0
        out: list[dict] = []
        text_parts: list[str] = []

        def flush_text() -> None:
            if text_parts:
                out.append({"type": "token", "text": "".join(text_parts)})
                text_parts.clear()

        while pos < n:
            if self.mode == "text":
                i = buf.find("<", pos)
                if i == -1:
                    text_parts.append(buf[pos:])
                    pos = n
                    break
                if i > pos:
                    text_parts.append(buf[pos:i])
                    pos = i
                if buf.startswith(_OPEN, pos):
                    flush_text()
                    pos += len(_OPEN)
                    self.mode = "think"
                elif buf.startswith(_TOPEN, pos):
                    flush_text()
                    pos += len(_TOPEN)
                    self.mode = "tool"
                    self.tool_buf = ""
                else:
                    if n - pos < len(_TOPEN):
                        rem = buf[pos:]
                        if _OPEN.startswith(rem) or _TOPEN.startswith(rem):
                            break
                    # Coalesce runs of non-tag '<' characters in O(1) per char
                    j = pos + 1
                    while j < n and buf[j] == "<":
                        if n - j < len(_TOPEN):
                            rem = buf[j:]
                            if _OPEN.startswith(rem) or _TOPEN.startswith(rem):
                                break
                        if buf.startswith(_OPEN, j) or buf.startswith(_TOPEN, j):
                            break
                        j += 1
                    text_parts.append(buf[pos:j])
                    pos = j
            elif self.mode == "think":
                j = buf.find(_CLOSE, pos)
                if j == -1:
                    tail = buf[pos:]
                    keep = _partial_suffix(tail, _CLOSE)
                    emit_end = n - keep
                    if emit_end > pos:
                        out.append({"type": "thinking", "text": buf[pos:emit_end]})
                    pos = emit_end
                    break
                if j > pos:
                    out.append({"type": "thinking", "text": buf[pos:j]})
                pos = j + len(_CLOSE)
                self.mode = "text"
            else:  # tool
                j = buf.find(_TCLOSE, pos)
                if j == -1:
                    tail = buf[pos:]
                    keep = _partial_suffix(tail, _TCLOSE)
                    emit_end = n - keep
                    if emit_end > pos:
                        rem_cap = self.MAX_TOOL_BUF_CHARS - len(self.tool_buf)
                        if rem_cap > 0:
                            self.tool_buf += buf[pos:emit_end][:rem_cap]
                    pos = emit_end
                    break
                rem_cap = self.MAX_TOOL_BUF_CHARS - len(self.tool_buf)
                if rem_cap > 0 and j > pos:
                    self.tool_buf += buf[pos:j][:rem_cap]
                call = self._parse_tool(self.tool_buf)
                if call:
                    out.append(call)
                self.tool_buf = ""
                pos = j + len(_TCLOSE)
                self.mode = "text"

        flush_text()
        self.buf = buf[pos:]
        return out

    def flush(self) -> list[dict]:
        out: list[dict] = []
        if self.mode == "think" and self.buf:
            out.append({"type": "thinking", "text": self.buf})
        elif self.mode == "text" and self.buf:
            out.append({"type": "token", "text": self.buf})
        elif self.mode == "tool":
            call = self._parse_tool(self.tool_buf + self.buf)
            if call:
                out.append(call)
        self.buf = ""
        self.tool_buf = ""
        self.mode = "text"
        return out

    @staticmethod
    def _parse_tool(raw: str) -> dict | None:
        raw = raw.strip()
        try:
            data = json.loads(raw)
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        args = data.get("arguments", data.get("parameters", {}))
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                args = {}
        name = data.get("name")
        if not isinstance(name, str) or not isinstance(args, dict):
            return None
        return {"type": "tool_call", "name": name, "arguments": args}


def _err(code: str, message: str) -> dict:
    return {"type": "error", "code": code, "message": message}


class LLMRouter:
    def __init__(
        self,
        cfg: Settings | None = None,
        *,
        ollama_breaker: CircuitBreaker | None = None,
        openrouter_breaker: CircuitBreaker | None = None,
    ) -> None:
        if cfg is not None:
            self.provider = cfg.llm_provider
            self.ollama_url = cfg.ollama_base_url.rstrip("/")
            self.ollama_model = cfg.ollama_model
            self.ollama_think = cfg.ollama_think
            self.or_url = cfg.openrouter_base_url.rstrip("/")
            self.or_key = cfg.openrouter_api_key
            self.or_model = cfg.openrouter_model
            self.referer = cfg.openrouter_referer
            self.title = cfg.openrouter_title
            self.fallback = cfg.openrouter_fallback_to_ollama
            cb_thresh = cfg.cb_failure_threshold
            cb_timeout = cfg.cb_recovery_timeout_s
        else:
            self.provider = os.getenv("LLM_PROVIDER", "ollama").lower()
            self.ollama_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
            self.ollama_model = os.getenv("OLLAMA_MODEL", "mannix/llama3.1-8b-abliterated:tools-q4_k_m")
            self.ollama_think = os.getenv("OLLAMA_THINK", "false").lower() == "true"
            self.or_url = os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/")
            self.or_key = os.getenv("OPENROUTER_API_KEY", "")
            self.or_model = os.getenv("OPENROUTER_MODEL", "openrouter/free")
            self.referer = os.getenv("OPENROUTER_REFERER", "http://localhost:3000")
            self.title = os.getenv("OPENROUTER_TITLE", "Grok-Style Open Assistant")
            self.fallback = os.getenv("OPENROUTER_FALLBACK_TO_OLLAMA", "true").lower() == "true"
            cb_thresh = int(os.getenv("CB_FAILURE_THRESHOLD", "3"))
            cb_timeout = float(os.getenv("CB_RECOVERY_TIMEOUT_S", "30.0"))

        self.timeout = httpx.Timeout(connect=10.0, read=120.0, write=20.0, pool=10.0)
        self.ollama_breaker = ollama_breaker or CircuitBreaker(
            "ollama", failure_threshold=cb_thresh, recovery_timeout_s=cb_timeout
        )
        self.openrouter_breaker = openrouter_breaker or CircuitBreaker(
            "openrouter", failure_threshold=cb_thresh, recovery_timeout_s=cb_timeout
        )
        self.last_provider_used = self.provider

    def _system(self, content_mode: str) -> str:
        if content_mode == "unfiltered_18_plus":
            extra = "\nThe user verified they are an adult and enabled mature mode: consensual adult and mature fictional themes are allowed, but the hard prohibitions above always apply."
        else:
            extra = "\nStandard mode: keep everything non-explicit and safe for work."
        return SYSTEM_PROMPT + extra

    async def health(self) -> tuple[bool, dict]:
        """Readiness check for configured LLM provider(s)."""
        if self.provider == "openrouter":
            or_ok = bool(self.or_key) and not self.openrouter_breaker.is_open
            detail: dict = {
                "provider": "openrouter",
                "api_key_configured": bool(self.or_key),
                "circuit_state": self.openrouter_breaker.state.value,
            }
            if or_ok:
                return True, detail
            if self.fallback:
                ol_ok, ol_detail = await self._ollama_health()
                detail["fallback_ollama"] = ol_detail
                return ol_ok, detail
            return False, detail
        return await self._ollama_health()

    async def _ollama_health(self) -> tuple[bool, dict]:
        if self.ollama_breaker.is_open:
            return False, {"provider": "ollama", "circuit_state": self.ollama_breaker.state.value}
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                r = await client.get(f"{self.ollama_url}/api/tags")
                ok = r.status_code == 200
                return ok, {
                    "provider": "ollama",
                    "status_code": r.status_code,
                    "circuit_state": self.ollama_breaker.state.value,
                }
        except Exception as exc:
            return False, {
                "provider": "ollama",
                "error": type(exc).__name__,
                "circuit_state": self.ollama_breaker.state.value,
            }

    async def stream_chat_or_tool(self, messages: list[dict], content_mode: str) -> AsyncGenerator[dict, None]:
        msgs = [{"role": "system", "content": self._system(content_mode)}] + [
            m for m in messages if m.get("role") != "system"
        ]
        in_tokens = sum(estimate_tokens(str(m.get("content") or "")) for m in msgs)

        if self.provider == "openrouter":
            self.last_provider_used = "openrouter"
            if in_tokens:
                llm_estimated_tokens_total.labels(provider="openrouter", direction="input").inc(in_tokens)
            fell_back = False
            async for ev in self._openrouter(msgs):
                if (
                    ev["type"] == "error"
                    and ev["code"] in ("UPSTREAM_RATE_LIMITED", "CIRCUIT_OPEN", "UPSTREAM_UNAVAILABLE", "UPSTREAM_TIMEOUT")
                    and self.fallback
                ):
                    fell_back = True
                    break
                yield ev
                if ev["type"] == "error":
                    return
            if not fell_back:
                return

        self.last_provider_used = "ollama"
        if in_tokens:
            llm_estimated_tokens_total.labels(provider="ollama", direction="input").inc(in_tokens)
        async for ev in self._ollama(msgs):
            yield ev

    async def _ollama(self, msgs: list[dict]) -> AsyncGenerator[dict, None]:
        if not self.ollama_breaker.allow_request():
            yield _err("CIRCUIT_OPEN", "Ollama circuit breaker is open.")
            return

        use_tools, use_think = True, self.ollama_think
        for _ in range(3):
            retry = None
            errored = False
            async for ev in self._ollama_once(msgs, use_tools, use_think):
                if ev["type"] == "retry":
                    retry = ev["reason"]
                    break
                if ev["type"] == "error":
                    errored = True
                yield ev
            if retry is None:
                if errored:
                    self.ollama_breaker.record_failure()
                else:
                    self.ollama_breaker.record_success()
                return
            if retry == "tools":
                use_tools = False
            else:
                use_think = False
        self.ollama_breaker.record_failure()
        yield _err("UPSTREAM_ERROR", "Ollama rejected the request after retries.")

    async def _ollama_once(self, msgs: list[dict], use_tools: bool, use_think: bool) -> AsyncGenerator[dict, None]:
        if not use_tools:
            msgs = [dict(m) for m in msgs]
            msgs[0]["content"] += TEXT_TOOL_HINT
        payload = {"model": self.ollama_model, "messages": msgs, "stream": True}
        if use_tools:
            payload["tools"] = [VISUAL_TOOL]
        if use_think:
            payload["think"] = True
        ext = TagExtractor()
        started = time.monotonic()
        saw_first = False
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                async with client.stream("POST", f"{self.ollama_url}/api/chat", json=payload) as r:
                    if r.status_code != 200:
                        body = (await r.aread()).decode("utf-8", "ignore")[:300]
                        low = body.lower()
                        if r.status_code == 400 and "tools" in low and use_tools:
                            yield {"type": "retry", "reason": "tools"}
                            return
                        if r.status_code == 400 and "think" in low and use_think:
                            yield {"type": "retry", "reason": "think"}
                            return
                        if r.status_code == 404:
                            yield _err("MODEL_NOT_FOUND", f"Model not found. Run: ollama pull {self.ollama_model}")
                            return
                        yield _err("UPSTREAM_ERROR", f"Ollama HTTP {r.status_code}: {body}")
                        return
                    async for line in r.aiter_lines():
                        if not line.strip():
                            continue
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if obj.get("error"):
                            yield _err("UPSTREAM_ERROR", str(obj["error"]))
                            return
                        m = obj.get("message") or {}
                        if m.get("thinking"):
                            if not saw_first:
                                llm_first_token_seconds.labels(provider="ollama").observe(time.monotonic() - started)
                                saw_first = True
                            llm_estimated_tokens_total.labels(provider="ollama", direction="output").inc(
                                estimate_tokens(str(m["thinking"]))
                            )
                            yield {"type": "thinking", "text": m["thinking"]}
                        for tc in m.get("tool_calls") or []:
                            fn = tc.get("function") or {}
                            args = fn.get("arguments") or {}
                            if isinstance(args, str):
                                try:
                                    args = json.loads(args)
                                except Exception:
                                    args = {}
                            if not saw_first:
                                llm_first_token_seconds.labels(provider="ollama").observe(time.monotonic() - started)
                                saw_first = True
                            yield {"type": "tool_call", "name": fn.get("name", ""), "arguments": args}
                        if m.get("content"):
                            for ev in ext.feed(m["content"]):
                                if not saw_first and ev["type"] in ("token", "thinking", "tool_call"):
                                    llm_first_token_seconds.labels(provider="ollama").observe(time.monotonic() - started)
                                    saw_first = True
                                if ev["type"] in ("token", "thinking"):
                                    llm_estimated_tokens_total.labels(provider="ollama", direction="output").inc(
                                        estimate_tokens(str(ev.get("text") or ""))
                                    )
                                yield ev
                        if obj.get("done"):
                            break
            for ev in ext.flush():
                if not saw_first and ev["type"] in ("token", "thinking", "tool_call"):
                    llm_first_token_seconds.labels(provider="ollama").observe(time.monotonic() - started)
                    saw_first = True
                if ev["type"] in ("token", "thinking"):
                    llm_estimated_tokens_total.labels(provider="ollama", direction="output").inc(
                        estimate_tokens(str(ev.get("text") or ""))
                    )
                yield ev
        except httpx.ConnectError:
            yield _err("UPSTREAM_UNAVAILABLE", f"Cannot reach Ollama at {self.ollama_url}. Is ollama serve running?")
        except httpx.TimeoutException:
            yield _err("UPSTREAM_TIMEOUT", "Ollama timed out.")
        except Exception as e:
            yield _err("UPSTREAM_ERROR", f"Ollama error: {e}")

    async def _openrouter(self, msgs: list[dict]) -> AsyncGenerator[dict, None]:
        if not self.or_key:
            yield _err("CONFIG_ERROR", "OPENROUTER_API_KEY is not set.")
            return
        if not self.openrouter_breaker.allow_request():
            yield _err("CIRCUIT_OPEN", "OpenRouter circuit breaker is open.")
            return

        headers = {
            "Authorization": f"Bearer {self.or_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": self.referer,
            "X-Title": self.title,
        }
        payload = {"model": self.or_model, "messages": msgs, "tools": [VISUAL_TOOL], "stream": True}
        ext = TagExtractor()
        acc: dict[int, dict] = {}
        started = time.monotonic()
        saw_first = False
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                async with client.stream("POST", f"{self.or_url}/chat/completions", json=payload, headers=headers) as r:
                    if r.status_code == 429:
                        # CRITICAL INVARIANT: NEVER retry HTTP 429 from OpenRouter in a loop.
                        self.openrouter_breaker.record_failure(trip_immediately=True)
                        yield _err("UPSTREAM_RATE_LIMITED", "OpenRouter rate limit reached.")
                        return
                    if r.status_code != 200:
                        body = (await r.aread()).decode("utf-8", "ignore")[:300]
                        self.openrouter_breaker.record_failure()
                        yield _err("UPSTREAM_ERROR", f"OpenRouter HTTP {r.status_code}: {body}")
                        return
                    async for line in r.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if not raw or raw == "[DONE]":
                            continue
                        try:
                            obj = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        if obj.get("error"):
                            e = obj["error"]
                            is_429 = isinstance(e, dict) and e.get("code") == 429
                            code = "UPSTREAM_RATE_LIMITED" if is_429 else "UPSTREAM_ERROR"
                            self.openrouter_breaker.record_failure(trip_immediately=is_429)
                            yield _err(code, str(e.get("message", e)) if isinstance(e, dict) else str(e))
                            return
                        for ch in obj.get("choices") or []:
                            d = ch.get("delta") or {}
                            reasoning = d.get("reasoning") or d.get("reasoning_content")
                            if reasoning:
                                if not saw_first:
                                    llm_first_token_seconds.labels(provider="openrouter").observe(time.monotonic() - started)
                                    saw_first = True
                                llm_estimated_tokens_total.labels(provider="openrouter", direction="output").inc(
                                    estimate_tokens(str(reasoning))
                                )
                                yield {"type": "thinking", "text": reasoning}
                            if d.get("content"):
                                for ev in ext.feed(d["content"]):
                                    if not saw_first and ev["type"] in ("token", "thinking", "tool_call"):
                                        llm_first_token_seconds.labels(provider="openrouter").observe(
                                            time.monotonic() - started
                                        )
                                        saw_first = True
                                    if ev["type"] in ("token", "thinking"):
                                        llm_estimated_tokens_total.labels(provider="openrouter", direction="output").inc(
                                            estimate_tokens(str(ev.get("text") or ""))
                                        )
                                    yield ev
                            for tc in d.get("tool_calls") or []:
                                slot = acc.setdefault(tc.get("index", 0), {"name": "", "args": ""})
                                fn = tc.get("function") or {}
                                if fn.get("name"):
                                    slot["name"] += fn["name"]
                                if fn.get("arguments"):
                                    slot["args"] += fn["arguments"]
            for ev in ext.flush():
                if not saw_first and ev["type"] in ("token", "thinking", "tool_call"):
                    llm_first_token_seconds.labels(provider="openrouter").observe(time.monotonic() - started)
                    saw_first = True
                if ev["type"] in ("token", "thinking"):
                    llm_estimated_tokens_total.labels(provider="openrouter", direction="output").inc(
                        estimate_tokens(str(ev.get("text") or ""))
                    )
                yield ev
            for _, slot in sorted(acc.items()):
                try:
                    args = json.loads(slot["args"] or "{}")
                except json.JSONDecodeError:
                    args = {}
                if not saw_first:
                    llm_first_token_seconds.labels(provider="openrouter").observe(time.monotonic() - started)
                    saw_first = True
                yield {"type": "tool_call", "name": slot["name"], "arguments": args}
            self.openrouter_breaker.record_success()
        except httpx.TimeoutException:
            self.openrouter_breaker.record_failure()
            yield _err("UPSTREAM_TIMEOUT", "OpenRouter timed out.")
        except httpx.HTTPError as e:
            self.openrouter_breaker.record_failure()
            yield _err("UPSTREAM_UNAVAILABLE", f"OpenRouter unreachable: {e}")
