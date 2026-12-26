import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import time
import uuid
from dataclasses import dataclass
from typing import Literal, Optional

from fastapi import Request, Response

COOKIE_NAME = "grok_trial_sig"
WINDOW_SECONDS = 24 * 60 * 60
CostType = Literal["chat", "image"]


class TrialExhausted(Exception):
    def __init__(self, reset_in_seconds: int, cost_type: str):
        super().__init__("TRIAL_EXHAUSTED")
        self.reset_in_seconds = reset_in_seconds
        self.cost_type = cost_type


@dataclass
class TrialStatus:
    tid: str
    chats_remaining: int
    images_remaining: int
    chat_limit: int
    image_limit: int
    reset_in_seconds: int

    def to_dict(self) -> dict:
        return self.__dict__.copy()


class MemoryBackend:
    def __init__(self) -> None:
        self._data: dict[str, list[float]] = {}
        self._lock = asyncio.Lock()

    async def consume(self, key: str, limit: int, now: float, consume: bool) -> tuple[bool, int, int]:
        async with self._lock:
            cutoff = now - WINDOW_SECONDS
            hits = [t for t in self._data.get(key, []) if t > cutoff]
            allowed = len(hits) < limit
            if allowed and consume:
                hits.append(now)
            if hits:
                self._data[key] = hits
            else:
                self._data.pop(key, None)
            reset = int(hits[0] + WINDOW_SECONDS - now) + 1 if hits else 0
            if len(self._data) > 50000:
                for k in list(self._data)[:10000]:
                    self._data.pop(k, None)
            return allowed, max(limit - len(hits), 0), reset


_LUA = """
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


class RedisBackend:
    def __init__(self, url: str) -> None:
        import redis.asyncio as aioredis
        self._r = aioredis.from_url(url, decode_responses=True)
        self._script = self._r.register_script(_LUA)

    async def consume(self, key: str, limit: int, now: float, consume: bool) -> tuple[bool, int, int]:
        res = await self._script(keys=[key], args=[now, WINDOW_SECONDS, limit, 1 if consume else 0, f"{now}:{uuid.uuid4().hex[:8]}"])
        allowed, n, reset = int(res[0]), int(res[1]), int(res[2])
        return bool(allowed), max(limit - n, 0), reset


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class TrialManager:
    def __init__(self) -> None:
        secret = os.getenv("TRIAL_SECRET", "")
        if len(secret) < 16:
            secret = hashlib.sha256(os.urandom(32)).hexdigest()
            print("[trial] TRIAL_SECRET missing/short: using ephemeral secret (cookies reset on restart).")
        self._secret = secret.encode()
        self.image_limit = int(os.getenv("TRIAL_IMAGE_LIMIT", "5"))
        self.chat_limit = int(os.getenv("TRIAL_CHAT_LIMIT", "30"))
        self.subnet_multiplier = int(os.getenv("TRIAL_SUBNET_MULTIPLIER", "4"))
        self.trust_proxy = os.getenv("TRUST_PROXY", "false").lower() == "true"
        self.secure_cookie = os.getenv("COOKIE_SECURE", "false").lower() == "true"
        redis_url = os.getenv("REDIS_URL", "").strip()
        self.backend = RedisBackend(redis_url) if redis_url else MemoryBackend()

    @property
    def secret(self) -> bytes:
        return self._secret

    def read_tid(self, request: Request) -> Optional[str]:
        return self._read(request)

    def ensure_tid(self, request: Request, response: Response) -> str:
        return self._read(request) or self._issue(response)

    def _sign(self, payload: bytes) -> str:
        return _b64e(hmac.new(self._secret, payload, hashlib.sha256).digest())

    def _issue(self, response: Response) -> str:
        tid = uuid.uuid4().hex
        payload = json.dumps({"tid": tid, "iat": int(time.time())}, separators=(",", ":")).encode()
        value = f"{_b64e(payload)}.{self._sign(payload)}"
        response.set_cookie(COOKIE_NAME, value, max_age=365 * 86400, httponly=True, samesite="lax", secure=self.secure_cookie, path="/")
        return tid

    def _read(self, request: Request) -> Optional[str]:
        raw = request.cookies.get(COOKIE_NAME)
        if not raw or "." not in raw:
            return None
        try:
            p64, sig = raw.split(".", 1)
            payload = _b64d(p64)
            if not hmac.compare_digest(sig, self._sign(payload)):
                return None
            data = json.loads(payload)
            tid = data.get("tid")
            return tid if isinstance(tid, str) and 8 <= len(tid) <= 64 else None
        except Exception:
            return None

    def client_ip(self, request: Request) -> str:
        if self.trust_proxy:
            xff = request.headers.get("x-forwarded-for", "")
            if xff:
                cand = xff.split(",")[0].strip()
                try:
                    ipaddress.ip_address(cand)
                    return cand
                except ValueError:
                    pass
        return request.client.host if request.client else "0.0.0.0"

    @staticmethod
    def subnet(ip: str) -> str:
        try:
            addr = ipaddress.ip_address(ip)
            if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
                addr = addr.ipv4_mapped
            prefix = 24 if addr.version == 4 else 48
            return str(ipaddress.ip_network(f"{addr}/{prefix}", strict=False))
        except ValueError:
            return "unknown"

    def identity(self, request: Request, response: Response) -> tuple[str, str, str]:
        tid = self._read(request) or self._issue(response)
        net = self.subnet(self.client_ip(request))
        fp = request.headers.get("x-device-fp", "")[:128]
        digest = hashlib.sha256(f"{tid}:{net}:{fp}".encode()).hexdigest()
        return tid, digest, hashlib.sha256(net.encode()).hexdigest()

    async def _status(self, ident: str, net: str, consume: Optional[str]) -> TrialStatus:
        now = time.time()
        res = {}
        for kind, limit in (("chat", self.chat_limit), ("image", self.image_limit)):
            do = consume == kind
            ok, rem, reset = await self.backend.consume(f"trial:{kind}:{ident}", limit, now, do)
            if not ok and do:
                raise TrialExhausted(reset, kind)
            if do:
                sok, _, sreset = await self.backend.consume(f"trial:net:{kind}:{net}", limit * self.subnet_multiplier, now, True)
                if not sok:
                    raise TrialExhausted(sreset, kind)
            res[kind] = (rem, reset)
        return TrialStatus("", res["chat"][0], res["image"][0], self.chat_limit, self.image_limit, max(res["chat"][1], res["image"][1]))

    async def verify_and_consume(self, request: Request, response: Response, cost_type: CostType) -> TrialStatus:
        tid, ident, net = self.identity(request, response)
        st = await self._status(ident, net, cost_type)
        st.tid = tid[:8]
        return st

    async def peek(self, request: Request, response: Response) -> TrialStatus:
        tid, ident, net = self.identity(request, response)
        st = await self._status(ident, net, None)
        st.tid = tid[:8]
        return st
