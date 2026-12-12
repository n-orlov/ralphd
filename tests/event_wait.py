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


def settle(seconds: float, *, sleep: Callable[[float], None] = time.sleep) -> None:
    """Pause for `seconds` of real time, for a test that must see something NOT happen.

    An absence has no event to wait on, so the pause is the proof's own grace window. It
    lives here, with the other real-clock reads, so a test module below e2e carries none
    (the fake-clock ratchet) and the unit boundary has one clock adapter to allow.
    """
    sleep(seconds)


async def tick(
    seconds: float = POLL_INTERVAL_S,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """One poll interval of an async test that watches a task from the outside.

    The loop that polls a run's status while the run's own task makes progress has no event
    to await, so its pause is this one. It lives here, with the other real-clock reads, so a
    test module below e2e carries no `asyncio.sleep` of its own (the fake-clock ratchet).
    """
    await sleep(seconds)
