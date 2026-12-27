"""The websocket face of a `FrameProxy`, for links between real processes on loopback.

A `FrameRelay` listens for one node's workers, dials the controller for each connection it accepts and
passes every frame through the proxy, a worker's binary data frames among them, so each mode of
`ralphd.testing.distfake.proxy` acts on real sockets. Point a worker at `relay.url` instead of the controller's URL. A `closed` from the proxy
aborts that side's transport, and an `eof` half-closes its TCP stream. A connection made while the
node is cut is aborted before the controller hears of it.

A worker process goes on dialling a relay that has closed until the test ends it, and a relay a
controller that was killed. The port may be another test's server by then, on a machine that runs
several at once, so both listen on an address of this process's own (`own_host`), as does any server
a test closes under a worker that dials again.

It needs `websockets`; a test module that imports it calls `needs.require_websockets()` first.
"""

from __future__ import annotations

import asyncio
import os
from typing import Self

from websockets.exceptions import ConnectionClosed, InvalidHandshake

from ralphd.dist.protocol import frames, transport
from ralphd.testing.distfake.proxy import Data, FrameProxy, Link, LinkRefused


def own_host() -> str:
    """The loopback address no other process's test listens on: this process's id, in 127.0.0.0/8 and
    never 127.0.0.1."""
    pid = os.getpid()
    return f"127.{1 + pid // 65536 % 254}.{pid // 256 % 256}.{pid % 256}"


class _End:
    """A proxy sink over one websocket: deliveries are written in the order they were made."""

    def __init__(self, connection) -> None:
        self.connection = connection
        self._queue: asyncio.Queue[tuple[str, Data | None]] = asyncio.Queue()
        self.writer = asyncio.create_task(self._write())

    def frame(self, data: Data) -> None:
        self._queue.put_nowait(("frame", data))

    def eof(self) -> None:
        self._queue.put_nowait(("eof", None))

    def closed(self) -> None:
        self._queue.put_nowait(("closed", None))

    async def _write(self) -> None:
        while True:
            kind, data = await self._queue.get()
            if kind == "frame":
                try:
                    if isinstance(data, str):
                        await transport.send_text(self.connection, data)
                    else:
                        await self.connection.send(data)
                except ConnectionClosed:
                    pass  # this end is gone: the frame is lost, as on a real network
            elif kind == "eof" and self.connection.transport.can_write_eof():
                self.connection.transport.write_eof()
            else:
                transport.abort(self.connection)


class FrameRelay:
    def __init__(self, proxy: FrameProxy, target: str, *, name: str) -> None:
        self.proxy = proxy
        self.target = target
        self.name = name
        self.host = own_host()
        self.url = ""
        self._server = None
        self._connections: set = set()
        self._closing = False

    async def __aenter__(self) -> Self:
        self._server = await transport.listen(self._accept, self.host, 0)
        self.url = f"ws://{self.host}:{self._server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._closing = True
        for connection in list(self._connections):
            transport.abort(connection)
        self._server.close()
        await self._server.wait_closed()

    async def _accept(self, downstream) -> None:
        if self._closing or self.proxy.refuses(self.name):
            transport.abort(downstream)
            return
        self._connections.add(downstream)
        transport.take_data_frames(downstream)  # the controller it stands for judges a binary frame
        ends: list[_End] = []
        try:
            async with transport.dial(self.target) as upstream:
                self._connections.add(upstream)
                try:
                    if self._closing:
                        return
                    ends = [_End(downstream), _End(upstream)]
                    link = self.proxy.open(self.name, *ends)
                    await asyncio.gather(
                        self._read(link, frames.WORKER, downstream), self._read(link, frames.CONTROLLER, upstream)
                    )
                finally:
                    transport.abort(upstream)
                    self._connections.discard(upstream)
        except (OSError, InvalidHandshake, LinkRefused):
            pass  # the controller is not there, or a cut began while dialling
        finally:
            for end in ends:
                end.writer.cancel()
            transport.abort(downstream)
            self._connections.discard(downstream)

    async def _read(self, link: Link, sender: str, connection) -> None:
        try:
            while True:
                link.send(sender, await transport.recv_text(connection))
        except (ConnectionClosed, transport.TransportRefusal, OSError):
            link.close(sender)
