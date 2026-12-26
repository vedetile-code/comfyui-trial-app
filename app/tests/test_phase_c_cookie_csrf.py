import json

import pytest
from httpx import ASGITransport, AsyncClient

import backend.main as main_mod
from backend.config import load_settings
from backend.security.trial_manager import MemoryBackend, TrialManager


def _parse_sse(raw: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    ev_name = None
    for line in raw.splitlines():
        if line.startswith("event: "):
            ev_name = line[7:].strip()
        elif line.startswith("data: ") and ev_name is not None:
            events.append((ev_name, json.loads(line[6:])))
            ev_name = None
    return events


async def _fake_stream_ok(messages, content_mode):
    yield {"type": "token", "text": "ok"}


@pytest.mark.asyncio
async def test_r15_cross_site_cookie_samesite_none_secure_httponly_partitioned(monkeypatch):
    cfg = load_settings(
        {
            "ENV": "development",
            "TRIAL_SECRET": "e" * 40,
            "COOKIE_CROSS_SITE": "true",
            "COOKIE_SECURE": "true",
            "FRONTEND_ORIGINS": "https://app.lovable.app",
        }
    )
    monkeypatch.setattr(main_mod, "settings", cfg)
    monkeypatch.setattr(main_mod, "origins", list(cfg.frontend_origins))
    monkeypatch.setattr(main_mod, "trial", TrialManager(cfg, backend=MemoryBackend()))

    transport = ASGITransport(app=main_mod.app)
    async with AsyncClient(transport=transport, base_url="https://api.example.com") as client:
        r = await client.get("/api/trial")
        assert r.status_code == 200
        sc = r.headers.get("set-cookie", "")
        assert "SameSite=None" in sc
        assert "Secure" in sc
        assert "HttpOnly" in sc
        assert "Partitioned" in sc

        # Age cookie also gets Partitioned when cross-site
        r2 = await client.post(
            "/api/age-confirm",
            json={"confirm18": True},
            headers={"X-Device-FP": "fp-1", "Origin": "https://app.lovable.app"},
        )
        assert r2.status_code == 200
        age_cookies = [v for k, v in r2.headers.multi_items() if k.lower() == "set-cookie" and "grok_age_ok=" in v]
        assert len(age_cookies) == 1
        assert "SameSite=None" in age_cookies[0]
        assert "Secure" in age_cookies[0]
        assert "HttpOnly" in age_cookies[0]
        assert "Partitioned" in age_cookies[0]


@pytest.mark.asyncio
async def test_r15_authorization_trial_token_fallback_without_cookies(monkeypatch):
    cfg = load_settings({"ENV": "development", "TRIAL_SECRET": "f" * 40, "TRIAL_CHAT_LIMIT": "5"})
    monkeypatch.setattr(main_mod, "settings", cfg)
    monkeypatch.setattr(main_mod, "trial", TrialManager(cfg, backend=MemoryBackend()))
    monkeypatch.setattr(main_mod.router, "stream_chat_or_tool", _fake_stream_ok)

    transport = ASGITransport(app=main_mod.app)
    # 1. Get trial_token from /api/trial
    async with AsyncClient(transport=transport, base_url="http://test") as c1:
        r_trial = await c1.get("/api/trial")
        assert r_trial.status_code == 200
        data = r_trial.json()
        token = data["trial_token"]
        tid_prefix = data["tid"]
        assert token and "." in token

    # 2. Brand new client with NO cookies, using Authorization: Trial <token>
    async with AsyncClient(transport=transport, base_url="http://test") as c2:
        r1 = await c2.post(
            "/api/chat",
            json={"messages": [{"role": "user", "content": "hi 1"}]},
            headers={"X-Device-FP": "fp-1", "Authorization": f"Trial {token}"},
        )
        assert r1.status_code == 200
        evs1 = _parse_sse(r1.text)
        sess1 = next(d for n, d in evs1 if n == "session")
        assert sess1["trial"]["tid"] == tid_prefix
        assert sess1["trial"]["chats_remaining"] == 4
        assert sess1["trial_token"] == token

    # 3. Another client with NO cookies and same token sees chats_remaining == 3
    async with AsyncClient(transport=transport, base_url="http://test") as c3:
        r2 = await c3.post(
            "/api/chat",
            json={"messages": [{"role": "user", "content": "hi 2"}]},
            headers={"X-Device-FP": "fp-1", "Authorization": f"Trial {token}"},
        )
        assert r2.status_code == 200
        evs2 = _parse_sse(r2.text)
        sess2 = next(d for n, d in evs2 if n == "session")
        assert sess2["trial"]["tid"] == tid_prefix
        assert sess2["trial"]["chats_remaining"] == 3


@pytest.mark.asyncio
async def test_r15_tampered_trial_token_rejected(monkeypatch):
    cfg = load_settings({"ENV": "development", "TRIAL_SECRET": "g" * 40})
    tm = TrialManager(cfg, backend=MemoryBackend())
    monkeypatch.setattr(main_mod, "settings", cfg)
    monkeypatch.setattr(main_mod, "trial", tm)
    monkeypatch.setattr(main_mod.router, "stream_chat_or_tool", _fake_stream_ok)

    valid_tok = tm.make_token("victimtid1234567")
    tampered = valid_tok[:-2] + ("AA" if not valid_tok.endswith("AA") else "BB")

    transport = ASGITransport(app=main_mod.app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.post(
            "/api/chat",
            json={"messages": [{"role": "user", "content": "hi"}]},
            headers={"X-Device-FP": "fp-1", "Authorization": f"Trial {tampered}"},
        )
        assert r.status_code == 200
        sess = next(d for n, d in _parse_sse(r.text) if n == "session")
        # Must NOT have adopted victimtid1234567
        assert sess["trial"]["tid"] != "victimti"


@pytest.mark.asyncio
async def test_r15_forged_cross_origin_form_post_rejected_403(monkeypatch):
    monkeypatch.setattr(main_mod, "origins", ["http://localhost:3000"])
    transport = ASGITransport(app=main_mod.app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Simulated cross-origin HTML <form method="POST"> — no custom headers, evil Origin, cross-site
        r = await client.post(
            "/api/chat",
            content="messages=pwned",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": "https://evil.attacker.example",
                "Sec-Fetch-Site": "cross-site",
            },
        )
        assert r.status_code == 403
        assert r.json()["code"] == "ORIGIN_FORBIDDEN"


@pytest.mark.asyncio
async def test_r15_mismatched_origin_and_sec_fetch_site_rejected_403(monkeypatch):
    monkeypatch.setattr(main_mod, "origins", ["https://good.example"])
    monkeypatch.setattr(main_mod.router, "stream_chat_or_tool", _fake_stream_ok)
    transport = ASGITransport(app=main_mod.app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Disallowed Origin even WITH custom header -> 403
        r1 = await client.post(
            "/api/chat",
            json={"messages": [{"role": "user", "content": "hi"}]},
            headers={"X-Requested-With": "fetch", "Origin": "https://evil.example"},
        )
        assert r1.status_code == 403
        assert r1.json()["code"] == "ORIGIN_FORBIDDEN"

        # Sec-Fetch-Site: cross-site with NO Origin -> 403
        r2 = await client.post(
            "/api/chat",
            json={"messages": [{"role": "user", "content": "hi"}]},
            headers={"X-Requested-With": "fetch", "Sec-Fetch-Site": "cross-site"},
        )
        assert r2.status_code == 403
        assert r2.json()["code"] == "ORIGIN_FORBIDDEN"

        # Missing custom header on /api/age-confirm -> 403
        r3 = await client.post(
            "/api/age-confirm",
            json={"confirm18": True},
            headers={"Origin": "https://good.example"},
        )
        assert r3.status_code == 403
        assert r3.json()["code"] == "ORIGIN_FORBIDDEN"

        # Allowed Origin + X-Requested-With -> 200
        r4 = await client.post(
            "/api/chat",
            json={"messages": [{"role": "user", "content": "hi"}]},
            headers={
                "X-Requested-With": "fetch",
                "Origin": "https://good.example",
                "Sec-Fetch-Site": "cross-site",
            },
        )
        assert r4.status_code == 200
