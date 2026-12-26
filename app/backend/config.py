import ipaddress
import logging
import os
from dataclasses import dataclass
from typing import Any, Literal, Mapping
from urllib.parse import urlparse

EnvMode = Literal["development", "production"]

_DEFAULT_DEV_ORIGINS = ("http://localhost:3000",)


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _parse_int(raw: str | None, default: int, name: str) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc


def _parse_float(raw: str | None, default: float, name: str) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be a number") from exc


def is_loopback_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").strip().lower()
    except Exception:
        return False
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _redact_secret(val: str) -> str:
    if not val:
        return "<unset>"
    return f"<redacted:len={len(val)}>"


def _redact_url(url: str) -> str:
    if not url:
        return "<unset>"
    try:
        p = urlparse(url)
        if p.password or p.username:
            host = p.hostname or ""
            port = f":{p.port}" if p.port else ""
            return f"{p.scheme}://<redacted>@{host}{port}{p.path}"
        return url
    except Exception:
        return "<invalid-url>"


@dataclass(frozen=True)
class Settings:
    env: EnvMode
    llm_provider: str
    ollama_base_url: str
    ollama_model: str
    ollama_think: bool
    openrouter_api_key: str
    openrouter_base_url: str
    openrouter_model: str
    openrouter_referer: str
    openrouter_title: str
    openrouter_fallback_to_ollama: bool
    comfy_http_url: str
    comfy_ws_url: str
    comfy_timeout: float
    comfy_auth_token: str
    trial_secret: str
    trial_image_limit: int
    trial_chat_limit: int
    trial_subnet_multiplier: int
    trust_proxy: bool
    cookie_secure: bool
    cookie_cross_site: bool
    redis_url: str
    frontend_origins: tuple[str, ...]
    moderation_model: str
    age_verification_provider: str
    crisis_resources_json: str
    log_prompts: bool

    def redacted_summary(self) -> dict[str, Any]:
        return {
            "env": self.env,
            "llm_provider": self.llm_provider,
            "ollama_base_url": _redact_url(self.ollama_base_url),
            "ollama_model": self.ollama_model,
            "ollama_think": self.ollama_think,
            "openrouter_api_key": _redact_secret(self.openrouter_api_key),
            "openrouter_model": self.openrouter_model,
            "openrouter_fallback_to_ollama": self.openrouter_fallback_to_ollama,
            "comfy_http_url": _redact_url(self.comfy_http_url),
            "comfy_timeout": self.comfy_timeout,
            "comfy_auth_token": _redact_secret(self.comfy_auth_token),
            "trial_secret": _redact_secret(self.trial_secret),
            "trial_image_limit": self.trial_image_limit,
            "trial_chat_limit": self.trial_chat_limit,
            "trial_subnet_multiplier": self.trial_subnet_multiplier,
            "trust_proxy": self.trust_proxy,
            "cookie_secure": self.cookie_secure,
            "cookie_cross_site": self.cookie_cross_site,
            "redis_url": _redact_url(self.redis_url),
            "frontend_origins": list(self.frontend_origins),
            "moderation_stage2": "enabled" if self.moderation_model else "disabled",
            "age_verification_provider": self.age_verification_provider,
            "log_prompts": self.log_prompts,
        }


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    src = os.environ if env is None else env

    raw_env = (src.get("ENV") or "development").strip().lower()
    if raw_env not in ("development", "production"):
        raise ValueError(f"ENV must be 'development' or 'production', got {raw_env!r}")
    env_mode: EnvMode = raw_env  # type: ignore[assignment]

    raw_origins_str = src.get("FRONTEND_ORIGINS")
    if raw_origins_str is None:
        raw_origins = list(_DEFAULT_DEV_ORIGINS) if env_mode == "development" else []
    else:
        raw_origins = [o.strip() for o in raw_origins_str.split(",") if o.strip()]

    trial_secret = (src.get("TRIAL_SECRET") or "").strip()
    redis_url = (src.get("REDIS_URL") or "").strip()
    cookie_secure = _parse_bool(src.get("COOKIE_SECURE"), default=(env_mode == "production"))
    cookie_cross_site = _parse_bool(src.get("COOKIE_CROSS_SITE"), default=False)
    comfy_http_url = (src.get("COMFY_HTTP_URL") or "http://127.0.0.1:8188").strip().rstrip("/")
    comfy_auth_token = (src.get("COMFY_AUTH_TOKEN") or "").strip()

    if env_mode == "production":
        errors: list[str] = []
        if len(trial_secret.encode("utf-8")) < 32:
            errors.append("TRIAL_SECRET must be at least 32 bytes in production")
        if not redis_url:
            errors.append("REDIS_URL must be set in production")
        if not cookie_secure:
            errors.append("COOKIE_SECURE must be true in production")
        if not raw_origins:
            errors.append("FRONTEND_ORIGINS must be set to explicit https:// origins in production")
        else:
            for origin in raw_origins:
                if origin == "*" or "*" in origin:
                    errors.append(f"FRONTEND_ORIGINS must not contain wildcard '*' in production (got {origin!r})")
                else:
                    parsed = urlparse(origin)
                    if parsed.scheme != "https" or not parsed.netloc:
                        errors.append(f"FRONTEND_ORIGINS must use https:// in production (got {origin!r})")
        if not is_loopback_url(comfy_http_url) and not comfy_auth_token:
            errors.append("COMFY_AUTH_TOKEN must be set in production when COMFY_HTTP_URL is not loopback")
        if errors:
            raise ValueError("Unsafe production configuration: " + "; ".join(errors))
        origins = tuple(raw_origins)
    else:
        # In development, strip wildcards so CORS is never '*'; allow http://localhost/127.0.0.1
        cleaned = [o for o in raw_origins if o != "*" and "*" not in o]
        origins = tuple(cleaned) if cleaned else _DEFAULT_DEV_ORIGINS

    return Settings(
        env=env_mode,
        llm_provider=(src.get("LLM_PROVIDER") or "ollama").strip().lower(),
        ollama_base_url=(src.get("OLLAMA_BASE_URL") or "http://localhost:11434").strip().rstrip("/"),
        ollama_model=(src.get("OLLAMA_MODEL") or "mannix/llama3.1-8b-abliterated:tools-q4_k_m").strip(),
        ollama_think=_parse_bool(src.get("OLLAMA_THINK"), default=False),
        openrouter_api_key=(src.get("OPENROUTER_API_KEY") or "").strip(),
        openrouter_base_url=(src.get("OPENROUTER_BASE_URL") or "https://openrouter.ai/api/v1").strip().rstrip("/"),
        openrouter_model=(src.get("OPENROUTER_MODEL") or "openrouter/free").strip(),
        openrouter_referer=(src.get("OPENROUTER_REFERER") or "http://localhost:3000").strip(),
        openrouter_title=(src.get("OPENROUTER_TITLE") or "Grok-Style Open Assistant").strip(),
        openrouter_fallback_to_ollama=_parse_bool(src.get("OPENROUTER_FALLBACK_TO_OLLAMA"), default=True),
        comfy_http_url=comfy_http_url,
        comfy_ws_url=(src.get("COMFY_WS_URL") or "").strip(),
        comfy_timeout=_parse_float(src.get("COMFY_TIMEOUT"), 90.0, "COMFY_TIMEOUT"),
        comfy_auth_token=comfy_auth_token,
        trial_secret=trial_secret,
        trial_image_limit=_parse_int(src.get("TRIAL_IMAGE_LIMIT"), 5, "TRIAL_IMAGE_LIMIT"),
        trial_chat_limit=_parse_int(src.get("TRIAL_CHAT_LIMIT"), 30, "TRIAL_CHAT_LIMIT"),
        trial_subnet_multiplier=_parse_int(src.get("TRIAL_SUBNET_MULTIPLIER"), 4, "TRIAL_SUBNET_MULTIPLIER"),
        trust_proxy=_parse_bool(src.get("TRUST_PROXY"), default=False),
        cookie_secure=cookie_secure,
        cookie_cross_site=cookie_cross_site,
        redis_url=redis_url,
        frontend_origins=origins,
        moderation_model=(src.get("MODERATION_MODEL") or "").strip(),
        age_verification_provider=(src.get("AGE_VERIFICATION_PROVIDER") or "none").strip().lower(),
        crisis_resources_json=(src.get("CRISIS_RESOURCES_JSON") or "").strip(),
        log_prompts=_parse_bool(src.get("LOG_PROMPTS"), default=False),
    )


def log_redacted_summary(cfg: Settings, logger: logging.Logger | None = None) -> dict[str, Any]:
    summary = cfg.redacted_summary()
    if logger is not None:
        logger.info("config_loaded %s", summary)
    return summary


settings = load_settings()
