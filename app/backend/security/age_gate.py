import base64
import hashlib
import hmac
import json
import time
from abc import ABC, abstractmethod
from typing import Any

from fastapi import Request, Response

AGE_COOKIE_NAME = "grok_age_ok"
AGE_HEADER_NAME = "x-age-token"
AGE_TTL_SECONDS = 30 * 24 * 60 * 60


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class AgeVerificationProvider(ABC):
    """Adapter interface for age verification.

    [LEGAL-REVIEW] A click-through confirmation is self-attestation only and does NOT
    constitute legally verified age assurance in jurisdictions requiring third-party
    age verification. Implement this interface to plug in a compliant provider when
    AGE_VERIFICATION_PROVIDER is configured.
    """

    provider_name: str = "none"

    @abstractmethod
    async def verify(self, request: Request, payload: dict[str, Any]) -> tuple[bool, str]:
        """Return (verified, reason_code)."""


class ClickThroughAgeProvider(AgeVerificationProvider):
    """Default self-attestation provider (AGE_VERIFICATION_PROVIDER=none).

    [LEGAL-REVIEW] Self-attestation click-through only; not third-party age verification.
    """

    provider_name: str = "none"

    async def verify(self, request: Request, payload: dict[str, Any]) -> tuple[bool, str]:
        if payload.get("website"):
            return False, "BAD_REQUEST"
        if payload.get("confirm18") is not True:
            return False, "AGE_REQUIRED"
        return True, "ok"


def get_age_verification_provider(name: str) -> AgeVerificationProvider:
    normalized = (name or "none").strip().lower()
    if normalized in ("none", "clickthrough", "self_attestation", ""):
        return ClickThroughAgeProvider()
    raise ValueError(
        f"Unsupported AGE_VERIFICATION_PROVIDER={name!r}. "
        "Only 'none' (self-attestation click-through) is built in; register a custom "
        "AgeVerificationProvider adapter before enabling a third-party provider."
    )


class AgeGate:
    """Issues and verifies HMAC-SHA256 signed age_ok tokens bound to a trial ID (tid)."""

    def __init__(
        self,
        secret: bytes,
        ttl_seconds: int = AGE_TTL_SECONDS,
        previous_secret: bytes | None = None,
    ) -> None:
        if not secret:
            raise ValueError("AgeGate requires a non-empty signing secret")
        self._secret = secret
        self._previous_secret = previous_secret if previous_secret else None
        self.ttl_seconds = ttl_seconds

    def _sign(self, payload: bytes, key: bytes | None = None) -> str:
        return _b64e(hmac.new(key or self._secret, payload, hashlib.sha256).digest())

    def issue_token(self, tid: str, now: float | None = None) -> str:
        if not tid or not isinstance(tid, str):
            raise ValueError("tid must be a non-empty string")
        ts = time.time() if now is None else now
        body = json.dumps(
            {"tid": tid, "iat": int(ts), "exp": int(ts) + self.ttl_seconds, "v": 1},
            separators=(",", ":"),
        ).encode("utf-8")
        return f"{_b64e(body)}.{self._sign(body)}"

    def verify_token(self, token: str | None, expected_tid: str, now: float | None = None) -> bool:
        if not token or not expected_tid or "." not in token:
            return False
        parts = token.split(".", 1)
        if len(parts) != 2 or not parts[0] or not parts[1]:
            return False
        p64, sig = parts
        try:
            payload = _b64d(p64)
            sig_ok = hmac.compare_digest(sig, self._sign(payload, self._secret))
            if not sig_ok and self._previous_secret is not None:
                sig_ok = hmac.compare_digest(sig, self._sign(payload, self._previous_secret))
            if not sig_ok:
                return False
            data = json.loads(payload.decode("utf-8"))
        except Exception:
            return False
        if not isinstance(data, dict):
            return False
        if data.get("v") != 1:
            return False
        if data.get("tid") != expected_tid:
            return False
        exp = data.get("exp")
        ts = time.time() if now is None else now
        if not isinstance(exp, (int, float)) or exp <= ts:
            return False
        return True

    def extract_token(self, request: Request) -> str | None:
        header_val = request.headers.get(AGE_HEADER_NAME)
        if header_val and header_val.strip():
            return header_val.strip()
        cookie_val = request.cookies.get(AGE_COOKIE_NAME)
        if cookie_val and cookie_val.strip():
            return cookie_val.strip()
        return None

    def is_verified(self, request: Request, expected_tid: str, now: float | None = None) -> bool:
        token = self.extract_token(request)
        return self.verify_token(token, expected_tid, now=now)

    def set_cookie(
        self,
        response: Response,
        token: str,
        *,
        secure: bool,
        cross_site: bool = False,
    ) -> None:
        if cross_site:
            header_val = (
                f"{AGE_COOKIE_NAME}={token}; Max-Age={self.ttl_seconds}; Path=/; "
                "HttpOnly; Secure; SameSite=None; Partitioned"
            )
            response.raw_headers.append((b"set-cookie", header_val.encode("latin-1")))
        else:
            response.set_cookie(
                AGE_COOKIE_NAME,
                token,
                max_age=self.ttl_seconds,
                httponly=True,
                samesite="lax",
                secure=secure,
                path="/",
            )
