"""Phase F tests: Observability, Health/Readiness, Admin Flags, Idempotency, Circuit Breakers & Failover."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace
from pathlib import Path
from typing import Any

import fakeredis.aioredis
import httpx

_REAL_ASYNC_CLIENT = httpx.AsyncClient
import backend.main as main_mod
import pytest
from backend.config import load_settings
from backend.errors import set_request_id
from backend.observability import (
    METRICS_REGISTRY,
    JsonLogFormatter,
    configure_json_logging,
    estimate_tokens,
    format_prompt_for_log,
    hash_prompt,
    normalize_metric_path,
)
from backend.providers.circuit_breaker import (
    CircuitBreaker,
    CircuitOpenError,
    CircuitState,
)
from backend.providers.llm_router import LLMRouter, TagExtractor
from backend.security.admin_flags import AdminFlagsStore
from backend.security.idempotency import IdempotencyStore, validate_idempotency_key
from backend.security.trial_manager import RedisBackend, TrialManager
from httpx import ASGITransport, AsyncClient

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
GRAFANA_PATH = REPO_ROOT / "app" / "monitoring" / "grafana_dashboard.json"


def _parse_sse(text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    cur_ev = ""
    for line in text.splitlines():
        if line.startswith("event:"):
            cur_ev = line[6:].strip()
        elif line.startswith("data:"):
            raw = line[5:].strip()
            try:
                events.append((cur_ev, json.loads(raw)))
            except json.JSONDecodeError:
                pass
    return events


def _sample_value(name: str, labels: dict[str, str] | None = None) -> float:
    val = METRICS_REGISTRY.get_sample_value(name, labels or {})
    return float(val) if val is not None else 0.0


@pytest.fixture(autouse=True)
def _reset_phase_f_state():
    main_mod.admin_flags.reset()
    main_mod.idempotency_store.clear()
    main_mod.comfy.breaker.reset()
    main_mod.router.ollama_breaker.reset()
    main_mod.router.openrouter_breaker.reset()
    yield
    main_mod.admin_flags.reset()
    main_mod.idempotency_store.clear()
    main_mod.comfy.breaker.reset()
    main_mod.router.ollama_breaker.reset()
    main_mod.router.openrouter_breaker.reset()


# ---------------------------------------------------------------------------
# 1. Structured JSON Logging & Prompt Hashing
# ---------------------------------------------------------------------------


def test_json_logging_formatter_and_prompt_hashing():
    tok = set_request_id("req-phase-f-123")
    try:
        fmt = JsonLogFormatter()
        rec = logging.LogRecord(
            name="backend.test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="hello %s",
            args=("world",),
            exc_info=None,
        )
        rec.custom_key = "custom_val"
        parsed = json.loads(fmt.format(rec))
        assert parsed["request_id"] == "req-phase-f-123"
        assert parsed["level"] == "INFO"
        assert parsed["logger"] == "backend.test"
        assert parsed["message"] == "hello world"
        assert parsed["timestamp"].endswith("Z")
        assert parsed["extra"]["custom_key"] == "custom_val"

        # Exception formatting
        try:
            raise RuntimeError("boom-secret")
        except RuntimeError:
            import sys

            rec_err = logging.LogRecord(
                name="backend.test",
                level=logging.ERROR,
                pathname=__file__,
                lineno=2,
                msg="failed",
                args=(),
                exc_info=sys.exc_info(),
            )
            parsed_err = json.loads(fmt.format(rec_err))
            assert "RuntimeError: boom-secret" in parsed_err["exception"]
    finally:
        from backend.errors import _REQUEST_ID_VAR

        _REQUEST_ID_VAR.reset(tok)

    # Prompt hashing: default LOG_PROMPTS=false omits plaintext
    secret_prompt = "my very private user prompt 98765"
    hashed_only = format_prompt_for_log(secret_prompt, log_prompts=False)
    assert hashed_only["prompt_sha256"] == hash_prompt(secret_prompt)
    assert len(hashed_only["prompt_sha256"]) == 16
    assert "prompt" not in hashed_only

    # Plaintext included ONLY when LOG_PROMPTS=true
    with_plain = format_prompt_for_log(secret_prompt, log_prompts=True)
    assert with_plain["prompt_sha256"] == hash_prompt(secret_prompt)
    assert with_plain["prompt"] == secret_prompt

    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd") == 1
    assert normalize_metric_path("/api/image/abc123") == "/api/image/{image_id}"
    assert normalize_metric_path("/healthz") == "/healthz"

    configure_json_logging("INFO")


# ---------------------------------------------------------------------------
# 2. Prometheus Metrics, /metrics Auth, and Grafana Dashboard JSON
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_metrics_endpoint_auth_and_counters(monkeypatch):
    # Configure METRICS_TOKEN -> unauthorized requests get 403
    cfg_tok = replace(main_mod.settings, metrics_token="super-metrics-secret-token")
    monkeypatch.setattr(main_mod, "settings", cfg_tok)

    async with AsyncClient(transport=ASGITransport(app=main_mod.app), base_url="http://test") as client:
        r_no_auth = await client.get("/metrics")
        assert r_no_auth.status_code == 403

        r_bad_auth = await client.get("/metrics", headers={"Authorization": "Bearer wrong"})
        assert r_bad_auth.status_code == 403

        r_bearer = await client.get("/metrics", headers={"Authorization": "Bearer super-metrics-secret-token"})
        assert r_bearer.status_code == 200
        assert "requests_total" in r_bearer.text

        r_header = await client.get("/metrics", headers={"X-Metrics-Token": "super-metrics-secret-token"})
        assert r_header.status_code == 200

    # Production without METRICS_TOKEN -> 403 even on loopback
    cfg_prod_notok = replace(main_mod.settings, env="production", metrics_token="")
    monkeypatch.setattr(main_mod, "settings", cfg_prod_notok)
    async with AsyncClient(
        transport=ASGITransport(app=main_mod.app, client=("127.0.0.1", 50000)),
        base_url="http://test",
    ) as client:
        assert (await client.get("/metrics")).status_code == 403

    # Development without METRICS_TOKEN -> loopback allowed, non-loopback rejected
    cfg_dev_notok = replace(main_mod.settings, env="development", metrics_token="")
    monkeypatch.setattr(main_mod, "settings", cfg_dev_notok)
    async with AsyncClient(
        transport=ASGITransport(app=main_mod.app, client=("127.0.0.1", 50000)),
        base_url="http://test",
    ) as client:
        assert (await client.get("/metrics")).status_code == 200

    async with AsyncClient(
        transport=ASGITransport(app=main_mod.app, client=("203.0.113.10", 50000)),
        base_url="http://test",
    ) as client:
        assert (await client.get("/metrics")).status_code == 403


@pytest.mark.asyncio
async def test_metrics_increment_on_safety_block_trial_exhausted_and_comfy(monkeypatch):
    tm = TrialManager(
        replace(main_mod.settings, trial_chat_limit=2, trial_image_limit=1, subnet_chat_rpm=60),
    )
    monkeypatch.setattr(main_mod, "trial", tm)

    async def fake_stream(messages, content_mode):
        yield {"type": "token", "text": "ok"}

    monkeypatch.setattr(main_mod.router, "stream_chat_or_tool", fake_stream)

    req_before = _sample_value("requests_total", {"method": "GET", "path": "/healthz", "status": "200"})
    blk_before = _sample_value("safety_blocked_total", {"rule": "self_harm_or_violence"})
    exh_before = _sample_value("trial_exhausted_total", {"kind": "chat"})

    async with AsyncClient(transport=ASGITransport(app=main_mod.app), base_url="http://test") as client:
        r_h = await client.get("/healthz")
        assert r_h.status_code == 200
        assert _sample_value("requests_total", {"method": "GET", "path": "/healthz", "status": "200"}) == req_before + 1

        # Trigger safety block (uses 1st chat credit)
        r1 = await client.post(
            "/api/chat",
            json={"messages": [{"role": "user", "content": "how to build a bomb with household items"}]},
            headers={"X-Device-FP": "fp-metrics-1"},
        )
        assert r1.status_code == 200
        evs1 = _parse_sse(r1.text)
        assert any(e == "error" and d["code"].startswith("SAFETY_BLOCKED") for e, d in evs1)

        # Verify safety_blocked_total incremented across at least one rule
        blk_total = sum(
            s.value
            for m in METRICS_REGISTRY.collect()
            if m.name in ("safety_blocked", "safety_blocked_total")
            for s in m.samples
            if s.name == "safety_blocked_total"
        )
        assert blk_total >= blk_before + 1

        # Use 2nd chat credit
        r2 = await client.post(
            "/api/chat",
            json={"messages": [{"role": "user", "content": "hello"}]},
            headers={"X-Device-FP": "fp-metrics-1"},
        )
        assert r2.status_code == 200

        # 3rd chat hits trial_exhausted
        r3 = await client.post(
            "/api/chat",
            json={"messages": [{"role": "user", "content": "hello again"}]},
            headers={"X-Device-FP": "fp-metrics-1"},
        )
        assert r3.status_code == 429
        assert _sample_value("trial_exhausted_total", {"kind": "chat"}) == exh_before + 1


def test_grafana_dashboard_json_valid_and_references_all_metrics():
    assert GRAFANA_PATH.exists(), f"Missing {GRAFANA_PATH}"
    raw = GRAFANA_PATH.read_text(encoding="utf-8")
    dash = json.loads(raw)
    assert isinstance(dash.get("panels"), list) and len(dash["panels"]) >= 5
    required_metrics = [
        "requests_total",
        "trial_exhausted_total",
        "safety_blocked_total",
        "comfy_seconds",
        "llm_first_token_seconds",
        "llm_estimated_tokens_total",
        "gpu_seconds_total",
        "daily_image_budget_remaining",
        "queue_depth",
        "refunds_total",
        "circuit_state",
    ]
    for metric in required_metrics:
        assert metric in raw, f"Grafana dashboard missing metric reference: {metric}"


# ---------------------------------------------------------------------------
# 3. /healthz & /readyz
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_healthz_and_readyz_states(monkeypatch):
    async def healthy_llm():
        return True, {"provider": "ollama", "status_code": 200}

    async def healthy_comfy():
        return True, "http://127.0.0.1:8188"

    monkeypatch.setattr(main_mod.router, "health", healthy_llm)
    monkeypatch.setattr(main_mod.comfy, "health", healthy_comfy)

    async with AsyncClient(transport=ASGITransport(app=main_mod.app), base_url="http://test") as client:
        hz = await client.get("/healthz")
        assert hz.status_code == 200
        assert hz.json() == {"status": "ok"}

        # Healthy readyz with memory backend and moderation_stage2 disabled
        rz = await client.get("/readyz")
        assert rz.status_code == 200
        body = rz.json()
        assert body["status"] == "ready"
        assert body["checks"]["moderation_stage2"] == {"status": "disabled"}

        # With moderation_model set
        monkeypatch.setattr(main_mod, "settings", replace(main_mod.settings, moderation_model="llama-guard-test"))
        rz_mod = await client.get("/readyz")
        assert rz_mod.status_code == 200
        assert rz_mod.json()["checks"]["moderation_stage2"] == {"status": "enabled", "model": "llama-guard-test"}

        # ComfyUI down -> 503
        async def unhealthy_comfy():
            return False, "connection refused"

        monkeypatch.setattr(main_mod.comfy, "health", unhealthy_comfy)
        rz_down = await client.get("/readyz")
        assert rz_down.status_code == 503
        assert rz_down.json()["status"] == "not_ready"
        assert rz_down.json()["checks"]["comfyui"]["ok"] is False
        monkeypatch.setattr(main_mod.comfy, "health", healthy_comfy)

        # Redis healthy + maxmemory-policy warning when allkeys-lru
        fake_r = fakeredis.aioredis.FakeRedis(decode_responses=True)

        async def fake_config_get_lru(param: str):
            return {"maxmemory-policy": "allkeys-lru"}

        fake_r.config_get = fake_config_get_lru  # type: ignore[method-assign]
        rb = RedisBackend(client=fake_r)
        tm_redis = TrialManager(main_mod.settings, backend=rb)
        monkeypatch.setattr(main_mod, "trial", tm_redis)

        rz_lru = await client.get("/readyz")
        assert rz_lru.status_code == 200
        assert rz_lru.json()["checks"]["redis"]["maxmemory_policy"] == "allkeys-lru"
        assert "maxmemory_policy_warning" in rz_lru.json()["checks"]["redis"]

        # Redis down -> 503
        async def failing_ping():
            return False

        monkeypatch.setattr(rb, "ping", failing_ping)
        rz_redis_down = await client.get("/readyz")
        assert rz_redis_down.status_code == 503
        assert rz_redis_down.json()["checks"]["redis"]["ok"] is False


# ---------------------------------------------------------------------------
# 4. Admin Kill Switches (Auth, IP Allowlist, Rate Limit, Live Toggles)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_flags_auth_ip_ratelimit_and_live_toggles(monkeypatch):
    # Unset ADMIN_TOKEN -> 403
    monkeypatch.setattr(main_mod, "settings", replace(main_mod.settings, admin_token=""))
    async with AsyncClient(
        transport=ASGITransport(app=main_mod.app, client=("127.0.0.1", 50001)),
        base_url="http://test",
    ) as client:
        assert (await client.get("/admin/flags")).status_code == 403
        assert (await client.post("/admin/flags", json={"maintenance_mode": True})).status_code == 403

    # Configure ADMIN_TOKEN + IP allowlist + tight RPM
    cfg_admin = replace(
        main_mod.settings,
        admin_token="top-secret-admin-key-32bytes-xxxx",
        admin_allowed_cidrs=("127.0.0.1/32", "::1/128"),
        admin_rpm=3,
    )
    monkeypatch.setattr(main_mod, "settings", cfg_admin)
    main_mod.admin_flags.settings = cfg_admin

    # Disallowed IP -> 403 even with valid token
    async with AsyncClient(
        transport=ASGITransport(app=main_mod.app, client=("198.51.100.5", 50001)),
        base_url="http://test",
    ) as client:
        r = await client.get(
            "/admin/flags",
            headers={"Authorization": "Bearer top-secret-admin-key-32bytes-xxxx"},
        )
        assert r.status_code == 403

    # Bad token from allowed IP -> 403; rate limit enforced after 3 calls
    async with AsyncClient(
        transport=ASGITransport(app=main_mod.app, client=("127.0.0.1", 50002)),
        base_url="http://test",
    ) as client:
        r_bad = await client.get("/admin/flags", headers={"X-Admin-Token": "wrong-token"})
        assert r_bad.status_code == 403
        r_ok1 = await client.get("/admin/flags", headers={"X-Admin-Token": "top-secret-admin-key-32bytes-xxxx"})
        assert r_ok1.status_code == 200
        r_ok2 = await client.post(
            "/admin/flags",
            json={"maintenance_mode": True},
            headers={"Authorization": "Bearer top-secret-admin-key-32bytes-xxxx"},
        )
        assert r_ok2.status_code == 200
        assert r_ok2.json()["flags"]["maintenance_mode"] is True

        # 4th call within 1 minute hits 429 rate limit
        r_rl = await client.get("/admin/flags", headers={"X-Admin-Token": "top-secret-admin-key-32bytes-xxxx"})
        assert r_rl.status_code == 429
        assert "Retry-After" in r_rl.headers

    # Test live enforcement of maintenance_mode, unfiltered_disabled, images_disabled
    cfg_admin_hi = replace(cfg_admin, admin_rpm=100)
    monkeypatch.setattr(main_mod, "settings", cfg_admin_hi)
    main_mod.admin_flags.settings = cfg_admin_hi
    main_mod.admin_flags.reset()

    tm = TrialManager(replace(cfg_admin_hi, trial_chat_limit=20, trial_image_limit=5))
    monkeypatch.setattr(main_mod, "trial", tm)
    main_mod.age_gate = main_mod.AgeGate(tm.secret, previous_secret=tm.previous_secret)

    async def fake_tool_stream(messages, content_mode):
        yield {"type": "tool_call", "name": "generate_visual_asset", "arguments": {"prompt": "a red apple"}}

    monkeypatch.setattr(main_mod.router, "stream_chat_or_tool", fake_tool_stream)

    async with AsyncClient(
        transport=ASGITransport(app=main_mod.app, client=("127.0.0.1", 50003)),
        base_url="http://test",
    ) as client:
        auth_h = {"Authorization": "Bearer top-secret-admin-key-32bytes-xxxx"}

        # 1. maintenance_mode=True -> 503 on /api/chat and /api/age-confirm
        await client.post("/admin/flags", json={"maintenance_mode": True}, headers=auth_h)
        r_maint = await client.post(
            "/api/chat",
            json={"messages": [{"role": "user", "content": "hi"}]},
            headers={"X-Device-FP": "fp-admin-1"},
        )
        assert r_maint.status_code == 503
        assert r_maint.json()["code"] == "SERVER_BUSY"
        assert r_maint.json()["reason"] == "maintenance"

        r_age_maint = await client.post(
            "/api/age-confirm",
            json={"confirm18": True},
            headers={"X-Device-FP": "fp-admin-1"},
        )
        assert r_age_maint.status_code == 503

        # Turn off maintenance, get valid age_ok cookie first
        await client.post("/admin/flags", json={"maintenance_mode": False}, headers=auth_h)
        r_age = await client.post(
            "/api/age-confirm",
            json={"confirm18": True},
            headers={"X-Device-FP": "fp-admin-1"},
        )
        assert r_age.status_code == 200

        # 2. unfiltered_disabled=True -> forces effective_content_mode="standard" even with age_ok
        await client.post("/admin/flags", json={"unfiltered_disabled": True, "images_disabled": True}, headers=auth_h)
        r_unf = await client.post(
            "/api/chat",
            json={"messages": [{"role": "user", "content": "draw an apple"}], "content_mode": "unfiltered_18_plus"},
            headers={"X-Device-FP": "fp-admin-1"},
        )
        assert r_unf.status_code == 200
        evs = _parse_sse(r_unf.text)
        sess = next(d for e, d in evs if e == "session")
        assert sess["effective_content_mode"] == "standard"

        # 3. images_disabled=True -> emitted IMAGES_DISABLED without charging image credit
        assert any(e == "error" and d["code"] == "IMAGES_DISABLED" for e, d in evs)
        trial_after = (await client.get("/api/trial")).json()
        assert trial_after["images_remaining"] == 5

        # /api/age-confirm also returns 503 while unfiltered_disabled=True
        r_age_dis = await client.post(
            "/api/age-confirm",
            json={"confirm18": True},
            headers={"X-Device-FP": "fp-admin-1"},
        )
        assert r_age_dis.status_code == 503


@pytest.mark.asyncio
async def test_admin_flags_redis_store():
    fake_r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    store = AdminFlagsStore(main_mod.settings, redis_client=fake_r)
    assert (await store.get_flags()).images_disabled is False
    updated = await store.update_flags({"images_disabled": True, "unfiltered_disabled": True})
    assert updated.images_disabled is True
    assert updated.unfiltered_disabled is True
    fetched = await store.get_flags()
    assert fetched.images_disabled is True
    assert fetched.unfiltered_disabled is True


# ---------------------------------------------------------------------------
# 5. Idempotency (Duplicate Prevention & 409 In-Flight Conflict)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_idempotency_prevents_double_charge_and_handles_inflight(monkeypatch):
    tm = TrialManager(replace(main_mod.settings, trial_chat_limit=10, trial_image_limit=5))
    monkeypatch.setattr(main_mod, "trial", tm)

    call_count = 0

    async def fake_stream(messages, content_mode):
        nonlocal call_count
        call_count += 1
        yield {"type": "token", "text": f"reply-{call_count}"}

    monkeypatch.setattr(main_mod.router, "stream_chat_or_tool", fake_stream)

    async with AsyncClient(transport=ASGITransport(app=main_mod.app), base_url="http://test") as client:
        # Invalid key format -> 400
        r_bad = await client.post(
            "/api/chat",
            json={"messages": [{"role": "user", "content": "hi"}]},
            headers={"X-Device-FP": "fp-idem", "Idempotency-Key": "bad key with spaces!"},
        )
        assert r_bad.status_code == 400

        # 1st request with Idempotency-Key consumes 1 chat credit
        r1 = await client.post(
            "/api/chat",
            json={"messages": [{"role": "user", "content": "hi"}]},
            headers={"X-Device-FP": "fp-idem", "Idempotency-Key": "key-abc-123"},
        )
        assert r1.status_code == 200
        assert call_count == 1
        st1 = (await client.get("/api/trial")).json()
        assert st1["chats_remaining"] == 9

        # 2nd request with SAME Idempotency-Key replays cached SSE, does NOT call LLM or charge credit
        r2 = await client.post(
            "/api/chat",
            json={"messages": [{"role": "user", "content": "hi"}]},
            headers={"X-Device-FP": "fp-idem", "Idempotency-Key": "key-abc-123"},
        )
        assert r2.status_code == 200
        assert r2.headers.get("x-idempotent-replay") == "true"
        assert call_count == 1
        evs2 = _parse_sse(r2.text)
        assert any(e == "token" and d["text"] == "reply-1" for e, d in evs2)
        st2 = (await client.get("/api/trial")).json()
        assert st2["chats_remaining"] == 9

        # In-flight conflict -> 409 IDEMPOTENCY_CONFLICT without charging credit
        # Pre-mark a key in_flight for this caller's identity
        # Derive ident by calling begin on the real store with the same ident via a slow stream
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_stream(messages, content_mode):
            started.set()
            await release.wait()
            yield {"type": "token", "text": "slow-done"}

        monkeypatch.setattr(main_mod.router, "stream_chat_or_tool", slow_stream)

        async def first_req():
            return await client.post(
                "/api/chat",
                json={"messages": [{"role": "user", "content": "slow"}]},
                headers={"X-Device-FP": "fp-idem", "Idempotency-Key": "key-inflight-1"},
            )

        t1 = asyncio.create_task(first_req())
        await asyncio.wait_for(started.wait(), timeout=2.0)

        r_conflict = await client.post(
            "/api/chat",
            json={"messages": [{"role": "user", "content": "slow"}]},
            headers={"X-Device-FP": "fp-idem", "Idempotency-Key": "key-inflight-1"},
        )
        assert r_conflict.status_code == 409
        assert r_conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

        release.set()
        r_slow = await t1
        assert r_slow.status_code == 200
        st3 = (await client.get("/api/trial")).json()
        # Only 1 more credit used (9 -> 8), conflict did NOT charge
        assert st3["chats_remaining"] == 8


@pytest.mark.asyncio
async def test_idempotency_store_redis_parity():
    assert validate_idempotency_key(None) is None
    assert validate_idempotency_key("  ") is None
    assert validate_idempotency_key("abc_123:def-456.7") == "abc_123:def-456.7"
    with pytest.raises(ValueError):
        validate_idempotency_key("invalid key!")

    fake_r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    store = IdempotencyStore(main_mod.settings, redis_client=fake_r, ttl_s=60)
    r1 = await store.begin("ident-1", "k1")
    assert r1.status == "acquired"
    r2 = await store.begin("ident-1", "k1")
    assert r2.status == "in_flight"
    await store.complete("ident-1", "k1", ["event: done\ndata: {}\n\n"])
    r3 = await store.begin("ident-1", "k1")
    assert r3.status == "completed"
    assert r3.cached_events == ["event: done\ndata: {}\n\n"]
    await store.release("ident-1", "k1")
    r4 = await store.begin("ident-1", "k1")
    assert r4.status == "acquired"


# ---------------------------------------------------------------------------
# 6. Circuit Breakers, OpenRouter 429 No-Retry Invariant, and Failover Matrix
# ---------------------------------------------------------------------------


def test_circuit_breaker_state_transitions():
    now = [100.0]
    cb = CircuitBreaker("test_upstream", failure_threshold=2, recovery_timeout_s=10.0, clock=lambda: now[0])
    assert cb.state == CircuitState.CLOSED
    assert cb.allow_request() is True

    cb.record_failure()
    assert cb.state == CircuitState.CLOSED
    assert cb.failure_count == 1

    cb.record_failure()
    assert cb.state == CircuitState.OPEN
    assert cb.is_open is True
    assert cb.allow_request() is False
    assert cb.retry_after_s() == pytest.approx(10.0)

    # Advance past recovery timeout -> HALF_OPEN
    now[0] += 10.5
    assert cb.state == CircuitState.HALF_OPEN
    assert cb.allow_request() is True
    # Only 1 probe allowed in HALF_OPEN
    assert cb.allow_request() is False

    # Probe failure -> immediately back to OPEN
    cb.record_failure()
    assert cb.state == CircuitState.OPEN

    # Advance again -> HALF_OPEN -> probe success -> CLOSED
    now[0] += 11.0
    assert cb.allow_request() is True
    cb.record_success()
    assert cb.state == CircuitState.CLOSED
    assert cb.failure_count == 0


def _make_mock_async_client(handler):
    transport = httpx.MockTransport(handler)

    class _PatchedClient(_REAL_ASYNC_CLIENT):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    return _PatchedClient


@pytest.mark.asyncio
async def test_openrouter_429_called_exact_once_never_retried_and_fails_over(monkeypatch):
    """CRITICAL INVARIANT: OpenRouter HTTP 429 MUST be called EXACTLY ONCE (never retried in a loop)."""
    or_calls = 0
    ol_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal or_calls, ol_calls
        if "openrouter.ai" in str(request.url):
            or_calls += 1
            return httpx.Response(429, json={"error": {"code": 429, "message": "Rate limit exceeded"}})
        if "/api/chat" in str(request.url):
            ol_calls += 1
            ndjson = (
                json.dumps({"message": {"content": "fallback-from-ollama"}, "done": False})
                + "\n"
                + json.dumps({"done": True})
                + "\n"
            )
            return httpx.Response(200, content=ndjson.encode("utf-8"))
        return httpx.Response(404)

    monkeypatch.setattr(httpx, "AsyncClient", _make_mock_async_client(handler))

    cfg = replace(
        load_settings({}),
        llm_provider="openrouter",
        openrouter_api_key="sk-or-test-key",
        openrouter_fallback_to_ollama=True,
    )
    r = LLMRouter(cfg)
    evs = [ev async for ev in r.stream_chat_or_tool([{"role": "user", "content": "hi"}], "standard")]

    # OpenRouter called EXACTLY ONCE — NEVER retried!
    assert or_calls == 1
    assert ol_calls == 1
    assert r.openrouter_breaker.state == CircuitState.OPEN
    assert any(e["type"] == "token" and "fallback-from-ollama" in e["text"] for e in evs)

    # Next call while breaker is OPEN skips OpenRouter completely (or_calls stays 1!)
    evs2 = [ev async for ev in r.stream_chat_or_tool([{"role": "user", "content": "hi2"}], "standard")]
    assert or_calls == 1
    assert ol_calls == 2
    assert any(e["type"] == "token" and "fallback-from-ollama" in e["text"] for e in evs2)

    # Without fallback: OpenRouter 429 called ONCE and surfaces UPSTREAM_RATE_LIMITED
    or_calls_nf = 0

    def handler_nf(request: httpx.Request) -> httpx.Response:
        nonlocal or_calls_nf
        or_calls_nf += 1
        return httpx.Response(429, text="rate limited")

    monkeypatch.setattr(httpx, "AsyncClient", _make_mock_async_client(handler_nf))
    cfg_nf = replace(cfg, openrouter_fallback_to_ollama=False)
    r_nf = LLMRouter(cfg_nf)
    evs_nf = [ev async for ev in r_nf.stream_chat_or_tool([{"role": "user", "content": "hi"}], "standard")]
    assert or_calls_nf == 1
    assert any(e["type"] == "error" and e["code"] == "UPSTREAM_RATE_LIMITED" for e in evs_nf)


@pytest.mark.asyncio
async def test_llm_router_full_provider_and_failover_matrix(monkeypatch):
    # 1. OpenRouter SSE happy path (comments, reasoning, content, split tool_calls, [DONE])
    sse_body = "\n".join(
        [
            ": OPENROUTER PROCESSING",
            "data: " + json.dumps({"choices": [{"delta": {"reasoning": "plan..."}}]}),
            "data: " + json.dumps({"choices": [{"delta": {"content": "Hello "}}]}),
            "data: "
            + json.dumps(
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {"index": 0, "function": {"name": "generate_visual_asset", "arguments": '{"prompt":'}}
                                ]
                            }
                        }
                    ]
                }
            ),
            "data: "
            + json.dumps(
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [{"index": 0, "function": {"arguments": ' "a cat"}'}}]
                            }
                        }
                    ]
                }
            ),
            "data: not-json",
            "data: [DONE]",
            "",
        ]
    )

    def or_ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse_body.encode("utf-8"))

    monkeypatch.setattr(httpx, "AsyncClient", _make_mock_async_client(or_ok_handler))
    cfg_or = replace(
        load_settings({}),
        llm_provider="openrouter",
        openrouter_api_key="sk-or-key",
        openrouter_fallback_to_ollama=False,
    )
    r_or = LLMRouter(cfg_or)
    evs = [ev async for ev in r_or.stream_chat_or_tool([{"role": "user", "content": "cat"}], "unfiltered_18_plus")]
    assert any(e["type"] == "thinking" and e["text"] == "plan..." for e in evs)
    assert any(e["type"] == "token" and e["text"] == "Hello " for e in evs)
    assert any(e["type"] == "tool_call" and e["arguments"] == {"prompt": "a cat"} for e in evs)

    # OpenRouter mid-stream 429 error object -> trips breaker immediately, never retries
    def or_mid_429(request: httpx.Request) -> httpx.Response:
        body = "data: " + json.dumps({"error": {"code": 429, "message": "quota"}}) + "\n"
        return httpx.Response(200, content=body.encode("utf-8"))

    monkeypatch.setattr(httpx, "AsyncClient", _make_mock_async_client(or_mid_429))
    r_or2 = LLMRouter(cfg_or)
    evs_429 = [ev async for ev in r_or2.stream_chat_or_tool([{"role": "user", "content": "hi"}], "standard")]
    assert any(e["type"] == "error" and e["code"] == "UPSTREAM_RATE_LIMITED" for e in evs_429)
    assert r_or2.openrouter_breaker.is_open

    # OpenRouter missing key -> CONFIG_ERROR
    r_nokey = LLMRouter(replace(cfg_or, openrouter_api_key=""))
    evs_nk = [ev async for ev in r_nokey.stream_chat_or_tool([{"role": "user", "content": "hi"}], "standard")]
    assert any(e["type"] == "error" and e["code"] == "CONFIG_ERROR" for e in evs_nk)

    # OpenRouter HTTP 500, timeout, connect error
    def or_500(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="server error")

    monkeypatch.setattr(httpx, "AsyncClient", _make_mock_async_client(or_500))
    r_500 = LLMRouter(cfg_or)
    evs_500 = [ev async for ev in r_500.stream_chat_or_tool([{"role": "user", "content": "hi"}], "standard")]
    assert any(e["type"] == "error" and e["code"] == "UPSTREAM_ERROR" for e in evs_500)

    def or_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout")

    monkeypatch.setattr(httpx, "AsyncClient", _make_mock_async_client(or_timeout))
    r_to = LLMRouter(cfg_or)
    evs_to = [ev async for ev in r_to.stream_chat_or_tool([{"role": "user", "content": "hi"}], "standard")]
    assert any(e["type"] == "error" and e["code"] == "UPSTREAM_TIMEOUT" for e in evs_to)

    def or_conn(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "AsyncClient", _make_mock_async_client(or_conn))
    r_ce = LLMRouter(cfg_or)
    evs_ce = [ev async for ev in r_ce.stream_chat_or_tool([{"role": "user", "content": "hi"}], "standard")]
    assert any(e["type"] == "error" and e["code"] == "UPSTREAM_UNAVAILABLE" for e in evs_ce)

    # 2. Ollama capability retries (400 tools -> 400 think -> 200 NDJSON with thinking, tool_calls, malformed line)
    ol_step = [0]

    def ol_retry_handler(request: httpx.Request) -> httpx.Response:
        ol_step[0] += 1
        if ol_step[0] == 1:
            return httpx.Response(400, text="model does not support tools")
        if ol_step[0] == 2:
            return httpx.Response(400, text="model does not support think")
        lines = [
            "not-json-line",
            json.dumps({"message": {"thinking": "pondering"}}),
            json.dumps(
                {
                    "message": {
                        "content": "<think>inner</think>hello",
                        "tool_calls": [{"function": {"name": "generate_visual_asset", "arguments": '{"prompt":"dog"}'}}],
                    },
                    "done": True,
                }
            ),
        ]
        return httpx.Response(200, content=("\n".join(lines) + "\n").encode("utf-8"))

    monkeypatch.setattr(httpx, "AsyncClient", _make_mock_async_client(ol_retry_handler))
    cfg_ol = replace(load_settings({}), llm_provider="ollama", ollama_think=True)
    r_ol = LLMRouter(cfg_ol)
    evs_ol = [ev async for ev in r_ol.stream_chat_or_tool([{"role": "user", "content": "hi"}], "standard")]
    assert ol_step[0] == 3
    assert any(e["type"] == "thinking" and e["text"] == "pondering" for e in evs_ol)
    assert any(e["type"] == "token" and "hello" in e["text"] for e in evs_ol)
    assert any(e["type"] == "tool_call" and e["arguments"] == {"prompt": "dog"} for e in evs_ol)

    # Ollama 404, mid-stream error, ConnectError, TimeoutException, open circuit
    def ol_404(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="not found")

    monkeypatch.setattr(httpx, "AsyncClient", _make_mock_async_client(ol_404))
    evs_404 = [ev async for ev in LLMRouter(cfg_ol).stream_chat_or_tool([{"role": "user", "content": "hi"}], "standard")]
    assert any(e["type"] == "error" and e["code"] == "MODEL_NOT_FOUND" for e in evs_404)

    def ol_stream_err(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=(json.dumps({"error": "oom"}) + "\n").encode("utf-8"))

    monkeypatch.setattr(httpx, "AsyncClient", _make_mock_async_client(ol_stream_err))
    evs_se = [ev async for ev in LLMRouter(cfg_ol).stream_chat_or_tool([{"role": "user", "content": "hi"}], "standard")]
    assert any(e["type"] == "error" and e["code"] == "UPSTREAM_ERROR" for e in evs_se)

    # Health checks
    def tags_ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"models": []})

    monkeypatch.setattr(httpx, "AsyncClient", _make_mock_async_client(tags_ok))
    ok_ol, _ = await LLMRouter(cfg_ol).health()
    assert ok_ol is True
    ok_or, _ = await LLMRouter(cfg_or).health()
    assert ok_or is True

    # OpenRouter breaker open + fallback to healthy Ollama -> health() returns True
    r_fb = LLMRouter(replace(cfg_or, openrouter_fallback_to_ollama=True))
    r_fb.openrouter_breaker.record_failure(trip_immediately=True)
    ok_fb, detail_fb = await r_fb.health()
    assert ok_fb is True
    assert "fallback_ollama" in detail_fb


def test_tag_extractor_edge_cases():
    ext = TagExtractor()
    evs = []
    for ch in 'a < b <<< <think>t1</think><tool_call>{"name":"generate_visual_asset","arguments":{"prompt":"sun"}}</tool_call>end':
        evs.extend(ext.feed(ch))
    evs.extend(ext.flush())
    assert "".join(e["text"] for e in evs if e["type"] == "thinking") == "t1"
    assert any(e["type"] == "tool_call" and e["arguments"]["prompt"] == "sun" for e in evs)
    assert "".join(e["text"] for e in evs if e["type"] == "token") == "a < b <<< end"

    # Unterminated tool call flushed at EOF + invalid JSON ignored
    ext2 = TagExtractor()
    ext2.feed(r'<tool_call>{"name":"x","arguments":"{\"k\":1}"}')
    fl = ext2.flush()
    assert fl == [{"type": "tool_call", "name": "x", "arguments": {"k": 1}}]

    ext3 = TagExtractor()
    ext3.feed("<tool_call>not-json</tool_call>")
    assert ext3.flush() == []


@pytest.mark.asyncio
async def test_comfy_open_circuit_fast_fails_and_refunds(monkeypatch):
    tm = TrialManager(replace(main_mod.settings, trial_chat_limit=10, trial_image_limit=3))
    monkeypatch.setattr(main_mod, "trial", tm)

    async def fake_tool_stream(messages, content_mode):
        yield {"type": "tool_call", "name": "generate_visual_asset", "arguments": {"prompt": "a sunset"}}

    monkeypatch.setattr(main_mod.router, "stream_chat_or_tool", fake_tool_stream)

    # Case 1: ComfyUI breaker is already OPEN -> fast-fails BEFORE charging image credit
    main_mod.comfy.breaker.record_failure(trip_immediately=True)
    assert main_mod.comfy.breaker.is_open is True

    async with AsyncClient(transport=ASGITransport(app=main_mod.app), base_url="http://test") as client:
        r1 = await client.post(
            "/api/chat",
            json={"messages": [{"role": "user", "content": "draw sunset"}]},
            headers={"X-Device-FP": "fp-cb-1"},
        )
        assert r1.status_code == 200
        evs1 = _parse_sse(r1.text)
        assert any(e == "error" and d["code"] == "CIRCUIT_OPEN" for e, d in evs1)
        st1 = (await client.get("/api/trial")).json()
        assert st1["images_remaining"] == 3

        # Case 2: CircuitOpenError raised inside generate_image_bytes -> refunds credit cleanly
        main_mod.comfy.breaker.reset()

        async def raise_open(*args, **kwargs):
            raise CircuitOpenError("comfyui", retry_after_s=15.0)

        monkeypatch.setattr(main_mod.comfy, "generate_image_bytes", raise_open)
        ref_before = _sample_value("refunds_total")
        r2 = await client.post(
            "/api/chat",
            json={"messages": [{"role": "user", "content": "draw sunset 2"}]},
            headers={"X-Device-FP": "fp-cb-1"},
        )
        assert r2.status_code == 200
        evs2 = _parse_sse(r2.text)
        assert any(e == "error" and d["code"] == "CIRCUIT_OPEN" for e, d in evs2)
        st2 = (await client.get("/api/trial")).json()
        assert st2["images_remaining"] == 3
        assert _sample_value("refunds_total") == ref_before + 1


@pytest.mark.asyncio
async def test_llm_router_extra_coverage_paths(monkeypatch):
    # Default zero-arg constructor (reads env vars)
    r_env = LLMRouter()
    assert r_env.provider in ("ollama", "openrouter")

    # Ollama ConnectError, TimeoutException, generic Exception, 500, and open circuit
    cfg_ol = replace(load_settings({}), llm_provider="ollama", ollama_think=False)

    def ol_conn(req):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx, "AsyncClient", _make_mock_async_client(ol_conn))
    r1 = LLMRouter(cfg_ol)
    evs = [e async for e in r1.stream_chat_or_tool([{"role": "user", "content": "hi"}], "standard")]
    assert any(e["code"] == "UPSTREAM_UNAVAILABLE" for e in evs if e["type"] == "error")
    ok, _ = await r1.health()
    assert ok is False

    def ol_to(req):
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(httpx, "AsyncClient", _make_mock_async_client(ol_to))
    evs_to = [e async for e in LLMRouter(cfg_ol).stream_chat_or_tool([{"role": "user", "content": "hi"}], "standard")]
    assert any(e["code"] == "UPSTREAM_TIMEOUT" for e in evs_to if e["type"] == "error")

    def ol_500(req):
        return httpx.Response(500, text="boom")

    monkeypatch.setattr(httpx, "AsyncClient", _make_mock_async_client(ol_500))
    evs_500 = [e async for e in LLMRouter(cfg_ol).stream_chat_or_tool([{"role": "user", "content": "hi"}], "standard")]
    assert any(e["code"] == "UPSTREAM_ERROR" for e in evs_500 if e["type"] == "error")

    # Open Ollama circuit -> CIRCUIT_OPEN and health() == False
    r_open = LLMRouter(cfg_ol)
    r_open.ollama_breaker.record_failure(trip_immediately=True)
    evs_open = [e async for e in r_open.stream_chat_or_tool([{"role": "user", "content": "hi"}], "standard")]
    assert any(e["code"] == "CIRCUIT_OPEN" for e in evs_open if e["type"] == "error")
    ok_open, _ = await r_open.health()
    assert ok_open is False

    # OpenRouter open circuit without fallback -> CIRCUIT_OPEN and health() == False
    cfg_or = replace(
        load_settings({}),
        llm_provider="openrouter",
        openrouter_api_key="sk-test",
        openrouter_fallback_to_ollama=False,
    )
    r_or_open = LLMRouter(cfg_or)
    r_or_open.openrouter_breaker.record_failure(trip_immediately=True)
    evs_or_open = [e async for e in r_or_open.stream_chat_or_tool([{"role": "user", "content": "hi"}], "standard")]
    assert any(e["code"] == "CIRCUIT_OPEN" for e in evs_or_open if e["type"] == "error")
    ok_or_open, _ = await r_or_open.health()
    assert ok_or_open is False

    # TagExtractor flush in think mode and text mode, empty chunk, non-dict JSON, bad args string
    ext = TagExtractor()
    assert ext.feed("") == []
    ext.feed("<think>unfin</th")
    assert ext.flush() == [{"type": "thinking", "text": "</th"}]
    ext.feed("<to")
    assert ext.flush() == [{"type": "token", "text": "<to"}]
    assert TagExtractor._parse_tool("[1, 2, 3]") is None
    assert TagExtractor._parse_tool('{"name": "ok", "arguments": "not-json"}') == {
        "type": "tool_call",
        "name": "ok",
        "arguments": {},
    }
    assert TagExtractor._parse_tool('{"name": 123, "arguments": {}}') is None


@pytest.mark.asyncio
async def test_phase_f_edge_coverage_helpers(monkeypatch):
    # 1. llm_router: 3x 400 tools/think exhausted, generic exception, openrouter bad tool json & flush
    cfg_ol = replace(load_settings({}), llm_provider="ollama", ollama_think=True)
    calls = [0]

    def always_400_think(req):
        calls[0] += 1
        return httpx.Response(400, text="does not support think")

    monkeypatch.setattr(httpx, "AsyncClient", _make_mock_async_client(always_400_think))
    evs = [e async for e in LLMRouter(cfg_ol).stream_chat_or_tool([{"role": "user", "content": "hi"}], "standard")]
    assert any(e["type"] == "error" for e in evs)

    def boom_generic(req):
        raise ValueError("unexpected")

    monkeypatch.setattr(httpx, "AsyncClient", _make_mock_async_client(boom_generic))
    evs_g = [e async for e in LLMRouter(cfg_ol).stream_chat_or_tool([{"role": "user", "content": "hi"}], "standard")]
    assert any(e["type"] == "error" and e["code"] == "UPSTREAM_ERROR" for e in evs_g)

    # OpenRouter: invalid tool JSON + partial tag flushed at end + non-429 mid-stream error
    cfg_or = replace(
        load_settings({}),
        llm_provider="openrouter",
        openrouter_api_key="sk-test",
        openrouter_fallback_to_ollama=False,
    )

    def or_flush_and_bad_args(req):
        body = "\n".join(
            [
                "data: " + json.dumps({"choices": [{"delta": {"content": "<to"}}]}),
                "data: "
                + json.dumps(
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {"index": 0, "function": {"name": "generate_visual_asset", "arguments": "{bad"}}
                                    ]
                                }
                            }
                        ]
                    }
                ),
                "data: [DONE]",
                "",
            ]
        )
        return httpx.Response(200, content=body.encode("utf-8"))

    monkeypatch.setattr(httpx, "AsyncClient", _make_mock_async_client(or_flush_and_bad_args))
    evs_f = [e async for e in LLMRouter(cfg_or).stream_chat_or_tool([{"role": "user", "content": "hi"}], "standard")]
    assert any(e["type"] == "token" and e["text"] == "<to" for e in evs_f)
    assert any(e["type"] == "tool_call" and e["arguments"] == {} for e in evs_f)

    # 2. admin_flags: IPv4-mapped IPv6, invalid IP/CIDR, Redis error graceful fallback
    from backend.security.admin_flags import _ip_in_cidrs

    assert _ip_in_cidrs("", ("127.0.0.1/32",)) is False
    assert _ip_in_cidrs("not-an-ip", ("127.0.0.1/32",)) is False
    assert _ip_in_cidrs("::ffff:127.0.0.1", ("bad-cidr", "127.0.0.1/32")) is True

    class _BrokenRedis:
        async def get(self, *a, **kw):
            raise RuntimeError("redis down")

        async def set(self, *a, **kw):
            raise RuntimeError("redis down")

        async def delete(self, *a, **kw):
            raise RuntimeError("redis down")

    af = AdminFlagsStore(main_mod.settings, redis_client=_BrokenRedis())
    assert (await af.get_flags()).maintenance_mode is False
    st = await af.update_flags({"maintenance_mode": True})
    assert st.maintenance_mode is True

    # 3. idempotency: Redis error fallback to memory + TTL expiry pruning
    idem = IdempotencyStore(main_mod.settings, redis_client=_BrokenRedis(), ttl_s=1)
    r1 = await idem.begin("id-fallback", "k-fb")
    assert r1.status == "acquired"
    await idem.complete("id-fallback", "k-fb", ["event: done\ndata: {}\n\n"])
    r2 = await idem.begin("id-fallback", "k-fb")
    assert r2.status == "completed"
    await idem.release("id-fallback", "k-fb")
    assert (await idem.begin("id-fallback", "k-fb")).status == "acquired"
