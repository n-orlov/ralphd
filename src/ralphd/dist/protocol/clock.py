"""The clock the controller and the worker take as a constructor argument (PRD Decision 2).

Everything timed (heartbeats and their deadlines, the handshake timeout, backoff, retransmission and
the times the disconnect history records) goes through a `Clock`, never through `time` or the event
loop's timers directly. `SystemClock` is the real one, wired by `__main__`; tests inject the fake
clock of `ralphd.testing.distfake.clock`.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Protocol


class Timer(Protocol):
    def cancel(self) -> None:
        """Do not run the callback. Cancelling a fired or cancelled timer does nothing."""


class Clock(Protocol):
    def monotonic(self) -> float:
        """Seconds that never go backwards, for deadlines and intervals."""

    def time(self) -> float:
        """Seconds since the Unix epoch, for a time an operator reads. Never for a deadline."""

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

    def call_later(self, delay: float, callback: Callable[[], object]) -> Timer:
        return asyncio.get_running_loop().call_later(delay, callback)

    async def sleep(self, delay: float) -> None:
        await asyncio.sleep(delay)
