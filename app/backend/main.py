import json
import os
import random
from contextlib import asynccontextmanager
from typing import Literal

from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from backend.providers.comfy_client import ComfyClient, ComfyExecutionError
from backend.providers.llm_router import LLMRouter
from backend.security.safety_guard import SafetyGuard
from backend.security.trial_manager import TrialExhausted, TrialManager

origins = [o.strip() for o in os.getenv("FRONTEND_ORIGINS", "http://localhost:3000").split(",") if o.strip() and o.strip() != "*"] or ["http://localhost:3000"]

guard = SafetyGuard()
trial = TrialManager()
router = LLMRouter()
comfy = ComfyClient()


@asynccontextmanager
async def lifespan(app: FastAPI):
    print(f"[boot] provider={router.provider} origins={origins} comfy={comfy.http_url}")
    yield


app = FastAPI(title="Grok-Style Open Assistant", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-Device-FP"],
)


class Msg(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=8000)


class ChatRequest(BaseModel):
    messages: list[Msg] = Field(min_length=1, max_length=40)
    content_mode: Literal["standard", "unfiltered_18_plus"] = "standard"
    aspect_ratio: Literal["1:1", "16:9", "9:16", "4:5"] = "1:1"
    seed: int | None = Field(default=None, ge=0, lt=2**64)


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def exhausted(e: TrialExhausted) -> JSONResponse:
    return JSONResponse({"error": "TRIAL_EXHAUSTED", "reset_in_seconds": e.reset_in_seconds, "kind": e.cost_type}, status_code=429)


def copy_cookies(src: Response, dst: Response) -> None:
    for k, v in src.raw_headers:
        if k.lower() == b"set-cookie":
            dst.raw_headers.append((k, v))


@app.get("/api/health")
async def health():
    return {"ok": True, "provider": router.provider}


@app.get("/api/trial")
async def trial_status(request: Request):
    tmp = Response()
    st = await trial.peek(request, tmp)
    res = JSONResponse(st.to_dict())
    copy_cookies(tmp, res)
    return res


@app.post("/api/chat")
async def chat(body: ChatRequest, request: Request):
    tmp = Response()
    mode = body.content_mode
    last_user = next((m.content for m in reversed(body.messages) if m.role == "user"), "")
    ok, reason = guard.validate(last_user, mode)
    try:
        status = await trial.verify_and_consume(request, tmp, "chat")
    except TrialExhausted as e:
        res = exhausted(e)
        copy_cookies(tmp, res)
        return res

    async def gen():
        yield sse("session", {"trial": status.to_dict(), "provider": router.provider})
        if not ok:
            yield sse("error", {"code": "SAFETY_BLOCKED", "message": reason})
            yield sse("done", {})
            return
        history = [m.model_dump() for m in body.messages]
        tool_call = None
        try:
            async for ev in router.stream_chat_or_tool(history, mode):
                if await request.is_disconnected():
                    return
                t = ev["type"]
                if t in ("thinking", "token"):
                    yield sse(t, {"text": ev["text"]})
                elif t == "tool_call":
                    if ev["name"] == "generate_visual_asset" and tool_call is None:
                        tool_call = ev["arguments"]
                elif t == "error":
                    yield sse("error", {"code": ev["code"], "message": ev["message"]})
                    yield sse("done", {})
                    return

            if tool_call is not None:
                prompt = str(tool_call.get("prompt") or last_user).strip()[:2000]
                ar = tool_call.get("aspect_ratio")
                ar = ar if ar in ("1:1", "16:9", "9:16", "4:5") else body.aspect_ratio
                seed = body.seed if body.seed is not None else tool_call.get("seed")
                seed = seed if isinstance(seed, int) and 0 <= seed < 2**64 else random.getrandbits(64)
                ok2, reason2 = guard.validate(prompt, mode)
                if not ok2:
                    yield sse("error", {"code": "SAFETY_BLOCKED", "message": reason2})
                    yield sse("done", {})
                    return
                try:
                    st2 = await trial.verify_and_consume(request, tmp, "image")
                except TrialExhausted as e:
                    yield sse("error", {"code": "TRIAL_EXHAUSTED", "message": "Free image credits used up.", "reset_in_seconds": e.reset_in_seconds})
                    yield sse("done", {})
                    return
                yield sse("tool_start", {"name": "generate_visual_asset", "prompt": prompt, "aspect_ratio": ar, "seed": seed})
                import asyncio
                q: asyncio.Queue = asyncio.Queue()

                async def cb(v: int, m: int) -> None:
                    await q.put(("progress", {"value": v, "max": m}))

                async def run() -> None:
                    try:
                        url, s, w, h = await comfy.generate_image(prompt, ar, seed, cb)
                        await q.put(("image_complete", {"image": url, "seed": s, "width": w, "height": h, "prompt": prompt, "aspect_ratio": ar, "trial": st2.to_dict()}))
                    except ComfyExecutionError as e:
                        await q.put(("error", {"code": "IMAGE_FAILED", "message": str(e)}))
                    except Exception as e:
                        await q.put(("error", {"code": "IMAGE_FAILED", "message": f"Unexpected image error: {e}"}))
                    await q.put(None)

                task = asyncio.create_task(run())
                try:
                    while True:
                        item = await q.get()
                        if item is None:
                            break
                        yield sse(item[0], item[1])
                finally:
                    task.cancel()
        except Exception as e:
            yield sse("error", {"code": "INTERNAL_ERROR", "message": str(e)})
        yield sse("done", {})

    res = StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"})
    copy_cookies(tmp, res)
    return res
