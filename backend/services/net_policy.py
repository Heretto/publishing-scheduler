"""Where this app is willing to send requests.

An organization's Heretto connection and a schedule's SFTP delivery target both name a
host the app then connects to with stored credentials. Left unchecked, either one can be
pointed at an internal service (SSRF) or at a server that is not Heretto, which would be
sent the connection's API token. hop-core's validate_server_url blocks private addresses
but is only applied by hop-core's own client; these checks apply it to this app's calls.
"""

import time

from hop_core.core.security import validate_server_url

from settings import get_settings

_VERIFIED_FOR = 300  # seconds a hostname that passed the address check is trusted
_verified: dict[str, float] = {}


def _allowed_suffixes() -> list[str]:
    raw = get_settings().heretto_allowed_hosts or ""
    return [p.strip().lower().lstrip(".") for p in raw.split(",") if p.strip()]


def _resolves_publicly(host: str) -> None:
    """Raise ValueError unless *host* resolves only to public addresses (cached briefly)."""
    now = time.monotonic()
    if _verified.get(host, 0) > now:
        return
    validate_server_url(f"https://{host}")
    _verified[host] = now + _VERIFIED_FOR


def assert_heretto_host(host: str) -> None:
    """ValueError unless *host* is an allowed Heretto host that resolves to a public address."""
    host = (host or "").strip().lower()
    suffixes = _allowed_suffixes()
    if suffixes and not any(host == s or host.endswith("." + s) for s in suffixes):
        raise ValueError(
            f"{host!r} is not an allowed Heretto host (allowed: {', '.join(suffixes)}). "
            "An administrator can change HERETTO_ALLOWED_HOSTS."
        )
    _resolves_publicly(host)


def assert_delivery_host(host: str) -> None:
    """ValueError if an SFTP delivery host resolves to a private or loopback address."""
    host = (host or "").strip().lower()
    if not host:
        raise ValueError("A host is required")
    if get_settings().delivery_allow_private_hosts:
        return
    try:
        _resolves_publicly(host)
    except ValueError as exc:
        raise ValueError(
            f"{exc}. To deliver to a server inside your network, an administrator can set "
            "DELIVERY_ALLOW_PRIVATE_HOSTS=true."
        ) from exc
