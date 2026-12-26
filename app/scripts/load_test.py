#!/usr/bin/env python3
"""
Phase I async load, burst, and concurrency-race harness.

Runs against the FastAPI ASGI app in-process via httpx.AsyncClient + ASGITransport
with deterministic mocked LLM and ComfyUI providers so latency, queue saturation,
rate limiting, error-leak absence, and exact-credit race behavior can be measured
reproducibly without external GPU/LLM dependencies.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import struct
import sys
import time
import zlib
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

# Ensure app/ is importable whether run from repo root or app/
APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

# Configure deterministic local test environment before importing backend.main
os.environ.setdefault("ENV", "development")
os.environ.setdefault("TRIAL_SECRET", "load-test-secret-key-at-least-32-bytes-long")
os.environ.setdefault("TRUST_PROXY", "true")
os.environ.setdefault("TRUSTED_PROXY_CIDRS", "127.0.0.0/8,::1/128")
os.environ.setdefault("TRUST_CF_CONNECTING_IP", "false")
os.environ.setdefault("SUBNET_TRIAL_RPM", "120")
os.environ.setdefault("SUBNET_CHAT_RPM", "15")
os.environ.setdefault("MAX_CONCURRENT_IMAGES", "2")
os.environ.setdefault("MAX_IMAGE_QUEUE_SIZE", "2")
os.environ.setdefault("TRIAL_CHAT_LIMIT", "5")
os.environ.setdefault("TRIAL_IMAGE_LIMIT", "3")
os.environ.setdefault("GLOBAL_IMAGE_BUDGET_PER_DAY", "500")
os.environ.setdefault("IMAGE_DELIVERY", "url")
os.environ.setdefault("LOG_LEVEL", "ERROR")

import httpx  # noqa: E402

import backend.main as main_mod  # noqa: E402
from backend.limits import ImageJobQueue  # noqa: E402
from backend.security.trial_manager import TrialManager  # noqa: E402

LEAK_PATTERNS = re.compile(
    r'(Traceback \(most recent call last\)|File "/|127\.0\.0\.1:\d+|'
    r'localhost:\d+|httpx\.|RuntimeError|ValueError|KeyError|load-test-secret)',
    re.IGNORECASE,
)


def _make_valid_png(width: int = 1024, height: int = 1024) -> bytes:
    """Build a minimal valid 1024x1024 RGB PNG that passes IHDR + CRC validation."""
    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = (b"\x00" + b"\x00" * (width * 3)) * height
    idat = zlib.compress(raw, level=1)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


VALID_PNG = _make_valid_png(1024, 1024)


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return round(ordered[int(k)], 2)
    return round(ordered[f] + (ordered[c] - ordered[f]) * (k - f), 2)


def parse_sse_events(body: str) -> list[tuple[str, Any]]:
    events: list[tuple[str, Any]] = []
    event_name = "message"
    data_lines: list[str] = []
    for raw_line in body.splitlines():
        line = raw_line.rstrip("\r")
        if line == "":
            if data_lines:
                payload = "\n".join(data_lines)
                try:
                    parsed = json.loads(payload)
                except json.JSONDecodeError:
                    parsed = payload
                events.append((event_name, parsed))
            event_name = "message"
            data_lines = []
        elif line.startswith(":"):
            continue
        elif line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    return events


def check_leaks(text: str) -> list[str]:
    return [m.group(0) for m in LEAK_PATTERNS.finditer(text or "")]


async def _fake_stream_chat_or_tool(messages, content_mode="standard"):
    last_user = ""
    for msg in reversed(messages):
        if msg.get("role") == "user":
            last_user = str(msg.get("content", ""))
            break
    if "DRAW_IMAGE" in last_user:
        yield {
            "type": "tool_call",
            "name": "generate_visual_asset",
            "arguments": {
                "prompt": "A serene mountain lake at sunrise",
                "aspect_ratio": "1:1",
            },
        }
    else:
        await asyncio.sleep(0.005)
        yield {"type": "token", "text": "Hello! Here is a quick, safe response."}


async def _fake_generate_image_bytes(
    prompt: str,
    aspect_ratio: str = "1:1",
    seed: int = 42,
    on_progress=None,
    job_state=None,
):
    if job_state is not None:
        job_state.prompt_id = "load-test-prompt-id"
        job_state.executing = True
    if on_progress is not None:
        res = on_progress(2, 4)
        if asyncio.iscoroutine(res):
            await res
    await asyncio.sleep(0.12)
    return VALID_PNG, seed, 1024, 1024


async def run_load_test() -> dict[str, Any]:
    main_mod.router.stream_chat_or_tool = _fake_stream_chat_or_tool
    main_mod.comfy.generate_image_bytes = _fake_generate_image_bytes
    main_mod.image_queue = ImageJobQueue(max_concurrent=2, max_queue_size=2)
    main_mod.trial = TrialManager(main_mod.settings)

    transport = httpx.ASGITransport(app=main_mod.app, client=("127.0.0.1", 50000))
    leaks_found: list[str] = []

    # 1. Concurrent /api/trial across 20 distinct IPs (40 requests, isolated clients)
    trial_latencies: list[float] = []
    trial_statuses: Counter[int] = Counter()

    async def _hit_trial(idx: int) -> None:
        ip = f"198.51.100.{(idx % 20) + 1}"
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            t0 = time.perf_counter()
            r = await c.get(
                "/api/trial",
                headers={
                    "X-Forwarded-For": ip,
                    "X-Device-FP": f"fp-trial-{idx}",
                },
            )
            trial_latencies.append((time.perf_counter() - t0) * 1000.0)
            trial_statuses[r.status_code] += 1
            leaks_found.extend(check_leaks(r.text))

    await asyncio.gather(*(_hit_trial(i) for i in range(40)))

    # 2. Concurrent /api/chat SSE + image burst triggering QUEUE_FULL
    burst_latencies: list[float] = []
    burst_statuses: Counter[int] = Counter()
    burst_sse_errors: Counter[str] = Counter()
    burst_images_completed = 0

    async def _hit_image_burst(idx: int) -> None:
        nonlocal burst_images_completed
        ip = f"10.{(idx // 250) + 1}.{idx % 250}.10"
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            t0 = time.perf_counter()
            r = await c.post(
                "/api/chat",
                json={"messages": [{"role": "user", "content": f"DRAW_IMAGE #{idx}"}]},
                headers={
                    "X-Forwarded-For": ip,
                    "X-Device-FP": f"fp-burst-{idx}",
                    "Origin": "http://localhost:3000",
                },
            )
            burst_latencies.append((time.perf_counter() - t0) * 1000.0)
            burst_statuses[r.status_code] += 1
            leaks_found.extend(check_leaks(r.text))
            for ev, payload in parse_sse_events(r.text):
                if ev == "image_complete":
                    burst_images_completed += 1
                elif ev == "error" and isinstance(payload, dict):
                    burst_sse_errors[str(payload.get("code", "UNKNOWN"))] += 1

    await asyncio.gather(*(_hit_image_burst(i) for i in range(12)))

    # 3. Per-subnet rate-limit burst on /api/chat (SUBNET_CHAT_RPM=15, send 25 from same /24)
    rl_statuses: Counter[int] = Counter()
    rl_latencies: list[float] = []

    async def _hit_subnet_rl(idx: int) -> None:
        ip = f"203.0.113.{(idx % 10) + 1}"
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            t0 = time.perf_counter()
            r = await c.post(
                "/api/chat",
                json={"messages": [{"role": "user", "content": f"Quick hello {idx}"}]},
                headers={
                    "X-Forwarded-For": ip,
                    "X-Device-FP": f"fp-rl-{idx}",
                    "Origin": "http://localhost:3000",
                },
            )
            rl_latencies.append((time.perf_counter() - t0) * 1000.0)
            rl_statuses[r.status_code] += 1
            leaks_found.extend(check_leaks(r.text))

    await asyncio.gather(*(_hit_subnet_rl(i) for i in range(25)))

    # 4. Concurrency race test on a single identity's last credits (TRIAL_CHAT_LIMIT=5)
    race_ip = "192.0.2.77"
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        init_resp = await c.get(
            "/api/trial",
            headers={"X-Forwarded-For": race_ip, "X-Device-FP": "fp-race-user"},
        )
        assert init_resp.status_code == 200, f"init /api/trial failed: {init_resp.status_code}"
        tid_cookie = init_resp.cookies.get("grok_trial_sig")
        assert tid_cookie, "expected grok_trial_sig cookie from /api/trial"

    race_settings = replace(main_mod.settings, subnet_chat_rpm=1000)
    main_mod.trial = TrialManager(race_settings)

    race_granted = 0
    race_exhausted = 0
    race_statuses: Counter[int] = Counter()
    race_event_names: Counter[str] = Counter()
    race_latencies: list[float] = []

    async def _hit_race(idx: int) -> None:
        nonlocal race_granted, race_exhausted
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            t0 = time.perf_counter()
            r = await c.post(
                "/api/chat",
                json={"messages": [{"role": "user", "content": f"Race turn {idx}"}]},
                headers={
                    "X-Forwarded-For": race_ip,
                    "X-Device-FP": "fp-race-user",
                    "Origin": "http://localhost:3000",
                    "Cookie": f"grok_trial_sig={tid_cookie}",
                },
            )
            race_latencies.append((time.perf_counter() - t0) * 1000.0)
            leaks_found.extend(check_leaks(r.text))
            race_statuses[r.status_code] += 1
            events = parse_sse_events(r.text)
            for ev, _ in events:
                race_event_names[ev] += 1
            if any(ev == "token" for ev, _ in events):
                race_granted += 1
            elif r.status_code in (402, 429) or any(
                ev == "trial_exhausted"
                or (ev == "error" and isinstance(p, dict) and p.get("code") == "TRIAL_EXHAUSTED")
                for ev, p in events
            ):
                race_exhausted += 1

    await asyncio.gather(*(_hit_race(i) for i in range(20)))

    summary = {
        "trial_concurrent_40": {
            "statuses": dict(trial_statuses),
            "p50_ms": percentile(trial_latencies, 50),
            "p95_ms": percentile(trial_latencies, 95),
            "p99_ms": percentile(trial_latencies, 99),
        },
        "image_burst_12": {
            "statuses": dict(burst_statuses),
            "images_completed": burst_images_completed,
            "sse_errors": dict(burst_sse_errors),
            "p50_ms": percentile(burst_latencies, 50),
            "p95_ms": percentile(burst_latencies, 95),
            "p99_ms": percentile(burst_latencies, 99),
        },
        "subnet_rate_limit_25": {
            "statuses": dict(rl_statuses),
            "p50_ms": percentile(rl_latencies, 50),
            "p95_ms": percentile(rl_latencies, 95),
            "p99_ms": percentile(rl_latencies, 99),
        },
        "credit_race_20_for_5": {
            "allowed_credits": main_mod.trial.chat_limit,
            "granted": race_granted,
            "exhausted": race_exhausted,
            "statuses": dict(race_statuses),
            "exact_match": race_granted == main_mod.trial.chat_limit
            and race_exhausted == 20 - main_mod.trial.chat_limit,
            "p50_ms": percentile(race_latencies, 50),
            "p95_ms": percentile(race_latencies, 95),
            "p99_ms": percentile(race_latencies, 99),
        },
        "internal_leaks_detected": len(leaks_found),
    }

    assert trial_statuses[200] == 40, f"expected 40x 200 on /api/trial, got {trial_statuses}"
    assert burst_images_completed >= 2, f"expected >=2 images completed, got {burst_images_completed}"
    assert burst_sse_errors.get("QUEUE_FULL", 0) >= 1, f"expected QUEUE_FULL under burst, got {burst_sse_errors}"
    assert rl_statuses.get(429, 0) >= 1, f"expected 429 rate-limit under subnet burst, got {rl_statuses}"
    assert summary["credit_race_20_for_5"]["exact_match"], f"credit race mismatch: {summary['credit_race_20_for_5']}"
    assert len(leaks_found) == 0, f"internal leaks found: {leaks_found[:5]}"

    return summary


if __name__ == "__main__":
    result = asyncio.run(run_load_test())
    print(json.dumps(result, indent=2))
