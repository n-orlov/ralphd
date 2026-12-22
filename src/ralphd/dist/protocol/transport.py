"""The websocket adapter (PRD Decision 5, requirement B.3).

One outbound websocket per worker, `ws://` or `wss://`, JSON text frames, compression off. This is
the only module that names `websockets` for the wire; the rest of the package sees `dial`, `listen`
and `recv_text`. `websockets`' own keepalive pings and close timeouts are off (`ping_interval`,
`ping_timeout` and `close_timeout` are `None`): the heartbeat is an application frame with its own
deadline and a missed one aborts the transport, so nothing here may wait on a close handshake.
Environment proxies are not consulted, and `wss://` keeps certificate and hostname verification.
A binary frame is refused: the transport is aborted and `TransportRefusal("binary_frame")` raised.
"""

from __future__ import annotations

import ssl as _ssl
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

from websockets.asyncio.client import ClientConnection, connect
from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import WebSocketException

from ralphd.dist.protocol.clock import Clock

SCHEMES: tuple[str, ...] = ("ws", "wss")
# the bound on a frame the controller receives; one above it ends the link. A worker bounds none: an
# assignment carries its payload whole, and a frame refused for its size would only be sent again
MAX_FRAME_BYTES = 1 << 20
# the close code of a connection refused with a reason (policy violation)
REFUSED_CODE = 1008
# what a dial that fails, and a connection that ends, raise
LINK_ERRORS: tuple[type[Exception], ...] = (OSError, EOFError, WebSocketException)

TRANSPORT_REFUSALS: tuple[str, ...] = ("binary_frame", "bad_url", "unverified_tls")


class TransportRefusal(Exception):
    """The adapter refused something the protocol does not carry, with a stable `reason`."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


def check_url(url: str) -> str:
    """The URL if it is a `ws://` or `wss://` URL with a host, else `TransportRefusal("bad_url")`."""
    parts = urlsplit(url)
    if parts.scheme not in SCHEMES or not parts.hostname:
        raise TransportRefusal("bad_url", url)
    return url


def check_context(url: str, context: _ssl.SSLContext | None) -> _ssl.SSLContext | None:
    """A context that verifies certificate and hostname (or `None`: the library default, which does).

    A context for a `ws://` URL is ignored by the library, so it is refused rather than let it
    suggest the link is protected; one that verifies nothing is refused for `wss://`.
    """
    if context is None:
        return None
    if urlsplit(url).scheme != "wss":
        raise TransportRefusal("unverified_tls", "a TLS context for a ws:// URL")
    if context.verify_mode != _ssl.CERT_REQUIRED or not context.check_hostname:
        raise TransportRefusal("unverified_tls", "certificate or hostname verification is off")
    return context


def dial(
    url: str,
    *,
    ssl: _ssl.SSLContext | None = None,
    open_timeout: float | None = None,
) -> connect:
    """One outbound websocket to `url`, to be awaited or used as `async with`.

    Compression, keepalive, close timeout and environment proxies are all off. `open_timeout` is the
    one handshake bound (TCP, TLS and the upgrade); the caller's `hello`/`welcome` deadline wraps
    the rest.
    """
    check_url(url)
    kwargs: dict[str, Any] = {}
    context = check_context(url, ssl)
    if context is not None:
        kwargs["ssl"] = context
    return connect(
        url,
        compression=None,
        ping_interval=None,
        ping_timeout=None,
        close_timeout=None,
        open_timeout=open_timeout,
        proxy=None,
        max_size=None,
        **kwargs,
    )


def listen(
    handler: Callable[[ServerConnection], Awaitable[None]],
    host: str,
    port: int,
    *,
    ssl: _ssl.SSLContext | None = None,
    open_timeout: float | None = None,
) -> serve:
    """A websocket server with the same settings as `dial`, to be awaited or used as `async with`."""
    kwargs: dict[str, Any] = {}
    if ssl is not None:
        kwargs["ssl"] = ssl
    return serve(
        handler,
        host,
        port,
        compression=None,
        ping_interval=None,
        ping_timeout=None,
        close_timeout=None,
        open_timeout=open_timeout,
        max_size=MAX_FRAME_BYTES,
        **kwargs,
    )


def abort(connection: ClientConnection | ServerConnection) -> None:
    """End the transport at once, without a close handshake."""
    connection.transport.abort()


async def refuse(
    connection: ClientConnection | ServerConnection, reason: str, *, clock: Clock, deadline: float
) -> None:
    """Close with `reason` as the close reason; a peer that has not answered the close within
    `deadline` seconds is aborted."""
    timer = clock.call_later(deadline, lambda: abort(connection))
    try:
        await connection.close(REFUSED_CODE, reason)
    finally:
        timer.cancel()


async def recv_text(connection: ClientConnection | ServerConnection) -> str:
    """The next frame as text. A binary frame aborts the transport and is refused.

    Connection closure surfaces as the library's own `ConnectionClosed`.
    """
    message = await connection.recv()
    if isinstance(message, str):
        return message
    abort(connection)
    raise TransportRefusal("binary_frame", f"{len(message)} bytes")


async def send_text(connection: ClientConnection | ServerConnection, text: str) -> None:
    """Send one JSON text frame."""
    await connection.send(text, text=True)


__all__ = [
    "LINK_ERRORS", "MAX_FRAME_BYTES", "SCHEMES", "TRANSPORT_REFUSALS", "Server", "TransportRefusal", "abort", "check_context",
    "check_url", "dial", "listen", "recv_text", "refuse", "send_text",
]
