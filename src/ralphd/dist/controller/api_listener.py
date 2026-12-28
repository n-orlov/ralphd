"""The API listener (PRD Decisions 4 and 8): ``uvicorn``, embedded in the controller's event loop.

The application finds in each request's scope, as ``ralphd.abort``, what drops its client's connection
with whatever is buffered for it: an answer that is cut must not wait for a client that takes nothing.
``ralphd.gone`` says whether that connection is over: the web server is done with an answer once it has
buffered its end, which the client may not have taken yet. ``ralphd.room`` waits until what is sent next is
buffered at once: a send that finds too much buffered waits too, but what it was given goes out after that
wait, whatever has happened meanwhile. ``ralphd.waiting`` says how many bytes written to the connection the
client's socket has not taken, those in this process and those the kernel has not sent for want of room at
the client: while it is more than nothing and does not fall, the client takes nothing.

Its signal handlers are off: a signal does to the controller what it does without an API. It writes no
access log, so that no request's query string or headers are logged (B.7), takes nothing from a
proxy's forwarding headers, serves no websocket and names no server software. The socket is bound here,
so that a listener that cannot open raises its `OSError` to the start.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import socket
import ssl as _ssl
import struct
import sys
from collections.abc import Iterator
from typing import Any

import uvicorn


# linux/sockios.h: the bytes of a TCP socket's send buffer that are not yet sent
_SIOCOUTQNSD = 0x894B


class _Server(uvicorn.Server):
    """uvicorn's server, which takes no signal and says when it listens."""

    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.listening = asyncio.Event()

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        self.listening.set()


class ApiListener:
    def __init__(self, server: _Server, task: asyncio.Task[None], url: str) -> None:
        self.url = url
        self._server = server
        self._task = task

    def serving(self) -> bool:
        return not self._task.done() and all(one.is_serving() for one in self._server.servers)

    async def close(self) -> None:
        """Stop at once: no client, however slow it reads or writes, is waited for."""
        for one in self._server.servers:
            one.close()
        for connection in list(self._server.server_state.connections):
            connection.transport.abort()
        self._task.cancel()
        await asyncio.wait({self._task})
        if not self._task.cancelled():
            self._task.exception()  # read, so that the loop does not log it again


def _untaken(transport: Any) -> int:
    """The bytes written to `transport` that the client's socket has not taken: what waits in the process,
    with TLS also, encrypted, in the TCP transport beneath, to which asyncio offers no public way, and what
    the kernel holds unsent until the client has room for it."""
    size = transport.get_write_buffer_size()
    if transport.get_extra_info("ssl_object") is not None:
        tls = transport._ssl_protocol
        if tls is not None and tls._transport is not None:
            size += tls._transport.get_write_buffer_size()
    return size + _unsent(transport.get_extra_info("socket"))


def _unsent(sock: Any) -> int:
    """The bytes of `sock`'s send buffer that are not yet sent; 0 where the system does not say. Bytes sent
    and not yet acknowledged are not among them, so a client that reads is not seen to wait for its
    acknowledgement."""
    if sock is None or sys.platform != "linux":
        return 0
    try:
        return struct.unpack("i", fcntl.ioctl(sock.fileno(), _SIOCOUTQNSD, bytes(4)))[0]
    except (OSError, ValueError):  # the socket is closed
        return 0


async def open_listener(app: Any, host: str, port: int, *, ssl: _ssl.SSLContext | None) -> ApiListener:
    """Serve `app` at the address literal `host`, over TLS when `ssl` is given; `OSError` when it cannot."""
    ipv6 = ":" in host
    sock = socket.create_server((host, port), family=socket.AF_INET6 if ipv6 else socket.AF_INET)
    try:
        server: _Server

        async def serving(scope: Any, receive: Any, send: Any) -> None:
            if scope["type"] == "http":

                async def room() -> None:
                    while own is not None and own.flow.write_paused:
                        await own.flow.drain()

                open_now = server.server_state.connections
                # itself, not its address, which a later client may have
                own = next((one for one in open_now if getattr(one, "client", None) == scope["client"]), None)
                scope["ralphd.abort"] = lambda: None if own is None else own.transport.abort()
                scope["ralphd.gone"] = lambda: own not in open_now
                scope["ralphd.room"] = room
                scope["ralphd.waiting"] = lambda: 0 if own not in open_now else _untaken(own.transport)
            await app(scope, receive, send)

        config = uvicorn.Config(
            serving,
            access_log=False,
            http="h11",
            lifespan="off",
            log_config=None,
            log_level="warning",
            proxy_headers=False,
            server_header=False,
            ws="none",
        )
        config.load()
        config.ssl = ssl  # the context the start checked, not one the library makes of two paths
        server = _Server(config)
        bound = sock.getsockname()[1]
        task = asyncio.create_task(server.serve(sockets=[sock]))
        listening = asyncio.create_task(server.listening.wait())
        await asyncio.wait({task, listening}, return_when=asyncio.FIRST_COMPLETED)
        if not server.listening.is_set():
            listening.cancel()
            await task  # raises what ended it
            raise OSError("the API listener ended as it started")
    except BaseException:
        sock.close()
        raise
    scheme = "http" if ssl is None else "https"
    return ApiListener(server, task, f"{scheme}://{f'[{host}]' if ipv6 else host}:{bound}")
