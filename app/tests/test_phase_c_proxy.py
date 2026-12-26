from starlette.requests import Request

from backend.security.proxy import extract_client_ip, parse_trusted_cidrs, subnet_for_ip

TRUSTED = parse_trusted_cidrs(["172.16.0.0/12", "127.0.0.1/32", "::1/128", "10.0.0.0/8"])


def _make_request(peer: str, headers: list[tuple[str, str]] | None = None) -> Request:
    raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or [])]
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/trial",
        "headers": raw_headers,
        "client": (peer, 12345),
    }
    return Request(scope)


def test_r8_untrusted_peer_ignores_xff_and_cf_header():
    req = _make_request(
        "203.0.113.55",
        [("X-Forwarded-For", "198.51.100.1"), ("CF-Connecting-IP", "198.51.100.2")],
    )
    ip = extract_client_ip(req, trust_proxy=True, trusted_cidrs=TRUSTED, trust_cf_connecting_ip=True)
    assert ip == "203.0.113.55"

    # Also ignored when trust_proxy=False even for trusted peer
    req2 = _make_request("172.18.0.2", [("X-Forwarded-For", "198.51.100.1")])
    ip2 = extract_client_ip(req2, trust_proxy=False, trusted_cidrs=TRUSTED)
    assert ip2 == "172.18.0.2"


def test_r8_spoofed_leftmost_xff_ignored_walks_right_to_left():
    # Attacker sends X-Forwarded-For: 1.2.3.4; Caddy (trusted) appends real client 198.51.100.99
    req = _make_request("172.18.0.2", [("X-Forwarded-For", "1.2.3.4, 198.51.100.99")])
    ip = extract_client_ip(req, trust_proxy=True, trusted_cidrs=TRUSTED)
    assert ip == "198.51.100.99"


def test_r8_20_hop_chain_trusted_proxies():
    trusted_hops = [f"10.0.0.{i}" for i in range(1, 19)]
    xff = ", ".join(["9.9.9.9", "198.51.100.42"] + trusted_hops)
    req = _make_request("172.18.0.5", [("X-Forwarded-For", xff)])
    ip = extract_client_ip(req, trust_proxy=True, trusted_cidrs=TRUSTED)
    assert ip == "198.51.100.42"


def test_r8_malformed_entries_fallback_to_peer():
    for bad_xff in [
        "198.51.100.1, not-an-ip",
        "198.51.100.1, 999.999.999.999",
        "garbage; DROP TABLE users",
        "198.51.100.1, , 172.18.0.3",
    ]:
        req = _make_request("172.18.0.2", [("X-Forwarded-For", bad_xff)])
        ip = extract_client_ip(req, trust_proxy=True, trusted_cidrs=TRUSTED)
        assert ip == "172.18.0.2", f"Expected peer fallback for {bad_xff!r}, got {ip!r}"


def test_r8_ipv6_zone_id_and_ipv4_mapped_ipv6():
    # IPv6 with zone ID
    req1 = _make_request("::1%eth0", [("X-Forwarded-For", "2001:db8:abcd::1%eth0")])
    ip1 = extract_client_ip(req1, trust_proxy=True, trusted_cidrs=TRUSTED)
    assert ip1 == "2001:db8:abcd::1"
    assert subnet_for_ip("2001:db8:abcd::1%25eth0") == "2001:db8:abcd::/48"

    # IPv4-mapped IPv6 in peer and XFF
    req2 = _make_request("::ffff:172.18.0.2", [("X-Forwarded-For", "::ffff:198.51.100.77")])
    ip2 = extract_client_ip(req2, trust_proxy=True, trusted_cidrs=TRUSTED)
    assert ip2 == "198.51.100.77"
    assert subnet_for_ip("::ffff:198.51.100.77") == "198.51.100.0/24"


def test_r8_empty_xff_header_fallback_to_peer():
    req = _make_request("172.18.0.2", [("X-Forwarded-For", "   ")])
    ip = extract_client_ip(req, trust_proxy=True, trusted_cidrs=TRUSTED)
    assert ip == "172.18.0.2"


def test_r8_multiple_xff_headers_joined_in_order():
    req = _make_request(
        "172.18.0.2",
        [
            ("X-Forwarded-For", "1.1.1.1, 2.2.2.2"),
            ("X-Forwarded-For", "198.51.100.88, 10.0.0.1"),
        ],
    )
    ip = extract_client_ip(req, trust_proxy=True, trusted_cidrs=TRUSTED)
    assert ip == "198.51.100.88"


def test_r8_cf_connecting_ip_gated_by_flag_and_trusted_peer():
    req = _make_request(
        "172.18.0.2",
        [("CF-Connecting-IP", "203.0.113.9"), ("X-Forwarded-For", "198.51.100.5")],
    )
    # Flag off -> uses XFF, ignores CF-Connecting-IP
    ip_off = extract_client_ip(req, trust_proxy=True, trusted_cidrs=TRUSTED, trust_cf_connecting_ip=False)
    assert ip_off == "198.51.100.5"

    # Flag on + trusted peer -> uses CF-Connecting-IP
    ip_on = extract_client_ip(req, trust_proxy=True, trusted_cidrs=TRUSTED, trust_cf_connecting_ip=True)
    assert ip_on == "203.0.113.9"

    # Malformed CF-Connecting-IP -> falls back to peer
    req_bad = _make_request("172.18.0.2", [("CF-Connecting-IP", "not-an-ip")])
    ip_bad = extract_client_ip(req_bad, trust_proxy=True, trusted_cidrs=TRUSTED, trust_cf_connecting_ip=True)
    assert ip_bad == "172.18.0.2"
