"""A fake `ralphd.dist.protocol.clock.Clock`: time passes only when a test says so.

Hand one to the controller and the worker instead of the real clock. `monotonic()` stands still
until `advance(seconds)` or `advance_to_next_deadline()` moves it, and a timer runs only inside one
of those two calls: in deadline order, timers with one deadline in the order they were armed, with
`monotonic()` reading that deadline while the callback runs. Nothing here reads the real clock or
arms an event loop timer.

A callback runs inline. A coroutine that a timer wakes (from `sleep`) resumes only when the event
loop next turns, so a timer it arms then is measured from the time the clock has reached by then:
to follow a periodic coroutine, step with `advance_to_next_deadline()` and let the loop turn
between steps.

`suspend(seconds)` suspends the machine: `boottime_ns()` and `time()` move on, while `monotonic()` and
the timers stand still.
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import math
from collections.abc import Callable


class FakeTimer:
    def __init__(self, deadline: float, callback: Callable[[], object]) -> None:
        self.deadline = deadline
        self.callback = callback
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True


class FakeClock:
    def __init__(self, start: float = 0.0, epoch: float = 1_700_000_000.0) -> None:
        """`start` is the first `monotonic()` reading and `epoch` the first `time()` reading."""
        self._start = self._now = float(start)
        self._epoch = float(epoch)
        self._suspended = 0.0
        self._armed: list[tuple[float, int, FakeTimer]] = []
        self._order = itertools.count()

    def monotonic(self) -> float:
        return self._now

    def time(self) -> float:
        return self._epoch + (self._now - self._start) + self._suspended

    def boottime_ns(self) -> int:
        return round((self._now + self._suspended) * 1_000_000_000)

    def suspend(self, seconds: float) -> None:
        if not (math.isfinite(seconds) and seconds >= 0):
            raise ValueError(f"time only moves forward, by a finite amount: {seconds!r}")
        self._suspended += seconds

    def call_later(self, delay: float, callback: Callable[[], object]) -> FakeTimer:
        """A delay of zero or less is due now, but still runs only at the next advance."""
        if math.isnan(delay):
            raise ValueError("a delay is a number of seconds, not NaN")
        timer = FakeTimer(self._now + max(delay, 0.0), callback)
        heapq.heappush(self._armed, (timer.deadline, next(self._order), timer))
        return timer

    async def sleep(self, delay: float) -> None:
        woken: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        def wake() -> None:
            if not woken.done():
                woken.set_result(None)

        timer = self.call_later(delay, wake)
        try:
            await woken
        finally:
            timer.cancel()

    def armed_in(self, delay: float) -> bool:
        """Whether a timer is armed, uncancelled, that falls due `delay` seconds from now."""
        return any(due == self._now + delay and not timer.cancelled for due, _, timer in self._armed)

    def next_deadline(self) -> float | None:
        """The earliest armed, uncancelled deadline on the `monotonic()` scale, or None."""
        while self._armed and self._armed[0][2].cancelled:
            heapq.heappop(self._armed)
        return self._armed[0][0] if self._armed else None

    def advance(self, seconds: float) -> None:
        """Move time on by `seconds`, running every timer that falls due on the way, one armed by
        an earlier callback of the same advance included."""
        if not (math.isfinite(seconds) and seconds >= 0):
            raise ValueError(f"time only moves forward, by a finite amount: {seconds!r}")
        self._run_until(self._now + seconds)

    def advance_to_next_deadline(self) -> bool:
        """Move to the earliest armed deadline and run what is due there. False, and time does not
        move, when nothing is armed."""
        deadline = self.next_deadline()
        if deadline is None:
            return False
        self._run_until(deadline)
        return True

    def _run_until(self, target: float) -> None:
        while (deadline := self.next_deadline()) is not None and deadline <= target:
            _, _, timer = heapq.heappop(self._armed)
            self._now = max(self._now, deadline)
            timer.callback()
        self._now = max(self._now, target)
