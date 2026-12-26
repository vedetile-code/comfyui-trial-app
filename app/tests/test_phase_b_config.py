import logging
import pytest

from backend.config import is_loopback_url, load_settings, log_redacted_summary


def _valid_prod_env(**overrides: str) -> dict[str, str]:
    base = {
        "ENV": "production",
        "TRIAL_SECRET": "a" * 48,
        "REDIS_URL": "redis://redis:6379/0",
        "COOKIE_SECURE": "true",
        "FRONTEND_ORIGINS": "https://app.example.com",
        "COMFY_HTTP_URL": "http://127.0.0.1:8188",
        "COMFY_AUTH_TOKEN": "",
    }
    base.update(overrides)
    return base


def test_prod_valid_config_boots_loopback_comfy():
    cfg = load_settings(_valid_prod_env())
    assert cfg.env == "production"
    assert cfg.cookie_secure is True
    assert cfg.frontend_origins == ("https://app.example.com",)
    assert cfg.moderation_model == ""
    assert cfg.age_verification_provider == "none"


def test_prod_valid_config_boots_remote_comfy_with_token():
    cfg = load_settings(
        _valid_prod_env(
            COMFY_HTTP_URL="https://gpu.example.com",
            COMFY_AUTH_TOKEN="super-secret-comfy-token",
        )
    )
    assert cfg.comfy_auth_token == "super-secret-comfy-token"


def test_prod_refuses_short_trial_secret():
    with pytest.raises(ValueError) as exc:
        load_settings(_valid_prod_env(TRIAL_SECRET="too-short"))
    assert "TRIAL_SECRET must be at least 32 bytes in production" in str(exc.value)


def test_prod_refuses_empty_redis_url():
    with pytest.raises(ValueError) as exc:
        load_settings(_valid_prod_env(REDIS_URL=""))
    assert "REDIS_URL must be set in production" in str(exc.value)


def test_prod_refuses_cookie_secure_false():
    with pytest.raises(ValueError) as exc:
        load_settings(_valid_prod_env(COOKIE_SECURE="false"))
    assert "COOKIE_SECURE must be true in production" in str(exc.value)


def test_prod_refuses_wildcard_origin():
    with pytest.raises(ValueError) as exc:
        load_settings(_valid_prod_env(FRONTEND_ORIGINS="*"))
    assert "wildcard '*'" in str(exc.value)


def test_prod_refuses_non_https_origin():
    with pytest.raises(ValueError) as exc:
        load_settings(_valid_prod_env(FRONTEND_ORIGINS="http://localhost:3000"))
    assert "must use https:// in production" in str(exc.value)


def test_prod_refuses_remote_comfy_without_auth_token():
    with pytest.raises(ValueError) as exc:
        load_settings(
            _valid_prod_env(
                COMFY_HTTP_URL="https://demo.trycloudflare.com",
                COMFY_AUTH_TOKEN="",
            )
        )
    assert "COMFY_AUTH_TOKEN must be set in production when COMFY_HTTP_URL is not loopback" in str(exc.value)


def test_dev_defaults_and_wildcard_stripped():
    cfg = load_settings({"ENV": "development", "FRONTEND_ORIGINS": "*,http://localhost:3000"})
    assert cfg.env == "development"
    assert cfg.frontend_origins == ("http://localhost:3000",)
    assert cfg.cookie_secure is False
    assert cfg.moderation_model == ""
    assert cfg.log_prompts is False


def test_redacted_summary_hides_secrets(caplog):
    cfg = load_settings(
        _valid_prod_env(
            OPENROUTER_API_KEY="sk-or-secret-value-12345",
            REDIS_URL="redis://user:supersecretpass@redis:6379/0",
            COMFY_HTTP_URL="https://gpu.example.com",
            COMFY_AUTH_TOKEN="comfy-secret-999",
        )
    )
    logger = logging.getLogger("test.config")
    with caplog.at_level(logging.INFO, logger="test.config"):
        summary = log_redacted_summary(cfg, logger)
    dumped = str(summary) + caplog.text
    assert "a" * 48 not in dumped
    assert "sk-or-secret-value-12345" not in dumped
    assert "supersecretpass" not in dumped
    assert "comfy-secret-999" not in dumped
    assert summary["moderation_stage2"] == "disabled"


def test_is_loopback_url():
    assert is_loopback_url("http://127.0.0.1:8188") is True
    assert is_loopback_url("http://localhost:8188") is True
    assert is_loopback_url("http://[::1]:8188") is True
    assert is_loopback_url("https://example.trycloudflare.com") is False


def test_config_validation_edge_cases():
    with pytest.raises(ValueError, match="ENV must be"):
        load_settings({"ENV": "staging"})
    with pytest.raises(ValueError, match="TRIAL_IMAGE_LIMIT must be an integer"):
        load_settings({"TRIAL_IMAGE_LIMIT": "not-an-int"})
    with pytest.raises(ValueError, match="COMFY_TIMEOUT must be a number"):
        load_settings({"COMFY_TIMEOUT": "not-a-float"})
    with pytest.raises(ValueError, match="FRONTEND_ORIGINS must be set"):
        load_settings(_valid_prod_env(FRONTEND_ORIGINS=""))
    assert is_loopback_url("not-a-url") is False
    assert is_loopback_url("http://[::1]/") is True
