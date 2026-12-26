"""R14: Pure ASGI security headers middleware for FastAPI."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from backend.config import Settings

API_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
HSTS_VALUE = "max-age=63072000; includeSubDomains; preload"


class SecurityHeadersMiddleware:
    """Attach baseline security headers, strict API CSP, CORP, Cache-Control, and prod-only HSTS."""

    def __init__(self, app: Any, get_settings: Callable[[], Settings]) -> None:
        self.app = app
        self._get_settings = get_settings

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path") or ""
        cfg = self._get_settings()

        async def send_with_headers(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                raw_headers: list[tuple[bytes, bytes]] = list(message.get("headers") or [])
                existing = {k.lower() for k, _ in raw_headers}

                def _set(name: str, value: str) -> None:
                    low = name.lower().encode("latin-1")
                    if low not in existing:
                        raw_headers.append((low, value.encode("latin-1")))
                        existing.add(low)

                _set("x-content-type-options", "nosniff")
                _set("x-frame-options", "DENY")
                _set("referrer-policy", "strict-origin-when-cross-origin")
                _set("permissions-policy", "camera=(), microphone=(), geolocation=()")
                _set("cross-origin-opener-policy", "same-origin")
                _set("content-security-policy", API_CSP)

                is_image = path.startswith("/api/image/")
                if is_image and cfg.cookie_cross_site:
                    _set("cross-origin-resource-policy", "cross-origin")
                else:
                    _set("cross-origin-resource-policy", "same-site")

                if is_image:
                    _set("cache-control", "private, no-store")
                elif path.startswith("/api/"):
                    _set("cache-control", "no-store")

                if cfg.env == "production":
                    _set("strict-transport-security", HSTS_VALUE)

                message = {**message, "headers": raw_headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)
