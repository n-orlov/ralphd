"""The witnesses of the guards of the worker's reading: ``hung_read_keeps_its_thread`` and
``disk_read_is_bounded`` (PRD E.2), and what drives that reading: bodies in memory, whose calls of a
thread can be held, and a worker's calls."""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest

from ralphd.dist.protocol import calls, frames
from ralphd.dist.worker import reading, serving
from ralphd.testing.distfake import nominated
from ralphd.testing.distfake.clock import FakeClock
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

BUDGET = 5000  # ms


async def turns() -> None:
    """Let what a timer woke run; nothing of it waits for a thread."""
    for _ in range(10):
        await asyncio.sleep(0)


class Gate:
    """A call of a thread that waits here hangs until the test lets it go."""

    def __init__(self) -> None:
        self.entered = 0
        self._open = threading.Event()

    def wait(self) -> None:
        self.entered += 1
        self._open.wait(wait_bound())  # a test that fails leaves no thread held for longer

    def release(self) -> None:
        self._open.set()


class Body:
    """A body of `data`, follower's when `follows`. `gates` holds a method's thread by its name, and
    `log` has each call of a method, with its thread's name."""

    def __init__(
        self, data: bytes = b"", *, follows: bool = False, gates: dict[str, Gate] | None = None,
        fails: str | None = None, length: int | None = None, log: list[tuple[str, str]] | None = None,
    ) -> None:
        self.data = bytearray(data)
        self.follows = follows
        self.gates = gates or {}
        self.fails = fails  # the reason the last check refuses with
        self.length = length  # announced, when the data is not as long
        self.log = [] if log is None else log
        self.limits: list[int] = []
        self.sizes: list[int] = []  # the stack each read's thread was given
        self.at = 0
        self.closed = False
        self.more = asyncio.Event()

    def _called(self, method: str) -> None:
        self.log.append((method, threading.current_thread().name))
        if (gate := self.gates.get(method)) is not None:
            gate.wait()

    def head(self) -> tuple[int | None, dict[str, Any]]:
        self._called("head")
        if self.follows:
            return None, {}
        return len(self.data) if self.length is None else self.length, {}

    def read(self, limit: int) -> bytes:
        self.limits.append(limit)
        self._called("read")
        taken = bytes(self.data[self.at : self.at + limit])
        self.at += len(taken)
        return taken

    def check(self) -> None:
        self._called("check")
        if self.fails is not None:
            raise reading.Refused(self.fails)

    def mark(self) -> None:
        return None

    async def grown(self) -> None:
        while len(self.data) <= self.at:
            self.more.clear()
            await self.more.wait()

    def grow(self, data: bytes) -> None:
        self.data += data
        self.more.set()

    def close(self) -> None:
        self.log.append(("close", threading.current_thread().name))
        self.closed = True


class Served:
    """A worker's calls of one link, each read by `readers`, and their frames as the writer takes them."""

    def __init__(self, readers: reading.Readers) -> None:
        self.readers = readers
        self.table = calls.Calls()
        self.calls = serving.ServedCalls(self.table, lambda: {"link": 1, "attempt": 1})
        self.said: list[str | bytes] = []

    def open(self, body: reading.Body, budget: int = 5000, credit: int = 0) -> serving.ServedCall:
        operation = f"body {self.table.issued + 1}"
        self.readers.operations[operation] = lambda arguments: body
        call = self.calls.add(self.table.issued + 1)
        self.readers.serve(call, operation, {}, budget)
        self.table.opened(call.call, call.take)
        if credit:
            self.grant(call, credit)
        return call

    def grant(self, call: serving.ServedCall, credit: int) -> None:
        call.take(frames.Frame("grant", {"call": call.call, "credit": credit}))

    def cancel(self, call: serving.ServedCall) -> None:
        call.take(frames.Frame("cancel", {"call": call.call}))

    def taken(self) -> list[str | bytes]:
        """Every frame the writer would take now, in its order, and all of them so far in `said`: a text
        frame as its type, its call and an error's reason, a data frame as its body."""
        new: list[str | bytes] = []
        while (turn := self.calls.urgent() or self.calls.turn()) is not None:
            for frame in turn:
                if isinstance(frame, bytes):
                    new.append(frames.decode_data(frame)[1])
                    continue
                decoded = frames.decode_frame(frame, sender=frames.WORKER)
                reason = f" {decoded['reason']}" if decoded.type == "error" else ""
                new.append(f"{decoded.type} {decoded['call']}{reason}")
        self.said += new
        return new


@pytest.mark.parametrize("variant", ["four_hung_reads_cancelled"])
async def test_guard_hung_read_keeps_its_thread(variant: str) -> None:
    clock, pool, hung = FakeClock(), reading.Pool(), Gate()
    served = Served(reading.Readers(pool, clock))
    try:
        stuck = [served.open(Body(gates={"head": hung}), BUDGET) for _ in range(pool.threads)]
        await wait_for_event_async(lambda: hung.entered == 4 or None, what="four hung reads")

        with nominated.transition():
            for call in stuck:
                served.cancel(call)
            fifth = served.open(Body(b"data"), BUDGET, credit=1)
            # either it has been read for, or its step waits and the pool is held
            await wait_for_event_async(
                lambda: (fifth.ending is not None or (pool._jobs and pool.held == pool.threads)) or None,
                what="the fifth call",
            )
            clock.advance(BUDGET / 1000)
            await turns()

        assert f"error {fifth.call} busy" in served.taken(), (
            "service: a fifth call got a thread that four hung reads keep"
        )
    finally:
        hung.release()
        pool.close()


@pytest.mark.parametrize("variant", ["a_hung_read"])
async def test_guard_disk_read_is_bounded(variant: str) -> None:
    clock, pool, hung = FakeClock(), reading.Pool(), Gate()
    served = Served(reading.Readers(pool, clock))
    try:
        with nominated.transition():
            call = served.open(Body(gates={"head": hung}), BUDGET)
            await wait_for_event_async(lambda: hung.entered or None, what="the hung read")
            clock.advance(BUDGET / 1000)
            await turns()

        assert served.taken() == [f"error {call.call} busy"], (
            "service: a hung read did not end its call busy at half the call limit"
        )
    finally:
        hung.release()
        pool.close()
