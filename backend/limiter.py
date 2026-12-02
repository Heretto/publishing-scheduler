"""Shared SlowAPI rate-limiter instance.

Import `limiter` wherever route-level rate limiting is needed, and import
`setup_limiter` to wire the limiter into the FastAPI app.
"""

import ipaddress

from starlette.requests import Request

from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

from settings import get_settings


def _trusted_networks() -> list:
    raw = get_settings().trusted_proxies or ""
    networks = []
    for part in raw.split(","):
        part = part.strip()
        if part:
            try:
                networks.append(ipaddress.ip_network(part, strict=False))
            except ValueError:
                continue
    return networks


def _is_trusted(address: str, networks: list) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return any(ip in network for network in networks)


def _client_ip(request: Request) -> str:
    """The address rate limits are counted against.

    X-Forwarded-For is only believed when the TCP peer is a trusted proxy (nginx, a load
    balancer). The list is then read from the right, skipping trusted proxies: the first
    address that is not one is the client, because each proxy appends the address it saw.
    Reading from the left, as this used to, takes whatever the client wrote first, so
    anyone could send a different value with every request and never reach a limit.
    """
    peer = request.client.host if request.client else "unknown"
    forwarded_for = request.headers.get("X-Forwarded-For", "")
    networks = _trusted_networks()
    if not forwarded_for or not _is_trusted(peer, networks):
        return peer
    for hop in reversed([h.strip() for h in forwarded_for.split(",") if h.strip()]):
        if not _is_trusted(hop, networks):
            return hop
    return peer


limiter = Limiter(key_func=_client_ip)


def setup_limiter(app):
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.add_middleware(SlowAPIMiddleware)
