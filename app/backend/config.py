import ipaddress
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlparse

EnvMode = Literal["development", "production"]
RedisFailureMode = Literal["FAIL_CLOSED", "FAIL_OPEN"]
ImageDeliveryMode = Literal["inline", "url"]

_DEFAULT_DEV_ORIGINS = ("http://localhost:3000",)
_DEFAULT_TRUSTED_PROXY_CIDRS = ("172.16.0.0/12", "127.0.0.1/32", "::1/128")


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


def _parse_cidrs(raw: str | None) -> tuple[str, ...]:
    if raw is None or not raw.strip():
        return _DEFAULT_TRUSTED_PROXY_CIDRS
    out: list[str] = []
    for part in raw.split(","):
        tok = part.strip()
        if not tok:
            continue
        try:
            net = ipaddress.ip_network(tok, strict=False)
        except ValueError as exc:
            raise ValueError(f"TRUSTED_PROXY_CIDRS contains invalid CIDR {tok!r}") from exc
        out.append(str(net))
    return tuple(out) if out else _DEFAULT_TRUSTED_PROXY_CIDRS


def is_loopback_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").strip().lower()
    except Exception:
        return False
    if not host:
        return False
    if host in ("localhost", "localhost.localdomain"):
        return True
    try:
        addr = ipaddress.ip_address(host)
        return addr.is_loopback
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
    trial_secret_previous: str
    trial_image_limit: int
    trial_chat_limit: int
    trial_subnet_multiplier: int
    global_image_budget_per_day: int
    subnet_chat_rpm: int
    subnet_trial_rpm: int
    pow_difficulty: int
    trust_proxy: bool
    trusted_proxy_cidrs: tuple[str, ...]
    trust_cf_connecting_ip: bool
    cookie_secure: bool
    cookie_cross_site: bool
    redis_url: str
    redis_failure_mode: RedisFailureMode
    memory_store_max_keys: int
    web_concurrency: int
    max_body_bytes: int
    body_read_timeout_s: float
    request_deadline_s: float
    max_concurrent_images: int
    max_image_queue_size: int
    sse_heartbeat_s: float
    max_image_bytes: int
    image_delivery: ImageDeliveryMode
    image_url_ttl_s: int
    image_store_max_bytes: int
    frontend_origins: tuple[str, ...]
    moderation_model: str
    age_verification_provider: str
    crisis_resources_json: str
    log_prompts: bool
    log_level: str = "INFO"
    log_retention_days: int = 30
    metrics_token: str = ""
    admin_token: str = ""
    admin_allowed_cidrs: tuple[str, ...] = ("127.0.0.1/32", "::1/128")
    admin_rpm: int = 30
    idempotency_ttl_s: int = 300
    cb_failure_threshold: int = 3
    cb_recovery_timeout_s: float = 30.0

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
            "trial_secret_previous": _redact_secret(self.trial_secret_previous),
            "trial_image_limit": self.trial_image_limit,
            "trial_chat_limit": self.trial_chat_limit,
            "trial_subnet_multiplier": self.trial_subnet_multiplier,
            "global_image_budget_per_day": self.global_image_budget_per_day,
            "subnet_chat_rpm": self.subnet_chat_rpm,
            "subnet_trial_rpm": self.subnet_trial_rpm,
            "pow_difficulty": self.pow_difficulty,
            "trust_proxy": self.trust_proxy,
            "trusted_proxy_cidrs": list(self.trusted_proxy_cidrs),
            "trust_cf_connecting_ip": self.trust_cf_connecting_ip,
            "cookie_secure": self.cookie_secure,
            "cookie_cross_site": self.cookie_cross_site,
            "redis_url": _redact_url(self.redis_url),
            "redis_failure_mode": self.redis_failure_mode,
            "memory_store_max_keys": self.memory_store_max_keys,
            "web_concurrency": self.web_concurrency,
            "max_body_bytes": self.max_body_bytes,
            "request_deadline_s": self.request_deadline_s,
            "max_concurrent_images": self.max_concurrent_images,
            "max_image_queue_size": self.max_image_queue_size,
            "sse_heartbeat_s": self.sse_heartbeat_s,
            "max_image_bytes": self.max_image_bytes,
            "image_delivery": self.image_delivery,
            "image_url_ttl_s": self.image_url_ttl_s,
            "image_store_max_bytes": self.image_store_max_bytes,
            "frontend_origins": list(self.frontend_origins),
            "moderation_stage2": "enabled" if self.moderation_model else "disabled",
            "age_verification_provider": self.age_verification_provider,
            "log_prompts": self.log_prompts,
            "log_level": self.log_level,
            "log_retention_days": self.log_retention_days,
            "metrics_token": _redact_secret(self.metrics_token),
            "admin_token": _redact_secret(self.admin_token),
            "admin_allowed_cidrs": list(self.admin_allowed_cidrs),
            "admin_rpm": self.admin_rpm,
            "idempotency_ttl_s": self.idempotency_ttl_s,
            "cb_failure_threshold": self.cb_failure_threshold,
            "cb_recovery_timeout_s": self.cb_recovery_timeout_s,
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
        raw_origins = [o.strip().rstrip("/") for o in raw_origins_str.split(",") if o.strip()]

    trial_secret = (src.get("TRIAL_SECRET") or "").strip()
    trial_secret_previous = (src.get("TRIAL_SECRET_PREVIOUS") or "").strip()
    redis_url = (src.get("REDIS_URL") or "").strip()
    raw_failure_mode = (src.get("REDIS_FAILURE_MODE") or "FAIL_CLOSED").strip().upper()
    if raw_failure_mode not in ("FAIL_CLOSED", "FAIL_OPEN"):
        raise ValueError(f"REDIS_FAILURE_MODE must be 'FAIL_CLOSED' or 'FAIL_OPEN', got {raw_failure_mode!r}")
    redis_failure_mode: RedisFailureMode = raw_failure_mode  # type: ignore[assignment]

    cookie_secure = _parse_bool(src.get("COOKIE_SECURE"), default=(env_mode == "production"))
    cookie_cross_site = _parse_bool(src.get("COOKIE_CROSS_SITE"), default=False)
    comfy_http_url = (src.get("COMFY_HTTP_URL") or "http://127.0.0.1:8188").strip().rstrip("/")
    comfy_auth_token = (src.get("COMFY_AUTH_TOKEN") or "").strip()
    trusted_proxy_cidrs = _parse_cidrs(src.get("TRUSTED_PROXY_CIDRS"))
    raw_admin_cidrs = src.get("ADMIN_ALLOWED_CIDRS")
    admin_allowed_cidrs = _parse_cidrs(raw_admin_cidrs) if (raw_admin_cidrs and raw_admin_cidrs.strip()) else ("127.0.0.1/32", "::1/128")
    web_concurrency = _parse_int(src.get("WEB_CONCURRENCY"), 1, "WEB_CONCURRENCY")
    pow_difficulty = _parse_int(src.get("POW_DIFFICULTY"), 0, "POW_DIFFICULTY")
    max_image_bytes = _parse_int(src.get("MAX_IMAGE_BYTES"), 12 * 1024 * 1024, "MAX_IMAGE_BYTES")
    if max_image_bytes < 1024:
        raise ValueError("MAX_IMAGE_BYTES must be at least 1024")
    default_delivery = "url" if env_mode == "production" else "inline"
    raw_delivery = (src.get("IMAGE_DELIVERY") or default_delivery).strip().lower()
    if raw_delivery not in ("inline", "url"):
        raise ValueError(f"IMAGE_DELIVERY must be 'inline' or 'url', got {raw_delivery!r}")
    image_delivery: ImageDeliveryMode = raw_delivery  # type: ignore[assignment]
    image_url_ttl_s = _parse_int(src.get("IMAGE_URL_TTL_S"), 300, "IMAGE_URL_TTL_S")
    if image_url_ttl_s < 1:
        raise ValueError("IMAGE_URL_TTL_S must be at least 1")
    image_store_max_bytes = _parse_int(
        src.get("IMAGE_STORE_MAX_BYTES"),
        128 * 1024 * 1024,
        "IMAGE_STORE_MAX_BYTES",
    )
    if image_store_max_bytes < max_image_bytes:
        raise ValueError("IMAGE_STORE_MAX_BYTES must be >= MAX_IMAGE_BYTES")
    if not (0 <= pow_difficulty <= 28):
        raise ValueError("POW_DIFFICULTY must be between 0 and 28")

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
        trial_secret_previous=trial_secret_previous,
        trial_image_limit=_parse_int(src.get("TRIAL_IMAGE_LIMIT"), 5, "TRIAL_IMAGE_LIMIT"),
        trial_chat_limit=_parse_int(src.get("TRIAL_CHAT_LIMIT"), 30, "TRIAL_CHAT_LIMIT"),
        trial_subnet_multiplier=_parse_int(src.get("TRIAL_SUBNET_MULTIPLIER"), 4, "TRIAL_SUBNET_MULTIPLIER"),
        global_image_budget_per_day=_parse_int(src.get("GLOBAL_IMAGE_BUDGET_PER_DAY"), 500, "GLOBAL_IMAGE_BUDGET_PER_DAY"),
        subnet_chat_rpm=_parse_int(src.get("SUBNET_CHAT_RPM"), 60, "SUBNET_CHAT_RPM"),
        subnet_trial_rpm=_parse_int(src.get("SUBNET_TRIAL_RPM"), 120, "SUBNET_TRIAL_RPM"),
        pow_difficulty=pow_difficulty,
        trust_proxy=_parse_bool(src.get("TRUST_PROXY"), default=False),
        trusted_proxy_cidrs=trusted_proxy_cidrs,
        trust_cf_connecting_ip=_parse_bool(src.get("TRUST_CF_CONNECTING_IP"), default=False),
        cookie_secure=cookie_secure,
        cookie_cross_site=cookie_cross_site,
        redis_url=redis_url,
        redis_failure_mode=redis_failure_mode,
        memory_store_max_keys=_parse_int(src.get("MEMORY_STORE_MAX_KEYS"), 50000, "MEMORY_STORE_MAX_KEYS"),
        web_concurrency=web_concurrency,
        max_body_bytes=_parse_int(src.get("MAX_BODY_BYTES"), 65536, "MAX_BODY_BYTES"),
        body_read_timeout_s=_parse_float(src.get("BODY_READ_TIMEOUT_S"), 15.0, "BODY_READ_TIMEOUT_S"),
        request_deadline_s=_parse_float(src.get("REQUEST_DEADLINE_S"), 180.0, "REQUEST_DEADLINE_S"),
        max_concurrent_images=_parse_int(src.get("MAX_CONCURRENT_IMAGES"), 2, "MAX_CONCURRENT_IMAGES"),
        max_image_queue_size=_parse_int(src.get("MAX_IMAGE_QUEUE_SIZE"), 20, "MAX_IMAGE_QUEUE_SIZE"),
        sse_heartbeat_s=_parse_float(src.get("SSE_HEARTBEAT_S"), 15.0, "SSE_HEARTBEAT_S"),
        max_image_bytes=max_image_bytes,
        image_delivery=image_delivery,
        image_url_ttl_s=image_url_ttl_s,
        image_store_max_bytes=image_store_max_bytes,
        frontend_origins=origins,
        moderation_model=(src.get("MODERATION_MODEL") or "").strip(),
        age_verification_provider=(src.get("AGE_VERIFICATION_PROVIDER") or "none").strip().lower(),
        crisis_resources_json=(src.get("CRISIS_RESOURCES_JSON") or "").strip(),
        log_prompts=_parse_bool(src.get("LOG_PROMPTS"), default=False),
        log_level=(src.get("LOG_LEVEL") or "INFO").strip().upper(),
        log_retention_days=max(1, _parse_int(src.get("LOG_RETENTION_DAYS"), 30, "LOG_RETENTION_DAYS")),
        metrics_token=(src.get("METRICS_TOKEN") or "").strip(),
        admin_token=(src.get("ADMIN_TOKEN") or "").strip(),
        admin_allowed_cidrs=admin_allowed_cidrs,
        admin_rpm=max(1, _parse_int(src.get("ADMIN_RPM"), 30, "ADMIN_RPM")),
        idempotency_ttl_s=max(1, _parse_int(src.get("IDEMPOTENCY_TTL_S"), 300, "IDEMPOTENCY_TTL_S")),
        cb_failure_threshold=max(1, _parse_int(src.get("CB_FAILURE_THRESHOLD"), 3, "CB_FAILURE_THRESHOLD")),
        cb_recovery_timeout_s=max(0.1, _parse_float(src.get("CB_RECOVERY_TIMEOUT_S"), 30.0, "CB_RECOVERY_TIMEOUT_S")),
    )


def log_redacted_summary(cfg: Settings, logger: logging.Logger | None = None) -> dict[str, Any]:
    summary = cfg.redacted_summary()
    if logger is not None:
        logger.info("config_loaded %s", summary)
    return summary


settings = load_settings()
