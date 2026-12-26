import asyncio
import base64
import hashlib
import hmac
import json
import logging
import math
import os
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, Optional, Sequence

from fastapi import Request, Response

from backend.config import RedisFailureMode, Settings, load_settings
from backend.security.proxy import extract_client_ip, parse_trusted_cidrs, subnet_for_ip

logger = logging.getLogger("backend.security.trial_manager")

COOKIE_NAME = "grok_trial_sig"
WINDOW_SECONDS = 24 * 60 * 60
POW_CHALLENGE_TTL_SECONDS = 600
CostType = Literal["chat", "image"]
RateEndpoint = Literal["chat", "trial"]


class TrialExhausted(Exception):
    def __init__(self, reset_in_seconds: int, cost_type: str):
        super().__init__("TRIAL_EXHAUSTED")
        self.reset_in_seconds = reset_in_seconds
        self.cost_type = cost_type


class RateLimited(Exception):
    def __init__(self, retry_after_s: int, scope: str = "subnet"):
        super().__init__("RATE_LIMITED")
        self.retry_after_s = max(1, int(retry_after_s))
        self.scope = scope


class CapacityReached(Exception):
    def __init__(self, reset_in_seconds: int):
        super().__init__("CAPACITY_REACHED")
        self.reset_in_seconds = max(1, int(reset_in_seconds))


class ServerBusy(Exception):
    def __init__(self, retry_after_s: int = 5):
        super().__init__("SERVER_BUSY")
        self.retry_after_s = max(1, int(retry_after_s))


class PowRequired(Exception):
    def __init__(self, challenge: str, difficulty: int):
        super().__init__("POW_REQUIRED")
        self.challenge = challenge
        self.difficulty = difficulty


@dataclass
class ConsumeReceipt:
    """Tracks keys + members consumed for a single operation so Phase D can refund cleanly."""

    entries: list[tuple[str, str]]


@dataclass
class TrialStatus:
    tid: str
    chats_remaining: int
    images_remaining: int
    chat_limit: int
    image_limit: int
    reset_in_seconds: int

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


class MemoryBackend:
    """Dev-only in-memory quota & token-bucket store (R9).

    - Atomic under asyncio.Lock.
    - Prunes expired keys only; never silently evicts live quotas.
    - When full of live keys, fails CLOSED with ServerBusy for new keys.
    """

    def __init__(self, *, max_keys: int = 50000) -> None:
        self.max_keys = max(1, int(max_keys))
        self._data: OrderedDict[str, tuple[int, list[tuple[float, str]]]] = OrderedDict()
        self._buckets: OrderedDict[str, tuple[float, float, float]] = OrderedDict()  # key -> (tokens, ts, ttl)
        self._markers: OrderedDict[str, float] = OrderedDict()  # key -> expiry_ts
        self._lock = asyncio.Lock()

    def _prune_expired_locked(self, now: float) -> int:
        removed = 0
        for k in list(self._data.keys()):
            win, hits = self._data[k]
            cutoff = now - win
            live = [item for item in hits if item[0] > cutoff]
            if live:
                self._data[k] = (win, live)
            else:
                self._data.pop(k, None)
                removed += 1
        for k in list(self._buckets.keys()):
            _, ts, ttl = self._buckets[k]
            if now - ts > ttl:
                self._buckets.pop(k, None)
                removed += 1
        for k in list(self._markers.keys()):
            if self._markers[k] <= now:
                self._markers.pop(k, None)
                removed += 1
        return removed

    def _total_live_keys_locked(self) -> int:
        return len(self._data) + len(self._buckets) + len(self._markers)

    def _ensure_capacity_for_new_key_locked(self, now: float) -> None:
        if self._total_live_keys_locked() < self.max_keys:
            return
        self._prune_expired_locked(now)
        if self._total_live_keys_locked() >= self.max_keys:
            logger.warning(
                "memory_store_cap_reached max_keys=%d live_keys=%d action=fail_closed",
                self.max_keys,
                self._total_live_keys_locked(),
            )
            raise ServerBusy(retry_after_s=5)

    async def consume(
        self,
        key: str,
        limit: int,
        now: float,
        consume: bool,
        *,
        window: int = WINDOW_SECONDS,
        member: str | None = None,
    ) -> tuple[bool, int, int]:
        async with self._lock:
            cutoff = now - window
            existing = self._data.get(key)
            hits = [item for item in existing[1] if item[0] > cutoff] if existing else []
            if existing is not None and not hits:
                self._data.pop(key, None)
                existing = None

            allowed = len(hits) < limit
            if allowed and consume:
                if existing is None:
                    self._ensure_capacity_for_new_key_locked(now)
                m = member or f"{now}:{uuid.uuid4().hex[:8]}"
                hits.append((now, m))
                self._data[key] = (window, hits)
                self._data.move_to_end(key)
            elif hits:
                self._data[key] = (window, hits)
                self._data.move_to_end(key)

            reset = int(hits[0][0] + window - now) + 1 if hits else 0
            return allowed, max(limit - len(hits), 0), reset

    async def refund(self, key: str, member: str) -> bool:
        async with self._lock:
            existing = self._data.get(key)
            if not existing:
                return False
            win, hits = existing
            new_hits = [item for item in hits if item[1] != member]
            if len(new_hits) == len(hits):
                return False
            if new_hits:
                self._data[key] = (win, new_hits)
            else:
                self._data.pop(key, None)
            return True

    async def token_bucket(
        self,
        key: str,
        capacity: float,
        refill_per_sec: float,
        now: float,
        cost: float = 1.0,
    ) -> tuple[bool, int]:
        async with self._lock:
            ttl = max(60.0, math.ceil(capacity / max(refill_per_sec, 1e-6)) * 2.0)
            entry = self._buckets.get(key)
            if entry is None:
                self._ensure_capacity_for_new_key_locked(now)
                tokens = float(capacity)
                last_ts = now
            else:
                tokens, last_ts, _ = entry
                elapsed = max(0.0, now - last_ts)
                tokens = min(float(capacity), tokens + elapsed * refill_per_sec)

            if tokens >= cost:
                tokens -= cost
                self._buckets[key] = (tokens, now, ttl)
                self._buckets.move_to_end(key)
                return True, 0

            needed = cost - tokens
            retry_after = max(1, math.ceil(needed / max(refill_per_sec, 1e-6)))
            self._buckets[key] = (tokens, now, ttl)
            self._buckets.move_to_end(key)
            return False, retry_after

    async def set_marker(self, key: str, ttl_seconds: int, now: float) -> None:
        async with self._lock:
            if key not in self._markers:
                self._ensure_capacity_for_new_key_locked(now)
            self._markers[key] = now + ttl_seconds
            self._markers.move_to_end(key)

    async def has_marker(self, key: str, now: float) -> bool:
        async with self._lock:
            exp = self._markers.get(key)
            if exp is None:
                return False
            if exp <= now:
                self._markers.pop(key, None)
                return False
            return True

    async def ping(self) -> bool:
        return True

    @property
    def live_key_count(self) -> int:
        return len(self._data) + len(self._buckets) + len(self._markers)


_CONSUME_LUA = """
local key=KEYS[1]
local now=tonumber(ARGV[1])
local window=tonumber(ARGV[2])
local limit=tonumber(ARGV[3])
local consume=tonumber(ARGV[4])
local member=ARGV[5]
redis.call('ZREMRANGEBYSCORE',key,0,now-window)
local n=redis.call('ZCARD',key)
local allowed=0
if n<limit then
  allowed=1
  if consume==1 then
    redis.call('ZADD',key,now,member)
    n=n+1
    redis.call('EXPIRE',key,window+60)
  end
end
local reset=0
if n>0 then
  local first=redis.call('ZRANGE',key,0,0,'WITHSCORES')
  reset=math.floor(tonumber(first[2])+window-now)+1
end
return {allowed,n,reset}
"""

_TOKEN_BUCKET_LUA = """
local key=KEYS[1]
local capacity=tonumber(ARGV[1])
local refill=tonumber(ARGV[2])
local now=tonumber(ARGV[3])
local cost=tonumber(ARGV[4])
local ttl=tonumber(ARGV[5])
local data=redis.call('HMGET',key,'tokens','ts')
local tokens=tonumber(data[1])
local last_ts=tonumber(data[2])
if tokens==nil or last_ts==nil then
  tokens=capacity
  last_ts=now
else
  local elapsed=math.max(0,now-last_ts)
  tokens=math.min(capacity,tokens+elapsed*refill)
end
local allowed=0
local retry_after=0
if tokens>=cost then
  tokens=tokens-cost
  allowed=1
else
  local needed=cost-tokens
  retry_after=math.max(1,math.ceil(needed/math.max(refill,0.000001)))
end
redis.call('HSET',key,'tokens',tostring(tokens),'ts',tostring(now))
redis.call('EXPIRE',key,ttl)
return {allowed,retry_after}
"""


class RedisBackend:
    """Production Redis quota & token-bucket store with atomic Lua and failure mode (R9)."""

    def __init__(
        self,
        url: str | None = None,
        *,
        client: Any | None = None,
        failure_mode: RedisFailureMode = "FAIL_CLOSED",
        socket_timeout: float = 2.0,
        socket_connect_timeout: float = 2.0,
        max_connections: int = 50,
    ) -> None:
        self.failure_mode: RedisFailureMode = failure_mode
        if client is not None:
            self._r = client
        else:
            if not url:
                raise ValueError("RedisBackend requires url or client")
            import redis.asyncio as aioredis

            self._r = aioredis.from_url(
                url,
                decode_responses=True,
                socket_timeout=socket_timeout,
                socket_connect_timeout=socket_connect_timeout,
                max_connections=max_connections,
                health_check_interval=30,
            )
        self._consume_script = self._r.register_script(_CONSUME_LUA)
        self._bucket_script = self._r.register_script(_TOKEN_BUCKET_LUA)

    async def consume(
        self,
        key: str,
        limit: int,
        now: float,
        consume: bool,
        *,
        window: int = WINDOW_SECONDS,
        member: str | None = None,
    ) -> tuple[bool, int, int]:
        m = member or f"{now}:{uuid.uuid4().hex[:8]}"
        try:
            res = await self._consume_script(
                keys=[key],
                args=[now, window, limit, 1 if consume else 0, m],
            )
            allowed, n, reset = int(res[0]), int(res[1]), int(res[2])
            return bool(allowed), max(limit - n, 0), reset
        except Exception as exc:
            logger.error("redis_consume_error failure_mode=%s err=%s", self.failure_mode, type(exc).__name__)
            if self.failure_mode == "FAIL_OPEN":
                return True, limit, 0
            raise ServerBusy(retry_after_s=5) from exc

    async def refund(self, key: str, member: str) -> bool:
        try:
            removed = await self._r.zrem(key, member)
            return bool(removed)
        except Exception as exc:
            logger.error("redis_refund_error err=%s", type(exc).__name__)
            return False

    async def token_bucket(
        self,
        key: str,
        capacity: float,
        refill_per_sec: float,
        now: float,
        cost: float = 1.0,
    ) -> tuple[bool, int]:
        ttl = max(60, math.ceil(capacity / max(refill_per_sec, 1e-6)) * 2)
        try:
            res = await self._bucket_script(
                keys=[key],
                args=[capacity, refill_per_sec, now, cost, ttl],
            )
            return bool(int(res[0])), int(res[1])
        except Exception as exc:
            logger.error("redis_bucket_error failure_mode=%s err=%s", self.failure_mode, type(exc).__name__)
            if self.failure_mode == "FAIL_OPEN":
                return True, 0
            raise ServerBusy(retry_after_s=5) from exc

    async def set_marker(self, key: str, ttl_seconds: int, now: float) -> None:
        try:
            await self._r.set(key, "1", ex=max(1, int(ttl_seconds)))
        except Exception as exc:
            logger.error("redis_marker_set_error err=%s", type(exc).__name__)
            if self.failure_mode != "FAIL_OPEN":
                raise ServerBusy(retry_after_s=5) from exc

    async def has_marker(self, key: str, now: float) -> bool:
        try:
            return bool(await self._r.exists(key))
        except Exception as exc:
            logger.error("redis_marker_get_error err=%s", type(exc).__name__)
            if self.failure_mode == "FAIL_OPEN":
                return True
            raise ServerBusy(retry_after_s=5) from exc

    async def ping(self) -> bool:
        try:
            return bool(await self._r.ping())
        except Exception:
            return False


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _leading_zero_bits(digest: bytes) -> int:
    bits = 0
    for byte in digest:
        if byte == 0:
            bits += 8
        else:
            bits += 8 - byte.bit_length()
            break
    return bits


class _AnomalyTracker:
    """Bounded soft-signal tracker for device fingerprint rotation (R3)."""

    def __init__(self, max_entries: int = 10000, threshold: int = 5) -> None:
        self.max_entries = max_entries
        self.threshold = threshold
        self._fp_to_tids: OrderedDict[str, set[str]] = OrderedDict()
        self._tid_to_fps: OrderedDict[str, set[str]] = OrderedDict()

    def record(self, tid: str, fp: str) -> dict[str, int]:
        if not fp:
            return {"tids_for_fp": 0, "fps_for_tid": 0}
        tids = self._fp_to_tids.get(fp)
        if tids is None:
            if len(self._fp_to_tids) >= self.max_entries:
                self._fp_to_tids.popitem(last=False)
            tids = set()
            self._fp_to_tids[fp] = tids
        else:
            self._fp_to_tids.move_to_end(fp)
        tids.add(tid)

        fps = self._tid_to_fps.get(tid)
        if fps is None:
            if len(self._tid_to_fps) >= self.max_entries:
                self._tid_to_fps.popitem(last=False)
            fps = set()
            self._tid_to_fps[tid] = fps
        else:
            self._tid_to_fps.move_to_end(tid)
        fps.add(fp)

        t_count = len(tids)
        f_count = len(fps)
        if t_count > self.threshold or f_count > self.threshold:
            logger.warning(
                "trial_anomaly_detected tid_prefix=%s tids_for_fp=%d fps_for_tid=%d",
                tid[:8],
                t_count,
                f_count,
            )
        return {"tids_for_fp": t_count, "fps_for_tid": f_count}


class TrialManager:
    def __init__(
        self,
        cfg: Settings | None = None,
        *,
        backend: MemoryBackend | RedisBackend | None = None,
    ) -> None:
        self._cfg = cfg if cfg is not None else load_settings()
        secret = self._cfg.trial_secret
        if len(secret) < 16:
            secret = hashlib.sha256(os.urandom(32)).hexdigest()
            logger.warning("TRIAL_SECRET missing/short: using ephemeral secret (cookies reset on restart).")
        self._secret = secret.encode("utf-8")
        prev = self._cfg.trial_secret_previous
        self._previous_secret: bytes | None = prev.encode("utf-8") if prev else None

        self.image_limit = self._cfg.trial_image_limit
        self.chat_limit = self._cfg.trial_chat_limit
        self.subnet_multiplier = self._cfg.trial_subnet_multiplier
        self.global_image_budget_per_day = self._cfg.global_image_budget_per_day
        self.subnet_chat_rpm = self._cfg.subnet_chat_rpm
        self.subnet_trial_rpm = self._cfg.subnet_trial_rpm
        self.pow_difficulty = self._cfg.pow_difficulty

        self.trust_proxy = self._cfg.trust_proxy
        self.trusted_proxy_cidrs = parse_trusted_cidrs(self._cfg.trusted_proxy_cidrs)
        self.trust_cf_connecting_ip = self._cfg.trust_cf_connecting_ip
        self.secure_cookie = self._cfg.cookie_secure
        self.cookie_cross_site = self._cfg.cookie_cross_site

        if backend is not None:
            self.backend: MemoryBackend | RedisBackend = backend
        elif self._cfg.redis_url:
            self.backend = RedisBackend(
                self._cfg.redis_url,
                failure_mode=self._cfg.redis_failure_mode,
            )
        else:
            if self._cfg.web_concurrency > 1:
                logger.warning(
                    "memory_store_multi_worker web_concurrency=%d: in-memory trial store is NOT shared across workers; configure REDIS_URL",
                    self._cfg.web_concurrency,
                )
            self.backend = MemoryBackend(max_keys=self._cfg.memory_store_max_keys)

        self._anomaly = _AnomalyTracker()

    @property
    def secret(self) -> bytes:
        return self._secret

    @property
    def previous_secret(self) -> bytes | None:
        return self._previous_secret

    def _sign_with(self, key: bytes, payload: bytes) -> str:
        return _b64e(hmac.new(key, payload, hashlib.sha256).digest())

    def _sign(self, payload: bytes) -> str:
        return self._sign_with(self._secret, payload)

    def _verify_sig(self, payload: bytes, sig: str) -> bool:
        if hmac.compare_digest(sig, self._sign_with(self._secret, payload)):
            return True
        if self._previous_secret is not None:
            if hmac.compare_digest(sig, self._sign_with(self._previous_secret, payload)):
                return True
        return False

    def make_token(self, tid: str) -> str:
        payload = json.dumps({"tid": tid, "iat": int(time.time())}, separators=(",", ":")).encode()
        return f"{_b64e(payload)}.{self._sign(payload)}"

    def set_cookie(self, response: Response, token: str) -> None:
        max_age = 365 * 86400
        if self.cookie_cross_site:
            # Decision 1 (R15): SameSite=None; Secure; HttpOnly; Partitioned
            header_val = (
                f"{COOKIE_NAME}={token}; Max-Age={max_age}; Path=/; "
                "HttpOnly; Secure; SameSite=None; Partitioned"
            )
            response.raw_headers.append((b"set-cookie", header_val.encode("latin-1")))
        else:
            response.set_cookie(
                COOKIE_NAME,
                token,
                max_age=max_age,
                httponly=True,
                samesite="lax",
                secure=self.secure_cookie,
                path="/",
            )

    def _verify_raw_token(self, raw: str | None) -> Optional[str]:
        if not raw or "." not in raw:
            return None
        try:
            p64, sig = raw.split(".", 1)
            payload = _b64d(p64)
            if not self._verify_sig(payload, sig):
                return None
            data = json.loads(payload)
            tid = data.get("tid")
            return tid if isinstance(tid, str) and 8 <= len(tid) <= 64 else None
        except Exception:
            return None

    def _extract_auth_header_token(self, request: Request) -> Optional[str]:
        auth = request.headers.get("authorization", "").strip()
        if not auth:
            return None
        parts = auth.split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "trial":
            return parts[1].strip()
        return None

    def _read_token_and_tid(self, request: Request) -> tuple[Optional[str], Optional[str]]:
        cookie_raw = request.cookies.get(COOKIE_NAME)
        tid = self._verify_raw_token(cookie_raw)
        if tid is not None and cookie_raw is not None:
            return tid, cookie_raw
        hdr_raw = self._extract_auth_header_token(request)
        tid = self._verify_raw_token(hdr_raw)
        if tid is not None and hdr_raw is not None:
            return tid, hdr_raw
        return None, None

    def _read(self, request: Request) -> Optional[str]:
        tid, _ = self._read_token_and_tid(request)
        return tid

    def _issue(self, response: Response) -> str:
        tid = uuid.uuid4().hex
        token = self.make_token(tid)
        self.set_cookie(response, token)
        return tid

    def read_tid(self, request: Request) -> Optional[str]:
        return self._read(request)

    def ensure_tid(self, request: Request, response: Response) -> str:
        return self._read(request) or self._issue(response)

    def ensure_tid_and_token(self, request: Request, response: Response) -> tuple[str, str]:
        tid, tok = self._read_token_and_tid(request)
        if tid is not None and tok is not None:
            return tid, tok
        tid = uuid.uuid4().hex
        tok = self.make_token(tid)
        self.set_cookie(response, tok)
        return tid, tok

    def client_ip(self, request: Request) -> str:
        return extract_client_ip(
            request,
            trust_proxy=self.trust_proxy,
            trusted_cidrs=self.trusted_proxy_cidrs,
            trust_cf_connecting_ip=self.trust_cf_connecting_ip,
        )

    @staticmethod
    def subnet(ip: str) -> str:
        return subnet_for_ip(ip)

    def identity_for_tid(self, tid: str, request: Request) -> tuple[str, str, str]:
        """Compute (tid, ident_digest, subnet_digest) for an already-resolved tid."""
        net = self.subnet(self.client_ip(request))
        fp = request.headers.get("x-device-fp", "")[:128]
        self._anomaly.record(tid, fp)
        ident_digest = hmac.new(self._secret, f"{tid}:{net}".encode("utf-8"), hashlib.sha256).hexdigest()
        net_digest = hmac.new(self._secret, f"net:{net}".encode("utf-8"), hashlib.sha256).hexdigest()
        return tid, ident_digest, net_digest

    def identity(self, request: Request, response: Response) -> tuple[str, str, str]:
        """Return (tid, ident_digest, subnet_digest).

        R3: Quota identity = HMAC(tid) + subnet. X-Device-FP is a soft signal logged for
        anomaly scoring only and NEVER changes the quota key.
        """
        tid, _ = self.ensure_tid_and_token(request, response)
        return self.identity_for_tid(tid, request)

    # Backwards-compatible alias
    def resolve_identity(self, request: Request, response: Response) -> tuple[str, str, str]:
        return self.identity(request, response)

    async def check_subnet_rate_limit(self, request: Request, endpoint: RateEndpoint) -> None:
        """Cookie-independent per-subnet token-bucket rate limiter (R3)."""
        net = self.subnet(self.client_ip(request))
        net_key = hmac.new(self._secret, f"rl:{endpoint}:{net}".encode("utf-8"), hashlib.sha256).hexdigest()
        rpm = self.subnet_chat_rpm if endpoint == "chat" else self.subnet_trial_rpm
        if rpm <= 0:
            return
        capacity = float(rpm)
        refill_per_sec = capacity / 60.0
        allowed, retry_after = await self.backend.token_bucket(
            f"rl:{endpoint}:{net_key}",
            capacity,
            refill_per_sec,
            time.time(),
            1.0,
        )
        if not allowed:
            raise RateLimited(retry_after, scope=f"subnet:{endpoint}")

    # R3: Optional Proof-of-Work challenge hook
    def issue_pow_challenge(self, tid: str) -> dict[str, Any] | None:
        if self.pow_difficulty <= 0:
            return None
        nonce = uuid.uuid4().hex
        exp = int(time.time()) + POW_CHALLENGE_TTL_SECONDS
        body = f"{tid}:{nonce}:{exp}:{self.pow_difficulty}".encode("utf-8")
        sig = self._sign(body)
        challenge = f"{nonce}.{exp}.{self.pow_difficulty}.{sig}"
        return {
            "challenge": challenge,
            "difficulty": self.pow_difficulty,
            "expires_in": POW_CHALLENGE_TTL_SECONDS,
        }

    def verify_pow_solution(self, tid: str, challenge: str | None, solution: str | None) -> bool:
        if self.pow_difficulty <= 0:
            return True
        if not challenge or solution is None or not str(solution).strip():
            return False
        parts = challenge.split(".")
        if len(parts) != 4:
            return False
        nonce, exp_s, diff_s, sig = parts
        try:
            exp = int(exp_s)
            diff = int(diff_s)
        except ValueError:
            return False
        if exp < int(time.time()) or diff < self.pow_difficulty:
            return False
        body = f"{tid}:{nonce}:{exp}:{diff}".encode("utf-8")
        if not self._verify_sig(body, sig):
            return False
        digest = hashlib.sha256(f"{challenge}:{solution}".encode("utf-8")).digest()
        return _leading_zero_bits(digest) >= diff

    async def require_pow_if_needed(
        self,
        tid: str,
        challenge: str | None,
        solution: str | None,
    ) -> None:
        if self.pow_difficulty <= 0:
            return
        marker_key = f"trial:pow_ok:{tid}"
        now = time.time()
        if await self.backend.has_marker(marker_key, now):
            return
        if not self.verify_pow_solution(tid, challenge, solution):
            issued = self.issue_pow_challenge(tid)
            assert issued is not None
            raise PowRequired(issued["challenge"], issued["difficulty"])
        await self.backend.set_marker(marker_key, WINDOW_SECONDS, now)

    @staticmethod
    def _utc_day_key(now: float) -> str:
        return datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y%m%d")

    async def _status(
        self,
        ident: str,
        net: str,
        consume: Optional[CostType],
    ) -> tuple[TrialStatus, ConsumeReceipt]:
        now = time.time()
        res: dict[str, tuple[int, int]] = {}
        receipt = ConsumeReceipt(entries=[])

        for kind, limit in (("chat", self.chat_limit), ("image", self.image_limit)):
            do = consume == kind
            ident_key = f"trial:{kind}:{ident}"
            ident_member = f"{now}:{uuid.uuid4().hex[:8]}"
            ok, rem, reset = await self.backend.consume(
                ident_key,
                limit,
                now,
                do,
                member=ident_member,
            )
            if not ok and do:
                raise TrialExhausted(reset, kind)
            if do:
                receipt.entries.append((ident_key, ident_member))
                net_key = f"trial:net:{kind}:{net}"
                net_member = f"{now}:{uuid.uuid4().hex[:8]}"
                sok, srem, sreset = await self.backend.consume(
                    net_key,
                    limit * self.subnet_multiplier,
                    now,
                    True,
                    member=net_member,
                )
                if not sok:
                    await self.refund(receipt)
                    raise TrialExhausted(sreset, kind)
                receipt.entries.append((net_key, net_member))
                rem = min(rem, srem)

                if kind == "image" and self.global_image_budget_per_day > 0:
                    gkey = f"trial:global:image:{self._utc_day_key(now)}"
                    gmember = f"{now}:{uuid.uuid4().hex[:8]}"
                    gok, _, greset = await self.backend.consume(
                        gkey,
                        self.global_image_budget_per_day,
                        now,
                        True,
                        member=gmember,
                    )
                    if not gok:
                        await self.refund(receipt)
                        raise CapacityReached(greset)
                    receipt.entries.append((gkey, gmember))
            res[kind] = (rem, reset)

        st = TrialStatus(
            "",
            res["chat"][0],
            res["image"][0],
            self.chat_limit,
            self.image_limit,
            max(res["chat"][1], res["image"][1]),
        )
        return st, receipt

    async def refund(self, receipt: ConsumeReceipt | None) -> int:
        """Refund previously consumed quota entries (ready for Phase D)."""
        if receipt is None:
            return 0
        refunded = 0
        for key, member in receipt.entries:
            if await self.backend.refund(key, member):
                refunded += 1
        receipt.entries.clear()
        return refunded

    async def consume_for_identity(
        self,
        tid: str,
        ident: str,
        net: str,
        cost_type: CostType,
    ) -> tuple[TrialStatus, ConsumeReceipt]:
        st, receipt = await self._status(ident, net, cost_type)
        st.tid = tid[:8]
        return st, receipt

    async def verify_and_consume_with_receipt(
        self,
        request: Request,
        response: Response,
        cost_type: CostType,
    ) -> tuple[TrialStatus, ConsumeReceipt]:
        tid, ident, net = self.identity(request, response)
        st, receipt = await self._status(ident, net, cost_type)
        st.tid = tid[:8]
        return st, receipt

    async def verify_and_consume(self, request: Request, response: Response, cost_type: CostType) -> TrialStatus:
        st, _ = await self.verify_and_consume_with_receipt(request, response, cost_type)
        return st

    # Backwards-compatible alias
    async def check_and_consume(self, request: Request, response: Response, cost_type: CostType) -> TrialStatus:
        return await self.verify_and_consume(request, response, cost_type)

    async def peek_for_tid(self, tid: str, request: Request) -> TrialStatus:
        _, ident, net = self.identity_for_tid(tid, request)
        st, _ = await self._status(ident, net, None)
        st.tid = tid[:8]
        return st

    async def peek(self, request: Request, response: Response) -> TrialStatus:
        tid, ident, net = self.identity(request, response)
        st, _ = await self._status(ident, net, None)
        st.tid = tid[:8]
        return st

    # Backwards-compatible alias
    async def status(self, request: Request, response: Response) -> TrialStatus:
        return await self.peek(request, response)
