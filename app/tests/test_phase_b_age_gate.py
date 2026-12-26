import json
import time

import pytest
from httpx import ASGITransport, AsyncClient

import backend.main as main_mod


def _parse_sse(raw: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    cur_event = ""
    for line in raw.splitlines():
        if line.startswith("event:"):
            cur_event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            events.append((cur_event, json.loads(line.split(":", 1)[1].strip())))
    return events


async def _fake_stream_ok(messages, content_mode):
    yield {"type": "token", "text": f"ok:{content_mode}"}


@pytest.mark.asyncio
async def test_r2_direct_post_unfiltered_without_token_downgrades_to_standard(monkeypatch):
    monkeypatch.setattr(main_mod.router, "stream_chat_or_tool", _fake_stream_ok)
    transport = ASGITransport(app=main_mod.app)
    async with AsyncClient(transport=transport, base_url="http://test", headers={"X-Device-FP": "test-fp"}) as client:
        r = await client.post(
            "/api/chat",
            json={
                "messages": [{"role": "user", "content": "Adult erotic romance novel scene"}],
                "content_mode": "unfiltered_18_plus",
            },
        )
        assert r.status_code == 200
        events = _parse_sse(r.text)
        session_ev = next(d for ev, d in events if ev == "session")
        assert session_ev["effective_content_mode"] == "standard"
        err_ev = next(d for ev, d in events if ev == "error")
        assert err_ev["code"] == "SAFETY_BLOCKED_NSFW"


@pytest.mark.asyncio
async def test_r2_valid_age_confirm_enables_unfiltered_mode(monkeypatch):
    monkeypatch.setattr(main_mod.router, "stream_chat_or_tool", _fake_stream_ok)
    transport = ASGITransport(app=main_mod.app)
    async with AsyncClient(transport=transport, base_url="http://test", headers={"X-Device-FP": "test-fp"}) as client:
        conf = await client.post("/api/age-confirm", json={"confirm18": True})
        assert conf.status_code == 200
        data = conf.json()
        assert data["ok"] is True
        assert data["age_token"]
        from backend.security.age_gate import AGE_COOKIE_NAME
        assert AGE_COOKIE_NAME in conf.cookies

        # Cookie-based request
        r = await client.post(
            "/api/chat",
            json={
                "messages": [{"role": "user", "content": "Adult erotic romance novel scene"}],
                "content_mode": "unfiltered_18_plus",
            },
        )
        assert r.status_code == 200
        events = _parse_sse(r.text)
        session_ev = next(d for ev, d in events if ev == "session")
        assert session_ev["effective_content_mode"] == "unfiltered_18_plus"
        tok_ev = next(d for ev, d in events if ev == "token")
        assert tok_ev["text"] == "ok:unfiltered_18_plus"


@pytest.mark.asyncio
async def test_r2_tampered_expired_wrong_tid_and_bad_confirm_rejected(monkeypatch):
    monkeypatch.setattr(main_mod.router, "stream_chat_or_tool", _fake_stream_ok)
    from backend.security.age_gate import AgeGate
    gate = AgeGate(b"test-secret-key-32-bytes-minimum!!")
    now = time.time()
    valid = gate.issue_token("tid-alpha", now=now)
    assert gate.verify_token(valid, "tid-alpha", now=now + 10) is True
    # Wrong tid
    assert gate.verify_token(valid, "tid-beta", now=now + 10) is False
    # Expired token
    assert gate.verify_token(valid, "tid-alpha", now=now + gate.ttl_seconds + 5) is False
    # Tampered signature
    tampered = valid[:-2] + ("AA" if not valid.endswith("AA") else "BB")
    assert gate.verify_token(tampered, "tid-alpha", now=now + 10) is False
    # Malformed
    assert gate.verify_token("not-a-token", "tid-alpha", now=now + 10) is False

    transport = ASGITransport(app=main_mod.app)
    async with AsyncClient(transport=transport, base_url="http://test", headers={"X-Device-FP": "test-fp"}) as client:
        # confirm18=false rejected
        bad = await client.post("/api/age-confirm", json={"confirm18": False})
        assert bad.status_code == 400
        # Honeypot filled rejected
        bot_req = await client.post("/api/age-confirm", json={"confirm18": True, "website": "http://spam.invalid"})
        assert bot_req.status_code == 400
        # Tampered X-Age-Token header downgrades to standard
        r = await client.post(
            "/api/chat",
            headers={"X-Age-Token": tampered},
            json={
                "messages": [{"role": "user", "content": "Hello"}],
                "content_mode": "unfiltered_18_plus",
            },
        )
        events = _parse_sse(r.text)
        session_ev = next(d for ev, d in events if ev == "session")
        assert session_ev["effective_content_mode"] == "standard"


def test_r2_age_gate_unit_edges():
    from backend.security.age_gate import AgeGate, get_age_verification_provider

    assert get_age_verification_provider("none").provider_name == "none"
    with pytest.raises(ValueError, match="Unsupported AGE_VERIFICATION_PROVIDER"):
        get_age_verification_provider("unknown_vendor")
    with pytest.raises(ValueError):
        AgeGate(b"")
    gate = AgeGate(b"secret-key-for-age-gate-tests-32b")
    with pytest.raises(ValueError):
        gate.issue_token("")
    assert gate.verify_token(None, "tid") is False
    assert gate.verify_token("abc.def", "tid") is False
