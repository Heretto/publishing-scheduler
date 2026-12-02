"""Shared HTTP plumbing for the Heretto clients."""

import asyncio
from urllib.parse import quote

import httpx

_LIMITS = httpx.Limits(max_connections=20, max_keepalive_connections=10, keepalive_expiry=30.0)
_clients: dict[tuple, httpx.AsyncClient] = {}


def segment(value: object) -> str:
    """One URL path segment from *value*, so an id can never alter the path it is placed in.

    Without this, an id such as ``x/../../rest/branches`` or ``abc?x=1`` would change which
    Heretto endpoint is called (httpx resolves ``..`` and treats ``?``/``#`` as a query).
    """
    return quote(str(value), safe="")


class _Borrowed:
    """``async with`` that hands out a shared client without closing it on exit."""

    def __init__(self, client: httpx.AsyncClient):
        self._client = client

    async def __aenter__(self) -> httpx.AsyncClient:
        return self._client

    async def __aexit__(self, *_exc) -> None:
        return None


def shared_client(base_url: str, auth: tuple[str, str], headers: dict[str, str], timeout: float = 30.0) -> _Borrowed:
    """A pooled, keep-alive client per Heretto endpoint.

    Building a client for every call meant a fresh TCP and TLS handshake each time, which
    adds up to thousands of handshakes when a schedule looks up every map. A client is tied
    to the event loop it was created on, so the cache is keyed by loop as well.
    """
    key = (id(asyncio.get_running_loop()), base_url, auth[0], auth[1], tuple(sorted(headers.items())), timeout)
    client = _clients.get(key)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(base_url=base_url, auth=auth, headers=headers, timeout=timeout, limits=_LIMITS)
        _clients[key] = client
    return _Borrowed(client)


async def close_shared_clients() -> None:
    """Close every pooled client (application shutdown)."""
    clients = list(_clients.values())
    _clients.clear()
    for client in clients:
        try:
            await client.aclose()
        except Exception:  # shutting down; nothing useful to do about it
            pass
