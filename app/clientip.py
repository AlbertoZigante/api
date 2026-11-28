"""WHO IS THE CALLER (by IP). One rule for the limiter, the auth-failure throttle and the access log.

`X-Forwarded-For` is a list every proxy APPENDS to; the entries on the LEFT are whatever the client wrote. The only
entries worth trusting are the ones added by proxies WE operate or rent, i.e. the last N (N = TRUSTED_PROXY_HOPS):

    client writes:   X-Forwarded-For: 1.2.3.4                 (a lie)
    platform proxy:  X-Forwarded-For: 1.2.3.4, 203.0.113.9    (appends the address it really saw)
    hops = 1  ->  203.0.113.9  (the real client)         hops = 0 -> the socket peer (header ignored)

Never `*` / "left-most": that is the attacker's own value. IPv6 clients are bucketed by /64 (one household or one
attacker owns billions of addresses in it), IPv4-mapped IPv6 is folded to IPv4.
"""
from __future__ import annotations

import ipaddress

from fastapi import Request

from .config import Settings, get_settings

_MAX_PEER_CHARS = 64


def _normalize(value: str | None) -> str | None:
    if not value:
        return None
    try:
        ip = ipaddress.ip_address(value.strip().strip("[]"))
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


def resolve_client_ip(peer: str | None, forwarded_for: str | None, hops: int) -> str:
    """`peer` = socket address of the direct connection; `hops` = proxies in front of the app that we trust."""
    candidate = peer
    if hops > 0 and forwarded_for:
        entries = [e.strip() for e in forwarded_for.split(",") if e.strip()]
        if len(entries) >= hops:  # fewer entries than trusted proxies: the header did not come through them
            candidate = entries[-hops]
    normalized = _normalize(candidate) or _normalize(peer)
    if normalized:
        return normalized
    return peer[:_MAX_PEER_CHARS] if peer else "unknown"  # not an IP (unix socket, test client): keep as is


def client_ip(request: Request, settings: Settings | None = None) -> str:
    hops = (settings or get_settings()).trusted_proxy_hops
    return resolve_client_ip(request.client.host if request.client else None,
                             request.headers.get("x-forwarded-for"), hops)
