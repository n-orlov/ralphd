"""Wait for an event a test's subject will produce, without waiting out a
fixed deadline.

`wait_for_event` polls a check at a short fixed interval and returns the moment
the check yields a value: a test that waits on its event takes as long as the
event does, and the bound is only what a hung subject costs. The outer bound is
`BASE_BOUND_S` (60 s) times the one environment value `RALPHD_TEST_WAIT_SCALE`,
which CI sets per agent class (1 on a fast agent, so a fast agent's bound is
never above 60 s). An unset, unparsable or non-positive value is 1.

The hermetic fixture (tests/conftest.py) removes every `RALPHD_*` name from a test's
environment, this one included, so the process's own value is read once at import
(tests/conftest.py imports this module before any fixture runs) and `wait_scale()`
falls back to it when the test's environment does not carry the name. The fixture still
hides the variable from the test and from the processes it spawns: nothing is put back.
A reload of this module keeps the value the first import read, so a reload under the
fixture cannot drop it for the rest of the process.

`StatusWatch` is the clockless wait of an async test that drives the engine's task: it
wakes on the run's own status publications, not on a poll interval.

The clock and the sleep are parameters, so the helper's own component test
(tests/component/engine/test_event_wait.py) runs on a fake clock and never
sleeps for real.
"""

from __future__ import annotations

import asyncio
import math
import os
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import TypeVar

T = TypeVar("T")

BASE_BOUND_S = 60.0
POLL_INTERVAL_S = 0.05
SCALE_ENV = "RALPHD_TEST_WAIT_SCALE"

# A job deadline that has already passed, as plain numbers, for a test that hands the engine a spent
# wall clock without reading the clock itself. `LoopSupervisor.deadline` is a `time.monotonic()` value
# (seconds since boot, so always above this one) and `_deadline_epoch` its wall-clock twin (seconds
# since 1970, so always above this one).
EXPIRED_DEADLINE = 0.0
EXPIRED_DEADLINE_EPOCH = 1.0

# What CI (or the developer) started pytest with, taken before any fixture can drop it.
# Taken ONCE per module object: `importlib.reload` re-runs this file in the same namespace,
# and a reload under the hermetic fixture (which hides the name) used to overwrite the
# process's value with "" for every later wait in the process, including the bindings
# other modules took at import. A reload keeps what the first import read.
try:
    _PROCESS_SCALE  # noqa: B018  (defined: this is a reload)
except NameError:
    _PROCESS_SCALE = os.environ.get(SCALE_ENV, "")


def wait_scale(env: Mapping[str, str] | None = None) -> float:
    if env is None:
        raw = os.environ.get(SCALE_ENV, _PROCESS_SCALE)
    else:
        raw = env.get(SCALE_ENV, "")
    try:
        scale = float(raw)
    except ValueError:
        return 1.0
    return scale if scale > 0 and math.isfinite(scale) else 1.0


def wait_bound(env: Mapping[str, str] | None = None) -> float:
    """The outer bound of one wait, in seconds."""
    return BASE_BOUND_S * wait_scale(env)


def scaled(seconds: float, env: Mapping[str, str] | None = None) -> float:
    """A test's own client timeout (an HTTP request's, a socket's) at the agent class's scale.

    A literal timeout the test hands a client is a wait like any other: on a slow agent the
    subject answers slower, so it scales with `RALPHD_TEST_WAIT_SCALE` (1 on a fast agent:
    the literal is unchanged there).
    """
    return seconds * wait_scale(env)


def wait_for_event(
    check: Callable[[], T | None],
    *,
    what: str,
    bound: float | None = None,
    interval: float = POLL_INTERVAL_S,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """Return the first non-None value `check` yields.

    Raises TimeoutError naming `what` when `bound` (default `wait_bound()`)
    passes first. `check` is called once more at the deadline, so an event that
    lands during the last sleep is not lost.
    """
    limit = wait_bound() if bound is None else bound
    deadline = clock() + limit
    while True:
        value = check()
        if value is not None:
            return value
        remaining = deadline - clock()
        if remaining <= 0:
            raise TimeoutError(f"{what} (waited {limit:g}s)")
        sleep(min(interval, remaining))


async def wait_for_event_async(
    check: Callable[[], T | None],
    *,
    what: str,
    bound: float | None = None,
    interval: float = POLL_INTERVAL_S,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> T:
    """`wait_for_event` for a coroutine: the same rules, yielding to the loop between checks, so the
    subject running on the same loop keeps going. The clock and the sleep live here, with the other
    real-clock reads, so an async test module below e2e carries none."""
    limit = wait_bound() if bound is None else bound
    deadline = clock() + limit
    while True:
        value = check()
        if value is not None:
            return value
        remaining = deadline - clock()
        if remaining <= 0:
            raise TimeoutError(f"{what} (waited {limit:g}s)")
        await sleep(min(interval, remaining))


class HeldCap:
    """The iteration cap of a runner under test, counted from an event instead of from the spawn.

    A runner counts its cap (`timeout_s`) from the moment it spawned the agent. A test that needs
    the agent to have done something before the cap fires would race the agent's start against
    that literal, and an agent class that starts it slower than the cap loses. `HeldCap` patches
    the `asyncio.wait` of the runner's module: the wait whose timeout is `cap` first waits for
    `check` to yield a value (or for the awaited task to end, so a dead agent is seen at once),
    then runs unchanged with its own timeout. `since_armed()` is the time since that moment.
    """

    def __init__(self, monkeypatch, runner_module, cap: float,
                 check: Callable[[], T | None], *, what: str) -> None:
        self._armed: float | None = None
        real_wait = asyncio.wait

        async def wait(fs, *args, timeout=None, **kw):
            if timeout == cap and self._armed is None:
                await wait_for_event_async(
                    lambda: True if any(f.done() for f in fs) else check(), what=what)
                self._armed = time.monotonic()
            return await real_wait(fs, *args, timeout=timeout, **kw)

        monkeypatch.setattr(runner_module.asyncio, "wait", wait)

    def since_armed(self) -> float:
        assert self._armed is not None, "the runner never waited on the cap this test holds"
        return time.monotonic() - self._armed


def settle(seconds: float, *, sleep: Callable[[float], None] = time.sleep) -> None:
    """Pause for `seconds` of real time, for a test that must see something NOT happen.

    An absence has no event to wait on, so the pause is the proof's own grace window. It
    lives here, with the other real-clock reads, so a test module below e2e carries none
    (the fake-clock ratchet) and the unit boundary has one clock adapter to allow.
    """
    sleep(seconds)


class StatusWatch:
    """Every `status.json` publication of one run, as an event an async test awaits.

    An async test that drives the engine's own task and watches the run from outside has no
    clock to poll: the engine writes `status.json` through one method, `RunDir.update_status`,
    so this wraps that method on the run the supervisor holds and keeps each status it
    publishes. `until` wakes on the publication a predicate accepts, or on the driven task's
    end, and reads no clock and sleeps for nothing. `published` is every status, not a sample
    of them, so a test asserting a state never appeared sees each one the engine wrote.
    """

    def __init__(self, run) -> None:
        self.published: list[dict] = []
        self._wakers: list[Callable[[dict], None]] = []
        publish = run.update_status

        def update_status(**patch):
            status = publish(**patch)
            self.published.append(dict(status))
            for wake in list(self._wakers):
                wake(status)
            return status

        run.update_status = update_status

    def states(self, *names: str) -> list[dict]:
        """The published statuses whose `state` is one of `names`, in order."""
        return [s for s in self.published if s.get("state") in names]

    async def until(self, predicate: Callable[[dict], bool],
                    task: Awaitable | None = None) -> dict | None:
        """The first status `predicate` accepts, published before this call or after it.

        Returns None when `task` (the engine task the test drives) ends first. A status
        published from a worker thread wakes the loop through `call_soon_threadsafe`.
        """
        for status in self.published:
            if predicate(status):
                return status
        loop = asyncio.get_running_loop()
        found: asyncio.Future = loop.create_future()

        def deliver(status: dict) -> None:
            if not found.done():
                found.set_result(status)

        def wake(status: dict) -> None:
            if predicate(status):
                loop.call_soon_threadsafe(deliver, dict(status))

        self._wakers.append(wake)
        try:
            waits = {found} if task is None else {found, asyncio.ensure_future(task)}
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            self._wakers.remove(wake)
        return found.result() if found.done() and not found.cancelled() else None
