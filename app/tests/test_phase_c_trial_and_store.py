import asyncio
import hashlib
import logging
import time

import backend.main as main_mod
import fakeredis.aioredis as fakeredis_aio
import pytest
from backend.config import load_settings
from backend.security.trial_manager import (
    CapacityReached,
    MemoryBackend,
    RateLimited,
    RedisBackend,
    ServerBusy,
    TrialExhausted,
    TrialManager,
)
from fastapi import Response
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request


def _req(ip: str = "198.51.100.10", fp: str = "fp-1", cookie: str | None = None, auth: str | None = None) -> Request:
    headers: list[tuple[bytes, bytes]] = []
    if fp:
        headers.append((b"x-device-fp", fp.encode("latin-1")))
    if cookie:
        headers.append((b"cookie", cookie.encode("latin-1")))
    if auth:
        headers.append((b"authorization", auth.encode("latin-1")))
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/chat",
            "headers": headers,
            "client": (ip, 50000),
        }
    )


def _make_cfg(**overrides: str):
    env = {
        "ENV": "development",
        "TRIAL_SECRET": "a" * 40,
        "TRIAL_IMAGE_LIMIT": "5",
        "TRIAL_CHAT_LIMIT": "30",
        "TRIAL_SUBNET_MULTIPLIER": "4",
        "GLOBAL_IMAGE_BUDGET_PER_DAY": "500",
        "SUBNET_CHAT_RPM": "60",
        "SUBNET_TRIAL_RPM": "120",
        "POW_DIFFICULTY": "0",
    }
    env.update(overrides)
    return load_settings(env)


def _make_backend(kind: str):
    if kind == "memory":
        return MemoryBackend(max_keys=5000)
    fake = fakeredis_aio.FakeRedis(decode_responses=True)
    return RedisBackend(client=fake, failure_mode="FAIL_CLOSED")


@pytest.mark.asyncio
async def test_r3_200_fresh_identities_same_subnet_capped():
    """R3: N=200 fresh identities from one /24 rotating cookies & FPs -> total images <= subnet cap."""
    cfg = _make_cfg(TRIAL_IMAGE_LIMIT="5", TRIAL_SUBNET_MULTIPLIER="4")
    tm = TrialManager(cfg, backend=MemoryBackend())
    subnet_cap = cfg.trial_image_limit * cfg.trial_subnet_multiplier  # 20

    served = 0
    exhausted_count = 0
    for i in range(200):
        # Different host in same /24, fresh cookie (none), fresh fingerprint
        req = _req(ip=f"198.51.100.{(i % 250) + 1}", fp=f"fresh-fp-{i}")
        resp = Response()
        try:
            await tm.verify_and_consume(req, resp, "image")
            served += 1
        except TrialExhausted:
            exhausted_count += 1

    assert served == subnet_cap
    assert exhausted_count == 200 - subnet_cap


@pytest.mark.asyncio
async def test_r3_fp_rotation_does_not_mint_fresh_quota_and_logs_anomaly(caplog):
    cfg = _make_cfg(TRIAL_IMAGE_LIMIT="2", TRIAL_SUBNET_MULTIPLIER="10")
    tm = TrialManager(cfg, backend=MemoryBackend())

    resp0 = Response()
    _tid, token = tm.ensure_tid_and_token(_req(), resp0)

    with caplog.at_level(logging.WARNING, logger="backend.security.trial_manager"):
        # Rotate X-Device-FP on every call with the same tid + subnet
        await tm.verify_and_consume(_req(fp="fp-a", auth=f"Trial {token}"), Response(), "image")
        await tm.verify_and_consume(_req(fp="fp-b", auth=f"Trial {token}"), Response(), "image")
        # 3rd image MUST be exhausted despite new fingerprint!
        with pytest.raises(TrialExhausted):
            await tm.verify_and_consume(_req(fp="fp-c", auth=f"Trial {token}"), Response(), "image")

        # Trigger anomaly (>5 fps for same tid)
        for idx in range(6):
            tm.identity(_req(fp=f"fp-rot-{idx}", auth=f"Trial {token}"), Response())

    assert any("trial_anomaly_detected" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_r3_cookie_independent_per_subnet_rate_limiter():
    cfg = _make_cfg(SUBNET_CHAT_RPM="5", SUBNET_TRIAL_RPM="3")
    tm = TrialManager(cfg, backend=MemoryBackend())

    # 5 fresh cookie-less requests on /api/chat succeed, 6th raises RateLimited
    for i in range(5):
        await tm.check_subnet_rate_limit(_req(ip=f"203.0.113.{i + 1}", fp=f"fp-{i}"), "chat")
    with pytest.raises(RateLimited) as exc_info:
        await tm.check_subnet_rate_limit(_req(ip="203.0.113.99", fp="fp-99"), "chat")
    assert exc_info.value.retry_after_s >= 1

    # /api/trial has its own independent bucket
    for i in range(3):
        await tm.check_subnet_rate_limit(_req(ip="203.0.113.10"), "trial")
    with pytest.raises(RateLimited):
        await tm.check_subnet_rate_limit(_req(ip="203.0.113.11"), "trial")


@pytest.mark.asyncio
async def test_r3_global_daily_image_budget_circuit_breaks():
    cfg = _make_cfg(GLOBAL_IMAGE_BUDGET_PER_DAY="3", TRIAL_IMAGE_LIMIT="5", TRIAL_SUBNET_MULTIPLIER="4")
    tm = TrialManager(cfg, backend=MemoryBackend())

    # 3 distinct subnets consume 1 image each
    for subnet_idx in range(1, 4):
        await tm.verify_and_consume(_req(ip=f"198.51.{subnet_idx}.10"), Response(), "image")

    # 4th image from a brand new subnet hits global daily budget
    with pytest.raises(CapacityReached) as exc_info:
        await tm.verify_and_consume(_req(ip="198.51.99.10"), Response(), "image")
    assert exc_info.value.reset_in_seconds >= 1


def _solve_pow(challenge: str, difficulty: int) -> str:
    n = 0
    while True:
        sol = str(n)
        digest = hashlib.sha256(f"{challenge}:{sol}".encode()).digest()
        bits = 0
        for b in digest:
            if b == 0:
                bits += 8
            else:
                bits += 8 - b.bit_length()
                break
        if bits >= difficulty:
            return sol
        n += 1


@pytest.mark.asyncio
async def test_r3_pow_challenge_verify_and_first_request_only(monkeypatch):
    cfg = _make_cfg(POW_DIFFICULTY="6")
    tm = TrialManager(cfg, backend=MemoryBackend())
    monkeypatch.setattr(main_mod, "trial", tm)

    async def fake_stream(messages, content_mode):
        yield {"type": "token", "text": "hello"}

    monkeypatch.setattr(main_mod.router, "stream_chat_or_tool", fake_stream)

    transport = ASGITransport(app=main_mod.app)
    async with AsyncClient(transport=transport, base_url="http://test", headers={"X-Device-FP": "fp-pow"}) as client:
        t_res = await client.get("/api/trial")
        assert t_res.status_code == 200
        body = t_res.json()
        assert "pow" in body
        challenge = body["pow"]["challenge"]
        difficulty = body["pow"]["difficulty"]
        assert difficulty == 6

        # Missing solution -> 428 POW_REQUIRED
        r_bad = await client.post("/api/chat", json={"messages": [{"role": "user", "content": "hi"}]})
        assert r_bad.status_code == 428
        assert r_bad.json()["code"] == "POW_REQUIRED"

        # Valid solution -> 200 OK
        sol = _solve_pow(challenge, difficulty)
        r_ok = await client.post(
            "/api/chat",
            json={"messages": [{"role": "user", "content": "hi"}]},
            headers={"X-PoW-Challenge": challenge, "X-PoW-Solution": sol},
        )
        assert r_ok.status_code == 200

        # Second request for same tid does NOT need PoW again
        r_second = await client.post("/api/chat", json={"messages": [{"role": "user", "content": "hi again"}]})
        assert r_second.status_code == 200


def test_r3_dual_key_secret_rotation():
    old_secret = "old-secret-key-at-least-32-bytes-long!!"
    new_secret = "new-secret-key-at-least-32-bytes-long!!"

    tm_old = TrialManager(_make_cfg(TRIAL_SECRET=old_secret), backend=MemoryBackend())
    old_token = tm_old.make_token("tid-rotation-123456")

    tm_new = TrialManager(
        _make_cfg(TRIAL_SECRET=new_secret, TRIAL_SECRET_PREVIOUS=old_secret),
        backend=MemoryBackend(),
    )
    assert tm_new.read_tid(_req(auth=f"Trial {old_token}")) == "tid-rotation-123456"

    # Without TRIAL_SECRET_PREVIOUS, old token is rejected
    tm_strict = TrialManager(_make_cfg(TRIAL_SECRET=new_secret), backend=MemoryBackend())
    assert tm_strict.read_tid(_req(auth=f"Trial {old_token}")) is None


@pytest.mark.asyncio
async def test_r9_memory_backend_cap_fails_closed_without_evicting_live_quotas(caplog):
    backend = MemoryBackend(max_keys=5)
    t0 = 1_700_000_000.0

    # Fill 5 live keys
    for i in range(5):
        ok, rem, _ = await backend.consume(f"k:{i}", 2, t0, True, window=60)
        assert ok is True and rem == 1

    # 6th new key MUST fail closed with ServerBusy and MUST NOT evict any live key
    with (
        caplog.at_level(logging.WARNING, logger="backend.security.trial_manager"),
        pytest.raises(ServerBusy),
    ):
        await backend.consume("k:overflow", 2, t0 + 1, True, window=60)
    assert any("memory_store_cap_reached" in rec.message for rec in caplog.records)

    # All 5 live keys are still intact with remaining=1
    for i in range(5):
        ok, rem, _ = await backend.consume(f"k:{i}", 2, t0 + 2, False, window=60)
        assert ok is True and rem == 1

    # After expiry (t0 + 65), pruning expired keys frees capacity for a new key
    ok, rem, _ = await backend.consume("k:after-expiry", 2, t0 + 65, True, window=60)
    assert ok is True and rem == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_kind", ["memory", "redis"])
async def test_r9_concurrency_race_grants_exact_allowed_credits(backend_kind: str):
    """R9: Under 50 concurrent requests with limit=5, EXACTLY 5 credits are granted."""
    backend = _make_backend(backend_kind)
    now = time.time()

    async def attempt(i: int) -> bool:
        allowed, _, _ = await backend.consume("race:key", 5, now, True, member=f"m:{i}")
        return allowed

    results = await asyncio.gather(*(attempt(i) for i in range(50)))
    assert sum(1 for r in results if r) == 5
    assert sum(1 for r in results if not r) == 45


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_kind", ["memory", "redis"])
async def test_r9_redis_memory_store_parity(backend_kind: str):
    """R9: Shared parity suite parametrized over BOTH memory and fakeredis+Lua."""
    backend = _make_backend(backend_kind)
    t0 = 1_700_000_000.0

    assert await backend.ping() is True

    # Sliding window consume + refund parity
    ok1, rem1, rst1 = await backend.consume("p:win", 2, t0, True, window=10, member="m1")
    assert (ok1, rem1) == (True, 1)
    assert rst1 >= 1

    ok2, rem2, _ = await backend.consume("p:win", 2, t0 + 1, True, window=10, member="m2")
    assert (ok2, rem2) == (True, 0)

    ok3, rem3, _ = await backend.consume("p:win", 2, t0 + 2, True, window=10, member="m3")
    assert (ok3, rem3) == (False, 0)

    # Refund m2 restores 1 credit
    assert await backend.refund("p:win", "m2") is True
    ok4, rem4, _ = await backend.consume("p:win", 2, t0 + 3, True, window=10, member="m4")
    assert (ok4, rem4) == (True, 0)

    # Window expiry frees credits
    ok5, rem5, _ = await backend.consume("p:win", 2, t0 + 15, True, window=10, member="m5")
    assert (ok5, rem5) == (True, 1)

    # Token bucket parity
    b1, ra1 = await backend.token_bucket("p:tb", 2.0, 0.5, t0, 1.0)
    b2, ra2 = await backend.token_bucket("p:tb", 2.0, 0.5, t0, 1.0)
    b3, ra3 = await backend.token_bucket("p:tb", 2.0, 0.5, t0, 1.0)
    assert (b1, ra1) == (True, 0)
    assert (b2, ra2) == (True, 0)
    assert b3 is False and ra3 >= 1
    # After 2 seconds at 0.5 tokens/sec, 1 token refilled
    b4, ra4 = await backend.token_bucket("p:tb", 2.0, 0.5, t0 + 2.0, 1.0)
    assert (b4, ra4) == (True, 0)

    # Markers parity
    assert await backend.has_marker("p:mark", t0) is False
    await backend.set_marker("p:mark", 60, t0)
    assert await backend.has_marker("p:mark", t0 + 1) is True


@pytest.mark.asyncio
async def test_r9_redis_failure_modes_fail_closed_vs_fail_open():
    class _BrokenRedis:
        def register_script(self, script: str):
            async def _boom(*args, **kwargs):
                raise ConnectionError("redis down")

            return _boom

        async def ping(self):
            raise ConnectionError("redis down")

    closed = RedisBackend(client=_BrokenRedis(), failure_mode="FAIL_CLOSED")
    assert await closed.ping() is False
    with pytest.raises(ServerBusy):
        await closed.consume("k", 5, time.time(), True)
    with pytest.raises(ServerBusy):
        await closed.token_bucket("k", 5.0, 1.0, time.time())

    opened = RedisBackend(client=_BrokenRedis(), failure_mode="FAIL_OPEN")
    ok, rem, rst = await opened.consume("k", 5, time.time(), True)
    assert (ok, rem, rst) == (True, 5, 0)
    bok, bra = await opened.token_bucket("k", 5.0, 1.0, time.time())
    assert (bok, bra) == (True, 0)


def test_r9_multi_worker_memory_warning(caplog):
    cfg = _make_cfg(WEB_CONCURRENCY="4", REDIS_URL="")
    with caplog.at_level(logging.WARNING, logger="backend.security.trial_manager"):
        TrialManager(cfg)
    assert any("memory_store_multi_worker" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_r9_trial_manager_aliases_refund_and_pow_edges():
    cfg = _make_cfg(POW_DIFFICULTY="4", TRIAL_IMAGE_LIMIT="3", TRIAL_CHAT_LIMIT="5")
    backend = MemoryBackend(max_keys=10)
    tm = TrialManager(cfg, backend=backend)

    # Backwards-compatible aliases: resolve_identity, status, check_and_consume
    req = _req(ip="198.51.100.50", fp="fp-alias")
    resp = Response()
    tid, ident, net = tm.resolve_identity(req, resp)
    assert len(tid) >= 8 and ident and net

    st0 = await tm.status(req, Response())
    assert st0.chats_remaining == 5

    st1 = await tm.check_and_consume(req, Response(), "chat")
    assert st1.chats_remaining == 4

    # Refund receipt & missing-key refund
    _, receipt = await tm.verify_and_consume_with_receipt(req, Response(), "image")
    assert await tm.refund(receipt) == 3  # ident + subnet + global
    assert await tm.refund(None) == 0
    assert await backend.refund("nonexistent:key", "m") is False

    # MemoryBackend bucket + marker pruning on expiry
    t0 = 1_800_000_000.0
    await backend.token_bucket("b:exp", 1.0, 1.0, t0, 1.0)
    await backend.set_marker("m:exp", 5, t0)
    assert await backend.has_marker("m:exp", t0 + 10) is False
    # Prune expired bucket
    backend._prune_expired_locked(t0 + 500)
    assert "b:exp" not in backend._buckets

    # PoW malformed / expired challenge edges
    assert tm.verify_pow_solution(tid, None, "0") is False
    assert tm.verify_pow_solution(tid, "bad-format", "0") is False
    assert tm.verify_pow_solution(tid, "nonce.notint.4.sig", "0") is False
    assert tm.verify_pow_solution(tid, "nonce.1.4.sig", "0") is False
    assert tm.verify_pow_solution(tid, f"nonce.{int(time.time()) + 60}.4.badsig", "0") is False
