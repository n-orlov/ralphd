"""The clock the controller and the worker take as a constructor argument (PRD Decision 2).

Everything timed (heartbeats and their deadlines, the handshake timeout, backoff, retransmission and
the times the disconnect history records) goes through a `Clock`, never through `time` or the event
loop's timers directly. `SystemClock` is the real one, wired by `__main__`; tests inject the fake
clock of `ralphd.testing.distfake.clock`.

`ControllerTime` is the time of every reading the journal keeps and of every deadline that outlives a
process (P.1.6). `Clock`'s own `monotonic()` and timers remain for intervals inside one process.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Protocol

from ralphd.dist.protocol import seam

# a pending expiry is judged again after at most this many seconds of the clock's timers: they stand still
# while the machine is suspended, and nothing tells a process that it woke
WAKE_CHECK = 5.0


class Timer(Protocol):
    def cancel(self) -> None:
        """Do not run the callback. Cancelling a fired or cancelled timer does nothing."""


class Clock(Protocol):
    def monotonic(self) -> float:
        """Seconds that never go backwards, for deadlines and intervals."""

    def time(self) -> float:
        """Seconds since the Unix epoch, for a time an operator reads. Never for a deadline."""

    def boottime_ns(self) -> int:
        """Nanoseconds that never go backwards and count the time the machine was suspended."""

    def call_later(self, delay: float, callback: Callable[[], object]) -> Timer:
        """Run `callback` once, `delay` seconds from now, unless the timer is cancelled first."""

    async def sleep(self, delay: float) -> None:
        """Return `delay` seconds from now."""


class SystemClock:
    """The real clock, on the running event loop's timers."""

    def monotonic(self) -> float:
        return time.monotonic()

    def time(self) -> float:
        return time.time()

    def boottime_ns(self) -> int:
        return time.clock_gettime_ns(time.CLOCK_BOOTTIME)  # Linux: a1's monotonic clock leaves suspension out

    def call_later(self, delay: float, callback: Callable[[], object]) -> Timer:
        return asyncio.get_running_loop().call_later(delay, callback)

    async def sleep(self, delay: float) -> None:
        await asyncio.sleep(delay)


class ControllerTime:
    """The controller's time (P.1.6), in whole microseconds since the Unix epoch.

    At the start of a process the wall clock is read once and the later of that and the journal's last
    reading is taken. From then on the time that passed by `boottime_ns` is added. So it never goes
    back, survives a restart and a reboot, counts a suspension and compares with a stored expiry.
    """

    def __init__(self, clock: Clock, last: int = 0) -> None:
        """`last` is the journal's last reading, 0 for a journal that has none."""
        self._clock = clock
        # the wall clock first: a suspension between the two readings then puts this time behind, so
        # that an expiry comes late and never early
        wall = int(clock.time() * 1_000_000)
        self._since = clock.boottime_ns()
        self._start = max(wall, last)

    def now(self) -> int:
        if not seam.enabled("controller_time"):
            return int(self._clock.time() * 1_000_000)
        return self._start + (self._clock.boottime_ns() - self._since) // 1_000

    def call_at(self, expiry: int, callback: Callable[[], object]) -> Timer:
        """Run `callback` once, when `now()` has reached `expiry` and never before, unless the timer is
        cancelled first."""
        return _Expiry(self, self._clock, expiry, callback)


class _Expiry:
    """A timer set to the difference, which reads the time again each time it fires."""

    def __init__(self, time_: ControllerTime, clock: Clock, expiry: int, callback: Callable[[], object]) -> None:
        self._time = time_
        self._clock = clock
        self._expiry = expiry
        self._callback = callback
        self._arm(expiry - time_.now())

    def _arm(self, left: int) -> None:
        self._timer = self._clock.call_later(min(max(left, 0) / 1_000_000, WAKE_CHECK), self._check)

    def _check(self) -> None:
        if (left := self._expiry - self._time.now()) > 0:
            self._arm(left)
        else:
            self._callback()

    def cancel(self) -> None:
        self._timer.cancel()
