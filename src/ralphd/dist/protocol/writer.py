"""The one writer of a link's end, which shares the connection between a1's frames and the run
service's (PRD E.3).

Each side has one. It hands frames to the socket one at a time, each only when the connection's send
buffer is below `BUFFER_LIMIT` (`Wire.writable`), and chooses a frame only then, so no frame waits in
the process behind more than that and one frame.

Two queues wait: a1's frames, in a1's order (`Outbox`), and the run service's (`Service`). a1's go
first [``control_before_bulk``]; after `CONTROL_RUN` of them, or `CONTROL_RUN_BYTES`, in a row, one
waiting service frame goes [``bulk_not_starved``], so neither starves the other.

In the service's queue the calls that have a frame ready take turns, one frame each. A turn is a list:
the last data frame of a finite body and its ending, or the head of an empty body and its ending, are
one turn, which nothing divides. At the first boundary between turns, waiting cancels and the answers
that dispose of cancelled calls (`Service.urgent`) go before both queues [``endings_do_not_queue``].
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Protocol

from ralphd.dist.protocol import seam

BUFFER_LIMIT = 64 * 1024  # a frame is handed over only when the send buffer is below this
CONTROL_RUN = 32  # a1's frames in a row, after which one waiting service frame goes
CONTROL_RUN_BYTES = 256 * 1024  # or this many bytes of them

# a text frame, or a data frame
Frame = str | bytes


class Outbox(asyncio.Queue):
    """The queue of a1's frames of one side, which tells its writer of each one put."""

    wake: Callable[[], None] = staticmethod(lambda: None)

    def _put(self, item: str) -> None:
        super()._put(item)
        self.wake()


class Service(Protocol):
    """The run service's frames of one side. Each method hands over what it returns: the frames go to
    the socket now."""

    wake: Callable[[], None]  # called when a frame may have become ready

    def urgent(self) -> list[Frame] | None:
        """The next waiting cancel, or answer to one, in the order they came; None without one."""

    def turn(self) -> list[Frame] | None:
        """The turn of the next call that has a frame ready; None when none has."""


class Wire(Protocol):
    async def writable(self) -> None:
        """Return once the send buffer is below `BUFFER_LIMIT`."""

    async def send(self, frame: Frame) -> None:
        """Hand one frame to the socket."""


def _size(frame: str) -> int:
    return len(frame) if frame.isascii() else len(frame.encode())


class Writer:
    def __init__(
        self, wire: Wire, control: Outbox, service: Service, sent: Callable[[], None] = lambda: None
    ) -> None:
        """`sent` is told of each frame of `control` once it is handed over, in their order."""
        self.wire = wire
        self.control = control
        self.service = service
        self.sent = sent
        self._streak = 0  # a1's frames sent in a row
        self._streak_bytes = 0
        self._wake = asyncio.Event()
        control.wake = service.wake = self._wake.set

    def next(self) -> tuple[list[Frame], bool] | None:
        """The frames of the next turn, and whether it is one of a1's; None when nothing waits."""
        if turn := self.service.urgent():
            return turn, False
        if self.control.empty():
            self._streak = self._streak_bytes = 0
            turn = self.service.turn()
            return None if turn is None else (turn, False)
        if not seam.enabled("control_before_bulk"):
            if turn := self.service.turn():
                return turn, False
        elif self._streak >= CONTROL_RUN or self._streak_bytes >= CONTROL_RUN_BYTES:
            if seam.enabled("bulk_not_starved") and (turn := self.service.turn()):
                self._streak = self._streak_bytes = 0
                return turn, False
        frame = self.control.get_nowait()
        self._streak += 1
        self._streak_bytes += _size(frame)
        return [frame], True

    async def run(self) -> None:
        """Write until cancelled, or until the wire raises."""
        while True:
            await self.wire.writable()
            chosen = self.next()
            if chosen is None:
                self._wake.clear()  # nothing was awaited since `next` looked
                await self._wake.wait()
                continue
            frames, control = chosen
            for index, frame in enumerate(frames):
                if index:
                    await self.wire.writable()
                await self.wire.send(frame)
            if control:
                self.sent()
