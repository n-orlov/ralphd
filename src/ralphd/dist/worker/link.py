"""The worker's link to its controller: one outbound websocket, redialled for as long as it runs.

Each connection begins with a scan and its `hello` (``ralphd.dist.worker.scan``). No frame the
controller sends is handled yet. A link that ends, and a dial that fails, is followed by another after
a backoff that doubles from `base` to `ceiling` seconds and starts over once a link has carried a
frame.
"""

from __future__ import annotations

import sys
from typing import Any

from ralphd.dist.protocol import transport
from ralphd.dist.protocol.clock import Clock
from ralphd.dist.worker.scan import Scanner, greet

_ENDED = (*transport.LINK_ERRORS, transport.TransportRefusal)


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

    async def drain(self) -> bool:
        """Read until the link ends; whether any frame came."""
        heard = False
        try:
            while True:
                await transport.recv_text(self.connection)
                heard = True
        except _ENDED:
            return heard


async def stay_linked(scanner: Scanner, config: dict[str, Any]) -> None:
    """Dial the configured controller, say hello and keep the link until cancelled."""
    clock = scanner.clock
    base, ceiling = config["backoff_base"], config["backoff_ceiling"]
    deadline = config["heartbeat_deadline"]

    def delay(failures: int) -> float:
        return min(ceiling, base * 2 ** min(failures - 1, 32))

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
                failures = 0 if await link.drain() else failures + 1
            except _ENDED as exc:
                print(f"worker: link failed: {exc}", file=sys.stderr, flush=True)
                failures += 1
            if current is not None:
                current.abort()
            await clock.sleep(delay(max(failures, 1)))
    finally:
        if current is not None:
            current.abort()
