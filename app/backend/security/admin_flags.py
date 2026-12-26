"""Live admin kill switches guarded by ADMIN_TOKEN, CIDR allow-list, and per-IP rate limit."""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import time
from collections import deque
from dataclasses import asdict, dataclass
from typing import Any

from fastapi import Request

from backend.config import Settings
from backend.security.proxy import extract_client_ip, parse_trusted_cidrs

logger = logging.getLogger("backend.security.admin_flags")

_REDIS_KEY = "admin:flags"


@dataclass
class AdminFlagsState:
    images_disabled: bool = False
    unfiltered_disabled: bool = False
    maintenance_mode: bool = False

    def to_dict(self) -> dict[str, bool]:
        return asdict(self)


def _ip_in_cidrs(ip_str: str, cidrs: tuple[str, ...]) -> bool:
    if not ip_str:
        return False
    cleaned = ip_str.split("%", 1)[0].strip()
    try:
        addr = ipaddress.ip_address(cleaned)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
    except ValueError:
        return False
    for raw in cidrs:
        try:
            net = ipaddress.ip_network(raw, strict=False)
            if addr.version == net.version and addr in net:
                return True
        except ValueError:
            continue
    return False


class AdminFlagsStore:
    """Stores live kill-switch flags in Redis (when configured) or memory, plus admin auth & rate limiting."""

    def __init__(self, cfg: Settings, *, redis_client: Any = None) -> None:
        self.settings = cfg
        self._redis = redis_client
        self._flags = AdminFlagsState()
        self._lock = asyncio.Lock()
        self._rate_hits: dict[str, deque[float]] = {}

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
                logger.warning("admin_flags_redis_init_failed err=%s", exc)
                self._redis = None

    def check_rate_limit(self, ip: str, rpm: int | None = None, *, now: float | None = None) -> tuple[bool, int]:
        limit = max(1, int(rpm if rpm is not None else self.settings.admin_rpm))
        ts = time.monotonic() if now is None else now
        window = 60.0
        q = self._rate_hits.setdefault(ip, deque())
        while q and (ts - q[0]) >= window:
            q.popleft()
        if len(q) >= limit:
            retry_after = max(1, int(window - (ts - q[0])) + 1)
            return False, retry_after
        q.append(ts)
        return True, 0

    def authorize_request(self, request: Request, cfg: Settings | None = None) -> tuple[bool, int, str, int]:
        """Validate ADMIN_TOKEN (constant-time), IP allow-list, and per-IP rate limit.

        Returns (allowed, http_status, error_code, retry_after_s).
        """
        active = cfg or self.settings
        expected = (active.admin_token or "").strip()
        if not expected:
            return False, 403, "FORBIDDEN", 0

        client_ip = extract_client_ip(
            request,
            trust_proxy=active.trust_proxy,
            trusted_cidrs=parse_trusted_cidrs(active.trusted_proxy_cidrs),
            trust_cf_connecting_ip=active.trust_cf_connecting_ip,
        )
        if not _ip_in_cidrs(client_ip, active.admin_allowed_cidrs):
            return False, 403, "FORBIDDEN", 0

        ok_rate, retry_after = self.check_rate_limit(client_ip, rpm=active.admin_rpm)
        if not ok_rate:
            return False, 429, "RATE_LIMITED", retry_after

        auth = (request.headers.get("authorization") or "").strip()
        provided = ""
        if auth.lower().startswith("bearer "):
            provided = auth[7:].strip()
        if not provided:
            provided = (request.headers.get("x-admin-token") or "").strip()

        if not provided or not hmac.compare_digest(provided, expected):
            return False, 403, "FORBIDDEN", 0

        return True, 200, "OK", 0

    async def get_flags(self) -> AdminFlagsState:
        if self._redis is not None:
            try:
                raw = await self._redis.get(_REDIS_KEY)
                if raw:
                    data = json.loads(raw)
                    return AdminFlagsState(
                        images_disabled=bool(data.get("images_disabled", False)),
                        unfiltered_disabled=bool(data.get("unfiltered_disabled", False)),
                        maintenance_mode=bool(data.get("maintenance_mode", False)),
                    )
            except Exception as exc:
                logger.warning("admin_flags_redis_get_failed err=%s", exc)
        return AdminFlagsState(
            images_disabled=self._flags.images_disabled,
            unfiltered_disabled=self._flags.unfiltered_disabled,
            maintenance_mode=self._flags.maintenance_mode,
        )

    async def update_flags(self, patch: dict[str, Any]) -> AdminFlagsState:
        async with self._lock:
            current = await self.get_flags()
            if "images_disabled" in patch and patch["images_disabled"] is not None:
                current.images_disabled = bool(patch["images_disabled"])
            if "unfiltered_disabled" in patch and patch["unfiltered_disabled"] is not None:
                current.unfiltered_disabled = bool(patch["unfiltered_disabled"])
            if "maintenance_mode" in patch and patch["maintenance_mode"] is not None:
                current.maintenance_mode = bool(patch["maintenance_mode"])
            self._flags = current
            if self._redis is not None:
                try:
                    await self._redis.set(_REDIS_KEY, json.dumps(current.to_dict()))
                except Exception as exc:
                    logger.warning("admin_flags_redis_set_failed err=%s", exc)
            return current

    def reset(self) -> None:
        self._flags = AdminFlagsState()
        self._rate_hits.clear()
