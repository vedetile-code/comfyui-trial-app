"""Live redis-server integration checks for the Redis-backed stores.

These tests run only when ``REDIS_URL_LIVE`` is set (for example
``REDIS_URL_LIVE=redis://127.0.0.1:6379/15``). When it is unset they skip cleanly,
so the default suite keeps using fakeredis + lupa. Each test flushes only the
database named in ``REDIS_URL_LIVE``; point it at a dedicated DB index.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid

import backend.main as main_mod
import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from backend.security.idempotency import IdempotencyStore
from backend.security.image_store import RedisImageStore
from backend.security.trial_manager import RedisBackend

LIVE_REDIS_URL = os.environ.get("REDIS_URL_LIVE", "").strip()

pytestmark = [
    pytest.mark.live_redis,
    pytest.mark.skipif(
        not LIVE_REDIS_URL,
        reason="REDIS_URL_LIVE is not set; live redis-server checks skipped",
    ),
]


@pytest_asyncio.fixture
async def live_redis():
    client = aioredis.from_url(LIVE_REDIS_URL, decode_responses=True)
    await client.ping()
    await client.flushdb()
    try:
        yield client
    finally:
        await client.flushdb()
        await client.aclose()


@pytest_asyncio.fixture
async def live_redis_bytes():
    client = aioredis.from_url(LIVE_REDIS_URL, decode_responses=False)
    try:
        yield client
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_live_redis_server_is_real_and_reports_maxmemory_policy(live_redis):
    info = await live_redis.info("server")
    assert info["redis_version"]
    policy = await live_redis.config_get("maxmemory-policy")
    assert policy.get("maxmemory-policy") == "noeviction"


@pytest.mark.asyncio
async def test_live_redis_trial_backend_parity_and_lua(live_redis):
    backend = RedisBackend(client=live_redis, failure_mode="FAIL_CLOSED")
    t0 = 1_700_000_000.0
    assert await backend.ping() is True

    ok1, rem1, rst1 = await backend.consume("p:win", 2, t0, True, window=10, member="m1")
    assert (ok1, rem1) == (True, 1)
    assert rst1 >= 1
    ok2, rem2, _ = await backend.consume("p:win", 2, t0 + 1, True, window=10, member="m2")
    assert (ok2, rem2) == (True, 0)
    ok3, rem3, _ = await backend.consume("p:win", 2, t0 + 2, True, window=10, member="m3")
    assert (ok3, rem3) == (False, 0)

    assert await backend.refund("p:win", "m2") is True
    ok4, rem4, _ = await backend.consume("p:win", 2, t0 + 3, True, window=10, member="m4")
    assert (ok4, rem4) == (True, 0)

    ok5, rem5, _ = await backend.consume("p:win", 2, t0 + 15, True, window=10, member="m5")
    assert (ok5, rem5) == (True, 1)

    b1, _ = await backend.token_bucket("p:tb", 2.0, 0.5, t0, 1.0)
    b2, _ = await backend.token_bucket("p:tb", 2.0, 0.5, t0, 1.0)
    b3, ra3 = await backend.token_bucket("p:tb", 2.0, 0.5, t0, 1.0)
    assert b1 is True and b2 is True
    assert b3 is False and ra3 >= 1
    b4, _ = await backend.token_bucket("p:tb", 2.0, 0.5, t0 + 2.0, 1.0)
    assert b4 is True

    assert await backend.has_marker("p:mark", t0) is False
    await backend.set_marker("p:mark", 60, t0)
    assert await backend.has_marker("p:mark", t0 + 1) is True


@pytest.mark.asyncio
async def test_live_redis_concurrent_credit_race_grants_exact_limit(live_redis):
    backend = RedisBackend(client=live_redis, failure_mode="FAIL_CLOSED")
    now = time.time()
    key = f"race:{uuid.uuid4().hex}"

    async def attempt(i: int) -> bool:
        allowed, _, _ = await backend.consume(key, 5, now, True, member=f"m:{i}")
        return allowed

    results = await asyncio.gather(*(attempt(i) for i in range(50)))
    assert sum(1 for r in results if r) == 5
    assert sum(1 for r in results if not r) == 45


@pytest.mark.asyncio
async def test_live_redis_image_store_cap_eviction_and_delete(live_redis, live_redis_bytes):
    store = RedisImageStore(max_bytes=4096, client=live_redis_bytes)
    now = time.time()
    blob_a, blob_b, blob_c = b"A" * 2048, b"B" * 2048, b"C" * 2048

    id_a = await store.put(blob_a, ttl_s=60, now=now)
    id_b = await store.put(blob_b, ttl_s=60, now=now + 1)
    assert await store.get(id_a, now=now + 1) == blob_a
    assert await store.get(id_b, now=now + 1) == blob_b

    id_c = await store.put(blob_c, ttl_s=60, now=now + 2)
    assert await store.get(id_a, now=now + 2) is None
    assert await store.get(id_b, now=now + 2) == blob_b
    assert await store.get(id_c, now=now + 2) == blob_c

    assert await store.delete(id_b) is True
    assert await store.get(id_b, now=now + 2) is None

    with pytest.raises(ValueError, match="exceeds"):
        await store.put(b"X" * 5000, ttl_s=60, now=now + 3)


@pytest.mark.asyncio
async def test_live_redis_idempotency_store_lifecycle(live_redis):
    store = IdempotencyStore(main_mod.settings, redis_client=live_redis, ttl_s=60)
    ident = f"ident-{uuid.uuid4().hex}"
    r1 = await store.begin(ident, "k1")
    assert r1.status == "acquired"
    r2 = await store.begin(ident, "k1")
    assert r2.status == "in_flight"
    await store.complete(ident, "k1", ["event: done\ndata: {}\n\n"])
    r3 = await store.begin(ident, "k1")
    assert r3.status == "completed"
    assert r3.cached_events == ["event: done\ndata: {}\n\n"]
    await store.release(ident, "k1")
    r4 = await store.begin(ident, "k1")
    assert r4.status == "acquired"
