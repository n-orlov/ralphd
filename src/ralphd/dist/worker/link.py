"""The worker's link to its controller: one outbound websocket, redialled for as long as it runs.

Each connection begins with a scan and its `hello` (``ralphd.dist.worker.scan``). The controller's
frames are then handled one at a time, in the order received (``ralphd.dist.worker.session``). A link
that ends, and a dial that fails, is followed by another after a backoff that doubles from `base` to
`ceiling` seconds (`backoff`) and starts over once a link has carried a frame.
"""

from __future__ import annotations

import sys
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from ralphd.dist.protocol import transport
from ralphd.dist.protocol.clock import Clock
from ralphd.dist.worker.scan import Scanner, greet
from ralphd.dist.worker.session import Unacceptable

_ENDED = (*transport.LINK_ERRORS, transport.TransportRefusal, Unacceptable)

# `handle(message)`: one frame of the link
Handle = Callable[[str], Awaitable[None]]


class Linked(Protocol):
    """What holds one link's end of the protocol (``ralphd.dist.worker.session.Session``)."""

    async def handle(self, message: str) -> None: ...

    def close(self) -> None:
        """The link is over: send nothing more on it."""


# `session(send)`: what handles the frames of a new link that `send` writes to
NewSession = Callable[[Callable[[str], Awaitable[None]]], Linked]


def backoff(base: float, ceiling: float) -> Callable[[int], float]:
    """The wait after the `n`-th failure in a row."""

    def delay(failures: int) -> float:
        return min(ceiling, base * 2 ** min(failures - 1, 32))

    return delay


class SocketLink:
    def __init__(self, connection: Any, *, clock: Clock, deadline: float) -> None:
        """A close the peer has not answered within `deadline` seconds cuts the transport."""
        self.connection = connection
        self.clock = clock
        self.deadline = deadline

    async def send(self, message: str) -> None:
        await transport.send_text(self.connection, message)

    async def close(self) -> None:
        timer = self.clock.call_later(self.deadline, self.abort)
        try:
            await self.connection.close()
        finally:
            timer.cancel()

    def abort(self) -> None:
        transport.abort(self.connection)

    async def serve(self, handle: Handle) -> bool:
        """Hand every frame to `handle` until the link ends; whether any frame came."""
        heard = False
        try:
            while True:
                message = await transport.recv_text(self.connection)
                heard = True
                await handle(message)
        except _ENDED as exc:
            # a refused frame, or a record that could not be written: not only a link that closed
            if isinstance(exc, (Unacceptable, OSError, transport.TransportRefusal)):
                print(f"worker: link ended: {exc}", file=sys.stderr, flush=True)
            return heard


async def stay_linked(scanner: Scanner, config: dict[str, Any], session: NewSession) -> None:
    """Dial the configured controller, say hello and serve the link until cancelled."""
    clock = scanner.clock
    delay = backoff(config["backoff_base"], config["backoff_ceiling"])
    deadline = config["heartbeat_deadline"]

    current: SocketLink | None = None

    async def dial() -> SocketLink:
        nonlocal current
        connection = await transport.dial(config["controller_url"], open_timeout=deadline)
        current = SocketLink(connection, clock=clock, deadline=deadline)
        return current

    failures = 0
    try:
        while True:
            try:
                link = await greet(scanner, dial, delay=delay)
                linked = session(link.send)
                try:
                    failures = 0 if await link.serve(linked.handle) else failures + 1
                finally:
                    linked.close()
            except _ENDED as exc:
                print(f"worker: link failed: {exc}", file=sys.stderr, flush=True)
                failures += 1
            if current is not None:
                current.abort()
            await clock.sleep(delay(max(failures, 1)))
    finally:
        if current is not None:
            current.abort()
