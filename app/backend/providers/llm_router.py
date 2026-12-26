import json
import os
from typing import AsyncGenerator

import httpx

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
                            rem_j = buf[j:]
                            if _OPEN.startswith(rem_j) or _TOPEN.startswith(rem_j):
                                break
                        elif buf.startswith(_OPEN, j) or buf.startswith(_TOPEN, j):
                            break
                        j += 1
                    text_parts.append(buf[pos:j])
                    pos = j
            elif self.mode == "think":
                i = buf.find(_CLOSE, pos)
                if i != -1:
                    if i > pos:
                        out.append({"type": "thinking", "text": buf[pos:i]})
                    pos = i + len(_CLOSE)
                    self.mode = "text"
                else:
                    tail = buf[pos:]
                    keep = _partial_suffix(tail, _CLOSE)
                    emit = tail[: len(tail) - keep]
                    if emit:
                        out.append({"type": "thinking", "text": emit})
                    pos = n - keep
                    break
            else:
                i = buf.find(_TCLOSE, pos)
                if i != -1:
                    if len(self.tool_buf) < self.MAX_TOOL_BUF_CHARS:
                        self.tool_buf += buf[pos:i][: self.MAX_TOOL_BUF_CHARS - len(self.tool_buf)]
                    pos = i + len(_TCLOSE)
                    self.mode = "text"
                    call = self._parse_tool(self.tool_buf)
                    self.tool_buf = ""
                    if call:
                        out.append(call)
                else:
                    tail = buf[pos:]
                    keep = _partial_suffix(tail, _TCLOSE)
                    emit = tail[: len(tail) - keep]
                    if emit and len(self.tool_buf) < self.MAX_TOOL_BUF_CHARS:
                        self.tool_buf += emit[: self.MAX_TOOL_BUF_CHARS - len(self.tool_buf)]
                    pos = n - keep
                    break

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
    def __init__(self) -> None:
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
        self.timeout = httpx.Timeout(connect=10.0, read=120.0, write=20.0, pool=10.0)

    def _system(self, content_mode: str) -> str:
        extra = ""
        if content_mode == "unfiltered_18_plus":
            extra = "\nThe user verified they are an adult and enabled mature mode: consensual adult and mature fictional themes are allowed, but the hard prohibitions above always apply."
        else:
            extra = "\nStandard mode: keep everything non-explicit and safe for work."
        return SYSTEM_PROMPT + extra

    async def stream_chat_or_tool(self, messages: list[dict], content_mode: str) -> AsyncGenerator[dict, None]:
        msgs = [{"role": "system", "content": self._system(content_mode)}] + [m for m in messages if m.get("role") != "system"]
        if self.provider == "openrouter":
            fell_back = False
            async for ev in self._openrouter(msgs):
                if ev["type"] == "error" and ev["code"] == "UPSTREAM_RATE_LIMITED" and self.fallback:
                    fell_back = True
                    break
                yield ev
                if ev["type"] == "error":
                    return
            if not fell_back:
                return
        async for ev in self._ollama(msgs):
            yield ev

    async def _ollama(self, msgs: list[dict]) -> AsyncGenerator[dict, None]:
        use_tools, use_think = True, self.ollama_think
        for _ in range(3):
            retry = None
            async for ev in self._ollama_once(msgs, use_tools, use_think):
                if ev["type"] == "retry":
                    retry = ev["reason"]
                    break
                yield ev
            if retry is None:
                return
            if retry == "tools":
                use_tools = False
            else:
                use_think = False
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
                            yield {"type": "thinking", "text": m["thinking"]}
                        for tc in m.get("tool_calls") or []:
                            fn = tc.get("function") or {}
                            args = fn.get("arguments") or {}
                            if isinstance(args, str):
                                try:
                                    args = json.loads(args)
                                except Exception:
                                    args = {}
                            yield {"type": "tool_call", "name": fn.get("name", ""), "arguments": args}
                        if m.get("content"):
                            for ev in ext.feed(m["content"]):
                                yield ev
                        if obj.get("done"):
                            break
            for ev in ext.flush():
                yield ev
        except httpx.ConnectError:
            yield _err("UPSTREAM_UNAVAILABLE", f"Cannot reach Ollama at {self.ollama_url}. Is `ollama serve` running?")
        except httpx.TimeoutException:
            yield _err("UPSTREAM_TIMEOUT", "Ollama timed out.")
        except Exception as e:
            yield _err("UPSTREAM_ERROR", f"Ollama error: {e}")

    async def _openrouter(self, msgs: list[dict]) -> AsyncGenerator[dict, None]:
        if not self.or_key:
            yield _err("CONFIG_ERROR", "OPENROUTER_API_KEY is not set.")
            return
        headers = {"Authorization": f"Bearer {self.or_key}", "Content-Type": "application/json", "HTTP-Referer": self.referer, "X-Title": self.title}
        payload = {"model": self.or_model, "messages": msgs, "tools": [VISUAL_TOOL], "stream": True}
        ext = TagExtractor()
        acc: dict[int, dict] = {}
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                async with client.stream("POST", f"{self.or_url}/chat/completions", json=payload, headers=headers) as r:
                    if r.status_code == 429:
                        yield _err("UPSTREAM_RATE_LIMITED", "OpenRouter free tier rate limit reached (20 RPM / 50 RPD).")
                        return
                    if r.status_code != 200:
                        body = (await r.aread()).decode("utf-8", "ignore")[:300]
                        yield _err("UPSTREAM_ERROR", f"OpenRouter HTTP {r.status_code}: {body}")
                        return
                    async for line in r.aiter_lines():
                        line = line.strip()
                        if not line or line.startswith(":") or not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            obj = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        if obj.get("error"):
                            e = obj["error"]
                            code = "UPSTREAM_RATE_LIMITED" if (isinstance(e, dict) and e.get("code") == 429) else "UPSTREAM_ERROR"
                            yield _err(code, str(e.get("message", e)) if isinstance(e, dict) else str(e))
                            return
                        for ch in obj.get("choices") or []:
                            d = ch.get("delta") or {}
                            reasoning = d.get("reasoning") or d.get("reasoning_content")
                            if reasoning:
                                yield {"type": "thinking", "text": reasoning}
                            if d.get("content"):
                                for ev in ext.feed(d["content"]):
                                    yield ev
                            for tc in d.get("tool_calls") or []:
                                slot = acc.setdefault(tc.get("index", 0), {"name": "", "args": ""})
                                fn = tc.get("function") or {}
                                if fn.get("name"):
                                    slot["name"] += fn["name"]
                                if fn.get("arguments"):
                                    slot["args"] += fn["arguments"]
            for ev in ext.flush():
                yield ev
            for _, slot in sorted(acc.items()):
                try:
                    args = json.loads(slot["args"] or "{}")
                except json.JSONDecodeError:
                    args = {}
                yield {"type": "tool_call", "name": slot["name"], "arguments": args}
        except httpx.TimeoutException:
            yield _err("UPSTREAM_TIMEOUT", "OpenRouter timed out.")
        except httpx.HTTPError as e:
            yield _err("UPSTREAM_UNAVAILABLE", f"OpenRouter unreachable: {e}")
