import ipaddress
from typing import Iterable, Sequence, Union

from fastapi import Request

IPAddr = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]
IPNet = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]


def parse_trusted_cidrs(cidrs: Iterable[str]) -> tuple[IPNet, ...]:
    parsed: list[IPNet] = []
    for raw in cidrs:
        tok = raw.strip()
        if not tok:
            continue
        parsed.append(ipaddress.ip_network(tok, strict=False))
    return tuple(parsed)


def normalize_ip(raw: str | None) -> IPAddr | None:
    """Parse an IP literal, stripping IPv6 zone IDs and normalizing IPv4-mapped IPv6."""
    if not raw:
        return None
    s = raw.strip()
    if not s:
        return None
    # Strip optional square brackets (e.g. [::1])
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1].strip()
    # Strip IPv6 zone IDs (%eth0, %25eth0, etc.)
    if "%" in s:
        s = s.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(s)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def is_trusted_peer(addr: IPAddr, trusted_cidrs: Sequence[IPNet]) -> bool:
    for net in trusted_cidrs:
        if addr.version == net.version and addr in net:
            return True
    return False


def extract_client_ip(
    request: Request,
    *,
    trust_proxy: bool,
    trusted_cidrs: Sequence[IPNet],
    trust_cf_connecting_ip: bool = False,
) -> str:
    """Resolve client IP safely per R8.

    - If trust_proxy is False or direct peer is not in trusted_cidrs, ignore all proxy headers.
    - If trust_cf_connecting_ip is True and peer is trusted, honor valid CF-Connecting-IP.
    - Otherwise join all X-Forwarded-For headers in order and walk right-to-left, skipping
      trusted proxy hops; the first untrusted address is returned. Any malformed entry
      causes fallback to the direct peer IP.
    """
    raw_peer = request.client.host if request.client else "0.0.0.0"
    peer_addr = normalize_ip(raw_peer)
    peer_str = str(peer_addr) if peer_addr is not None else "0.0.0.0"

    if not trust_proxy or peer_addr is None or not is_trusted_peer(peer_addr, trusted_cidrs):
        return peer_str

    if trust_cf_connecting_ip:
        cf_raw = request.headers.get("cf-connecting-ip")
        if cf_raw is not None:
            cf_addr = normalize_ip(cf_raw)
            if cf_addr is not None:
                return str(cf_addr)
            return peer_str

    xff_headers = request.headers.getlist("x-forwarded-for")
    if not xff_headers:
        return peer_str

    tokens: list[str] = []
    for hdr in xff_headers:
        for part in hdr.split(","):
            tokens.append(part.strip())

    # Empty header (e.g. X-Forwarded-For: "") -> fallback to peer
    if not tokens or all(not t for t in tokens):
        return peer_str

    last_valid: IPAddr | None = None
    for tok in reversed(tokens):
        addr = normalize_ip(tok)
        if addr is None:
            # Malformed / garbage entry in chain -> reject and fall back to peer
            return peer_str
        last_valid = addr
        if not is_trusted_peer(addr, trusted_cidrs):
            return str(addr)

    return str(last_valid) if last_valid is not None else peer_str


def subnet_for_ip(ip: str) -> str:
    """Normalize IP to IPv4 /24 or IPv6 /48 subnet string."""
    addr = normalize_ip(ip)
    if addr is None:
        return "unknown"
    prefix = 24 if addr.version == 4 else 48
    return str(ipaddress.ip_network(f"{addr}/{prefix}", strict=False))
