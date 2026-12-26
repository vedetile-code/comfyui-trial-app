"""Idempotency-Key store for POST /api/chat to prevent duplicate credit charges on retries."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Literal

from backend.config import Settings

logger = logging.getLogger("backend.security.idempotency")

_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
IdemStatus = Literal["acquired", "in_flight", "completed"]


@dataclass
class IdempotencyResult:
    status: IdemStatus
    cached_events: list[str] | None = None


def validate_idempotency_key(raw: str | None) -> str | None:
    """Return stripped key if valid, None if absent, or raise ValueError if malformed."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if not _KEY_RE.match(cleaned):
        raise ValueError("Invalid Idempotency-Key format")
    return cleaned


def _storage_key(identity: str, key: str) -> str:
    digest = hashlib.sha256(f"{identity}:{key}".encode("utf-8")).hexdigest()[:32]
    return f"idem:{digest}"


class IdempotencyStore:
    """Short-TTL idempotency store supporting memory and Redis backends."""

    MAX_CACHED_BYTES = 2 * 1024 * 1024

    def __init__(self, cfg: Settings, *, redis_client: Any = None, ttl_s: int | None = None) -> None:
        self.ttl_s = max(1, int(ttl_s if ttl_s is not None else cfg.idempotency_ttl_s))
        self._redis = redis_client
        self._lock = asyncio.Lock()
        # key -> (state, expires_at, events_or_none)
        self._mem: dict[str, tuple[str, float, list[str] | None]] = {}

        if self._redis is None and cfg.redis_url:
            try:
                import redis.asyncio as aioredis

                self._redis = aioredis.from_url(
                    cfg.redis_url,
                    decode_responses=True,
                    socket_connect_timeout=2.0,
                    socket_timeout=2.0,
                )
            except Exception as exc:
                logger.warning("idempotency_redis_init_failed err=%s", exc)
                self._redis = None

    def _prune_mem_locked(self, now: float) -> None:
        expired = [k for k, (_, exp, _) in self._mem.items() if exp <= now]
        for k in expired:
            del self._mem[k]

    async def begin(self, identity: str, key: str) -> IdempotencyResult:
        skey = _storage_key(identity, key)
        if self._redis is not None:
            try:
                in_flight_val = json.dumps({"state": "in_flight"})
                acquired = await self._redis.set(skey, in_flight_val, nx=True, ex=self.ttl_s)
                if acquired:
                    return IdempotencyResult(status="acquired")
                raw = await self._redis.get(skey)
                if not raw:
                    # Expired between SET NX and GET; try once more
                    if await self._redis.set(skey, in_flight_val, nx=True, ex=self.ttl_s):
                        return IdempotencyResult(status="acquired")
                    return IdempotencyResult(status="in_flight")
                data = json.loads(raw)
                if data.get("state") == "completed":
                    return IdempotencyResult(status="completed", cached_events=list(data.get("events") or []))
                return IdempotencyResult(status="in_flight")
            except Exception as exc:
                logger.warning("idempotency_redis_begin_failed err=%s", exc)

        now = time.monotonic()
        async with self._lock:
            self._prune_mem_locked(now)
            existing = self._mem.get(skey)
            if existing is None:
                self._mem[skey] = ("in_flight", now + self.ttl_s, None)
                return IdempotencyResult(status="acquired")
            state, _, events = existing
            if state == "completed":
                return IdempotencyResult(status="completed", cached_events=list(events or []))
            return IdempotencyResult(status="in_flight")

    async def complete(self, identity: str, key: str, events: list[str]) -> None:
        skey = _storage_key(identity, key)
        total_bytes = sum(len(e.encode("utf-8", "replace")) for e in events)
        stored_events = events if total_bytes <= self.MAX_CACHED_BYTES else events[-2:]

        if self._redis is not None:
            try:
                val = json.dumps({"state": "completed", "events": stored_events})
                await self._redis.set(skey, val, ex=self.ttl_s)
                return
            except Exception as exc:
                logger.warning("idempotency_redis_complete_failed err=%s", exc)

        now = time.monotonic()
        async with self._lock:
            self._mem[skey] = ("completed", now + self.ttl_s, list(stored_events))

    async def release(self, identity: str, key: str) -> None:
        """Release an in-flight key on failure so the client may retry safely."""
        skey = _storage_key(identity, key)
        if self._redis is not None:
            try:
                await self._redis.delete(skey)
                return
            except Exception as exc:
                logger.warning("idempotency_redis_release_failed err=%s", exc)

        async with self._lock:
            self._mem.pop(skey, None)

    def clear(self) -> None:
        self._mem.clear()
