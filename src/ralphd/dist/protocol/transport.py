"""The websocket adapter (PRD Decision 5, requirement B.3).

One outbound websocket per worker, `ws://` or `wss://`, JSON text frames, compression off. This is
the only module that names `websockets` for the wire; the rest of the package sees `dial`, `listen`
and `recv_text`. `websockets`' own keepalive pings and close timeouts are off (`ping_interval`,
`ping_timeout` and `close_timeout` are `None`): the heartbeat is an application frame with its own
deadline and a missed one aborts the transport, so nothing here may wait on a close handshake.
`Deadline` is that deadline, and the handshake timeout's, on the composition's clock.
Environment proxies are not consulted. `wss://` is always dialled with a context that verifies
certificate and hostname (`tls_context`). A `ws://` dial sends nothing off loopback, and no redirect
is followed (Decision 8, `_Dial`).
A binary frame is refused: the transport is aborted and `TransportRefusal("binary_frame")` raised. Only
a connection that `take_data_frames` was called for, the controller's of a welcomed link, lets them
through.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket as _socket
import ssl as _ssl
from collections.abc import Awaitable, Callable
from http import HTTPStatus
from typing import Any, Protocol
from urllib.parse import urlsplit

from websockets.asyncio.client import ClientConnection, connect
from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import ConnectionClosed, WebSocketException

from ralphd.dist.protocol import seam, writer
from ralphd.dist.protocol.clock import Clock, Timer
from ralphd.dist.protocol.loopback import NAME as LOOPBACK_NAME
from ralphd.dist.protocol.loopback import is_loopback_literal

SCHEMES: tuple[str, ...] = ("ws", "wss")
# the bound on a frame the controller receives; one above it ends the link. A worker bounds none: an
# assignment carries its payload whole, and a frame refused for its size would only be sent again
MAX_FRAME_BYTES = 1 << 20
# the close code of a connection refused with a reason (policy violation)
REFUSED_CODE = 1008
FINISHED_CODE = 1000
# the close codes the library sends of a message it cannot read: protocol error, bad data, too long
UNREADABLE_CODES: tuple[int, ...] = (1002, 1007, 1009)
# the library's server logs a request's line and headers at DEBUG, which this logger never is (B.7)
_SERVER_LOG = logging.getLogger("ralphd.dist.listener")
_SERVER_LOG.setLevel(logging.INFO)
# why a link that missed a deadline ended: before its handshake was over, and after
HANDSHAKE_TIMEOUT = "handshake_timeout"
HEARTBEAT_TIMEOUT = "heartbeat_timeout"
# what a dial that fails, and a connection that ends, raise
LINK_ERRORS: tuple[type[Exception], ...] = (OSError, EOFError, WebSocketException)

# why the adapter refuses a URL, a TLS context or a message
REFUSAL_REASONS: tuple[str, ...] = ("binary_frame", "bad_url", "unverified_tls", "plaintext_off_loopback")


class TransportRefusal(Exception):
    """The adapter refused something the protocol does not carry, with a stable `reason`."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


class Deadline:
    """What a link waits for, bounded: `arm` starts it over, `cancel` stops it, and one that passes
    calls `expire` once and leaves `passed` true."""

    def __init__(self, clock: Clock, seconds: float, expire: Callable[[], object]) -> None:
        self.clock = clock
        self.seconds = seconds
        self.expire = expire
        self.passed = False
        self._timer: Timer | None = None

    def arm(self) -> None:
        self.cancel()
        self._timer = self.clock.call_later(self.seconds, self._pass)

    def cancel(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _pass(self) -> None:
        self._timer = None
        self.passed = True
        self.expire()


def check_url(url: str) -> str:
    """The URL if it is a `ws://` or `wss://` URL with a host, else `TransportRefusal("bad_url")`."""
    parts = urlsplit(url)
    if parts.scheme not in SCHEMES or not parts.hostname:
        raise TransportRefusal("bad_url", url)
    return url


def tls_context(url: str, ca_file: str | None) -> _ssl.SSLContext | None:
    """The context `url` is dialled with: for `wss://` one that verifies certificate and hostname,
    against `ca_file` alone when one is given and else against the system store; for `ws://` none,
    and a CA file is refused. A CA file that cannot be loaded raises `OSError` (`ssl.SSLError`).
    """
    if urlsplit(url).scheme != "wss":
        if ca_file is not None:
            raise TransportRefusal("unverified_tls", "a CA file for a ws:// URL")
        return None
    return _ssl.create_default_context(cafile=ca_file)


def check_context(url: str, context: _ssl.SSLContext | None) -> _ssl.SSLContext | None:
    """The context to dial `url` with: a `wss://` URL always gets one that verifies certificate and
    hostname, `context` or else one over the system store.

    A context for a `ws://` URL is ignored by the library, so it is refused rather than let it
    suggest the link is protected; one that verifies nothing is refused for `wss://`.
    """
    if urlsplit(url).scheme != "wss":
        if context is None:
            return None
        raise TransportRefusal("unverified_tls", "a TLS context for a ws:// URL")
    if context is None:
        context = tls_context(url, None)
    if context.verify_mode != _ssl.CERT_REQUIRED or not context.check_hostname:
        raise TransportRefusal("unverified_tls", "certificate or hostname verification is off")
    return context


class _Dial(connect):
    """The library's client, less what Decision 8 forbids it. It follows no redirect. With
    `loopback_only` it dials `localhost` or a loopback literal alone, and ends a connection made to
    any other address before the first byte."""

    def __init__(self, uri: str, *, loopback_only: bool, **kwargs: Any) -> None:
        self.loopback_only = loopback_only
        super().__init__(uri, **kwargs)

    async def open_tcp_connection(self) -> ClientConnection:
        host = self.ws_uri.host
        if self.loopback_only and not (host == LOOPBACK_NAME or is_loopback_literal(host)):
            raise TransportRefusal("plaintext_off_loopback", f"a ws:// URL for {host}")
        connection = await super().open_tcp_connection()  # connected, and nothing written yet
        if self.loopback_only:
            peer = connection.transport.get_extra_info("peername")
            if peer is None or not is_loopback_literal(peer[0]):
                abort(connection)
                raise TransportRefusal("plaintext_off_loopback", f"{host} is not connected on loopback")
        return connection

    def process_redirect(self, exc: Exception) -> Exception:
        return exc  # the answer that names another place is a failed dial


def dial(
    url: str,
    *,
    ssl: _ssl.SSLContext | None = None,
    open_timeout: float | None = None,
) -> connect:
    """One outbound websocket to `url`, to be awaited or used as `async with`. A `ws://` URL off
    loopback raises `TransportRefusal("plaintext_off_loopback")` there, having sent nothing.

    Compression, keepalive, close timeout and environment proxies are all off. `open_timeout` bounds
    TCP, TLS and the upgrade on the loop's clock; a caller with a handshake timeout of its own passes
    none and cancels the dial.
    """
    check_url(url)
    kwargs: dict[str, Any] = {}
    context = check_context(url, ssl)
    if context is not None:
        kwargs["ssl"] = context
    plaintext = urlsplit(url).scheme == "ws"
    return _Dial(
        url,
        loopback_only=plaintext and seam.enabled("no_plaintext_off_loopback"),
        compression=None,
        ping_interval=None,
        ping_timeout=None,
        close_timeout=None,
        open_timeout=open_timeout,
        proxy=None,
        max_size=None,
        **kwargs,
    )


class Watcher(Protocol):
    def accepted(self, connection: Any) -> object: ...

    def secured(self, arriving: Any, connection: ServerConnection) -> None: ...

    def lost(self, connection: Any) -> None: ...

    def browser(self, connection: ServerConnection) -> None: ...


class _Arriving:
    """What stands for a connection with the watcher from its TCP accept to the end of its TLS
    handshake, when the library has no connection of it yet. Its `transport.abort` cuts the socket,
    and after the handshake the connection's transport."""

    def __init__(self, sock: _socket.socket, address: Any) -> None:
        self.sock = sock
        self.remote_address = address
        self.connection: ServerConnection | None = None
        self.transport = self

    def abort(self) -> None:
        if self.connection is not None:
            self.connection.transport.abort()
            return
        with contextlib.suppress(OSError):  # it may be gone already
            self.sock.shutdown(_socket.SHUT_RDWR)  # the handshake reads its end, and the socket is closed


class _Accepted(_socket.socket):
    """An accepted socket that says when it is closed, as it is however its connection ends: a
    handshake that fails reaches no connection of the library's."""

    on_close: Callable[[], None] | None = None

    def close(self) -> None:
        said, self.on_close = self.on_close, None
        if said is not None:
            said()
        super().close()


class _Listening(_socket.socket):
    """A listening socket that tells `watcher` of each TCP accept: with TLS the library's connection
    is made only when the handshake is done."""

    watcher: Watcher
    arrived: dict[int, _Arriving]  # by file number, which is its own while the socket is open

    @classmethod
    def open(cls, host: str, port: int, watcher: Watcher) -> _Listening:
        family = _socket.AF_INET6 if ":" in host else _socket.AF_INET
        plain = _socket.create_server((host, port), family=family)
        sock = cls(plain.family, plain.type, plain.proto, fileno=plain.detach())
        sock.watcher, sock.arrived = watcher, {}
        return sock

    def accept(self) -> tuple[_socket.socket, Any]:
        plain, address = super().accept()
        number = plain.fileno()
        sock = _Accepted(plain.family, plain.type, plain.proto, fileno=plain.detach())
        arriving = self.arrived[number] = _Arriving(sock, address)

        def closed() -> None:
            del self.arrived[number]
            if arriving.connection is None:
                self.watcher.lost(arriving)

        sock.on_close = closed
        self.watcher.accepted(arriving)
        return sock, address


def _watched(watcher: Watcher, listening: _Listening | None) -> Callable[..., ServerConnection]:
    """The library's connection, telling `watcher` of its accept, or with `listening`, which told of
    that, of the end of its handshake, and of its loss."""

    class Watched(ServerConnection):
        def connection_made(self, transport: Any) -> None:
            super().connection_made(transport)
            if listening is None:
                watcher.accepted(self)
                return
            arriving = listening.arrived[transport.get_extra_info("socket").fileno()]
            arriving.connection = self
            watcher.secured(arriving, self)

        def connection_lost(self, exc: Exception | None) -> None:
            super().connection_lost(exc)
            watcher.lost(self)

    return Watched


def listen(
    handler: Callable[[ServerConnection], Awaitable[None]],
    host: str,
    port: int,
    *,
    ssl: _ssl.SSLContext | None = None,
    open_timeout: float | None = None,
    watcher: Watcher | None = None,
) -> serve:
    """A websocket server with the same settings as `dial`, to be awaited or used as `async with`.

    An upgrade that carries `Origin` is refused `403`: a browser is no worker (PRD B.3). `watcher` is
    told of each connection as it is accepted and as it is lost, and of each such upgrade. With `ssl`
    it is told at the TCP accept, before the handshake, and again when that is done (`secured`); then
    `host` is an address literal, and `open_timeout` bounds the handshake too.
    """
    kwargs: dict[str, Any] = {}
    where: tuple[Any, ...] = (host, port)
    listening = None
    if ssl is not None:
        kwargs["ssl"] = ssl
    if watcher is not None:
        if ssl is not None:
            listening = _Listening.open(host, port, watcher)
            where, kwargs["sock"] = (), listening
            if open_timeout is not None:
                kwargs["ssl_handshake_timeout"] = open_timeout
        kwargs["create_connection"] = _watched(watcher, listening)

    def refuse_browser(connection: ServerConnection, request: Any) -> Any:
        if "Origin" not in request.headers:
            return None
        if watcher is not None:
            watcher.browser(connection)
        return connection.respond(HTTPStatus.FORBIDDEN, "")

    return serve(
        handler,
        *where,
        compression=None,
        ping_interval=None,
        ping_timeout=None,
        close_timeout=None,
        open_timeout=open_timeout,
        max_size=MAX_FRAME_BYTES,
        logger=_SERVER_LOG,
        process_request=refuse_browser,
        **kwargs,
    )


def refusal_reason(error: Exception) -> str | None:
    """The reason the peer closed with when it refused the connection (`refuse`), else None."""
    received = error.rcvd if isinstance(error, ConnectionClosed) else None
    return received.reason if received is not None and received.code == REFUSED_CODE else None


def abort(connection: ClientConnection | ServerConnection) -> None:
    """End the transport at once, without a close handshake."""
    connection.transport.abort()


async def refuse(
    connection: ClientConnection | ServerConnection, reason: str, *, clock: Clock, deadline: float
) -> None:
    """Close with `reason` as the close reason; a peer that has not answered the close within
    `deadline` seconds is aborted."""
    await _close(connection, REFUSED_CODE, reason, clock=clock, deadline=deadline)


async def finish(connection: ClientConnection | ServerConnection, *, clock: Clock, deadline: float) -> None:
    """Close a connection that has nothing more to say, a peer that does not answer being aborted as
    by `refuse`."""
    await _close(connection, FINISHED_CODE, "", clock=clock, deadline=deadline)


async def _close(
    connection: ClientConnection | ServerConnection, code: int, reason: str, *, clock: Clock, deadline: float
) -> None:
    timer = clock.call_later(deadline, lambda: abort(connection))
    try:
        await connection.close(code, reason)
    finally:
        timer.cancel()


def take_data_frames(connection: ClientConnection | ServerConnection) -> None:
    """Let the run service's data frames through on `connection` from here on: `recv_text` then gives a
    binary frame back, as bytes. For the controller's end of a link it has welcomed, and no other."""
    connection.data_frames = True


async def recv_text(connection: ClientConnection | ServerConnection) -> str | bytes:
    """The next frame as text. A binary frame aborts the transport and is refused, unless the connection
    lets data frames through (`take_data_frames`).

    Connection closure surfaces as the library's own `ConnectionClosed`.
    """
    message = await connection.recv()
    if isinstance(message, str) or getattr(connection, "data_frames", False):
        return message
    abort(connection)
    raise TransportRefusal("binary_frame", f"{len(message)} bytes")


async def send_text(connection: ClientConnection | ServerConnection, text: str) -> None:
    """Send one JSON text frame."""
    await connection.send(text, text=True)


def _count_beneath_tls(transport: Any) -> None:
    """Let a TLS transport count what waits in the TCP transport beneath it as its own send buffer, in
    its size and in its flow control. asyncio counts only what TLS has not passed down, which is nothing
    until the TCP transport is full, and a frame of any size is passed down whole.

    asyncio offers no public way to the TCP transport. Its names are not looked up with a default: a
    release without them must fail each TLS link and not lose the bound in silence.
    """
    extra = getattr(transport, "get_extra_info", None)  # a connection in memory has none
    if extra is None or extra("ssl_object") is None:
        return
    tls = transport._ssl_protocol
    tcp = None if tls is None else tls._transport
    if tcp is None:
        return  # the connection is lost, and the send raises
    # TLS judges the size again when it writes and when the TCP transport tells it to go on, so it must be
    # told once that is empty: at any other limit the last answer could be "full", and none would follow
    tcp.set_write_buffer_limits(high=0)
    within = tls._get_write_buffer_size
    tls._get_write_buffer_size = lambda: within() + tcp.get_write_buffer_size()


class Wire:
    """A connection as its writer writes to it (``ralphd.dist.protocol.writer.Wire``). Its send buffer is
    all that waits in this process, under TLS too."""

    def __init__(self, connection: ClientConnection | ServerConnection) -> None:
        self.connection = connection
        _count_beneath_tls(connection.transport)

    async def writable(self) -> None:
        # a connection in memory has no send buffer to ask
        buffered = getattr(self.connection.transport, "get_write_buffer_size", lambda: 0)
        while buffered() >= writer.BUFFER_LIMIT:
            if self.connection.transport.is_closing():
                return  # the send raises
            await self.connection.drain()
            await asyncio.sleep(0)

    async def send(self, frame: writer.Frame) -> None:
        if isinstance(frame, str):
            await send_text(self.connection, frame)
        else:
            await self.connection.send(frame)


__all__ = [
    "HANDSHAKE_TIMEOUT", "HEARTBEAT_TIMEOUT", "LINK_ERRORS", "MAX_FRAME_BYTES", "SCHEMES", "REFUSAL_REASONS",
    "Deadline", "Server", "TransportRefusal", "Wire", "abort", "check_context", "check_url", "dial", "finish", "listen",
    "recv_text", "refusal_reason", "refuse", "send_text", "take_data_frames", "tls_context",
]
