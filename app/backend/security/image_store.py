import asyncio
import base64
import hashlib
import hmac
import re
import time
import uuid
from collections import OrderedDict
from typing import Any, Literal

from backend.config import Settings, load_settings

_IMAGE_ID_RE = re.compile(r"^[0-9a-f]{16,64}$")


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")


class MemoryImageStore:
    """Bounded in-memory TTL blob store with byte cap and FIFO/TTL eviction."""

    def __init__(self, max_bytes: int = 128 * 1024 * 1024) -> None:
        if max_bytes < 1024:
            raise ValueError("max_bytes must be >= 1024")
        self.max_bytes = int(max_bytes)
        self._entries: OrderedDict[str, tuple[bytes, float]] = OrderedDict()
        self._total_bytes = 0
        self._lock = asyncio.Lock()

    def _purge_expired_locked(self, now: float) -> None:
        expired = [k for k, (_, exp) in self._entries.items() if exp <= now]
        for k in expired:
            data, _ = self._entries.pop(k)
            self._total_bytes -= len(data)

    async def put(self, data: bytes, ttl_s: int, *, now: float | None = None) -> str:
        size = len(data)
        if size > self.max_bytes:
            raise ValueError(f"Blob size {size} exceeds store max_bytes {self.max_bytes}")
        ts = time.time() if now is None else now
        async with self._lock:
            self._purge_expired_locked(ts)
            while self._total_bytes + size > self.max_bytes and self._entries:
                _, (old_data, _) = self._entries.popitem(last=False)
                self._total_bytes -= len(old_data)
            image_id = uuid.uuid4().hex
            self._entries[image_id] = (data, ts + float(ttl_s))
            self._total_bytes += size
            return image_id

    async def get(self, image_id: str, *, now: float | None = None) -> bytes | None:
        ts = time.time() if now is None else now
        async with self._lock:
            item = self._entries.get(image_id)
            if item is None:
                return None
            data, exp = item
            if exp <= ts:
                self._entries.pop(image_id, None)
                self._total_bytes -= len(data)
                return None
            return data

    async def delete(self, image_id: str) -> bool:
        async with self._lock:
            item = self._entries.pop(image_id, None)
            if item is None:
                return False
            self._total_bytes -= len(item[0])
            return True

    def stats(self) -> dict[str, int]:
        return {
            "entries": len(self._entries),
            "total_bytes": self._total_bytes,
            "max_bytes": self.max_bytes,
        }


class RedisImageStore:
    """Bounded Redis TTL blob store with byte-cap FIFO eviction."""

    _INDEX_KEY = "img:index"

    def __init__(
        self,
        redis_url: str = "",
        max_bytes: int = 128 * 1024 * 1024,
        *,
        client: Any | None = None,
    ) -> None:
        if max_bytes < 1024:
            raise ValueError("max_bytes must be >= 1024")
        self.max_bytes = int(max_bytes)
        if client is not None:
            self._client = client
        else:
            import redis.asyncio as aioredis

            self._client = aioredis.from_url(redis_url, decode_responses=False)

    @staticmethod
    def _blob_key(image_id: str) -> str:
        return f"img:blob:{image_id}"

    async def _evict_for_space(self, needed: int, now: float) -> None:
        # Remove expired index entries first
        await self._client.zremrangebyscore(self._INDEX_KEY, "-inf", now)
        members = await self._client.zrange(self._INDEX_KEY, 0, -1)
        parsed: list[tuple[bytes, str, int]] = []
        total = 0
        for raw in members:
            s = raw.decode("utf-8", "ignore") if isinstance(raw, bytes) else str(raw)
            parts = s.split(":", 1)
            if len(parts) != 2:
                continue
            try:
                sz = int(parts[1])
            except ValueError:
                continue
            parsed.append((raw, parts[0], sz))
            total += sz

        for raw, old_id, sz in parsed:
            if total + needed <= self.max_bytes:
                break
            await self._client.delete(self._blob_key(old_id))
            await self._client.zrem(self._INDEX_KEY, raw)
            total -= sz

    async def put(self, data: bytes, ttl_s: int, *, now: float | None = None) -> str:
        size = len(data)
        if size > self.max_bytes:
            raise ValueError(f"Blob size {size} exceeds store max_bytes {self.max_bytes}")
        ts = time.time() if now is None else now
        await self._evict_for_space(size, ts)
        image_id = uuid.uuid4().hex
        exp = ts + float(ttl_s)
        await self._client.set(self._blob_key(image_id), data, ex=max(1, int(ttl_s)))
        await self._client.zadd(self._INDEX_KEY, {f"{image_id}:{size}": exp})
        return image_id

    async def get(self, image_id: str, *, now: float | None = None) -> bytes | None:
        val = await self._client.get(self._blob_key(image_id))
        if val is None:
            return None
        return bytes(val)

    async def delete(self, image_id: str) -> bool:
        deleted = await self._client.delete(self._blob_key(image_id))
        return bool(deleted)


class ImageStore:
    """Short-lived HMAC-signed image delivery store (R11)."""

    def __init__(
        self,
        cfg: Settings | None = None,
        *,
        secret: bytes,
        previous_secret: bytes | None = None,
        backend: MemoryImageStore | RedisImageStore | None = None,
    ) -> None:
        self._cfg = cfg if cfg is not None else load_settings()
        self._secret = secret
        self._previous_secret = previous_secret
        self.default_ttl_s = self._cfg.image_url_ttl_s
        if backend is not None:
            self.backend: MemoryImageStore | RedisImageStore = backend
        elif self._cfg.redis_url:
            self.backend = RedisImageStore(
                self._cfg.redis_url,
                max_bytes=self._cfg.image_store_max_bytes,
            )
        else:
            self.backend = MemoryImageStore(max_bytes=self._cfg.image_store_max_bytes)

    def _sign_with(self, key: bytes, image_id: str, exp: int) -> str:
        msg = f"img:{image_id}:{exp}".encode("utf-8")
        return _b64e(hmac.new(key, msg, hashlib.sha256).digest())

    def sign_url(self, image_id: str, exp: int) -> str:
        sig = self._sign_with(self._secret, image_id, exp)
        return f"/api/image/{image_id}?exp={exp}&sig={sig}"

    def verify_signature(
        self,
        image_id: str,
        exp: int | str | None,
        sig: str | None,
        *,
        now: float | None = None,
    ) -> bool:
        if not image_id or not _IMAGE_ID_RE.match(image_id):
            return False
        if exp is None or not sig:
            return False
        try:
            exp_i = int(exp)
        except (TypeError, ValueError):
            return False
        ts = int(time.time() if now is None else now)
        if exp_i < ts:
            return False
        if hmac.compare_digest(sig, self._sign_with(self._secret, image_id, exp_i)):
            return True
        if self._previous_secret is not None:
            if hmac.compare_digest(sig, self._sign_with(self._previous_secret, image_id, exp_i)):
                return True
        return False

    async def store_and_sign(
        self,
        data: bytes,
        *,
        ttl_s: int | None = None,
        now: float | None = None,
    ) -> tuple[str, str]:
        ttl = self.default_ttl_s if ttl_s is None else int(ttl_s)
        ts = time.time() if now is None else now
        image_id = await self.backend.put(data, ttl, now=ts)
        exp = int(ts) + ttl
        return image_id, self.sign_url(image_id, exp)

    async def get_verified(
        self,
        image_id: str,
        exp: int | str | None,
        sig: str | None,
        *,
        now: float | None = None,
    ) -> tuple[Literal["ok", "forbidden", "not_found"], bytes | None]:
        if not self.verify_signature(image_id, exp, sig, now=now):
            return "forbidden", None
        data = await self.backend.get(image_id, now=now)
        if data is None:
            return "not_found", None
        return "ok", data
