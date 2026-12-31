"""The witness of ``controller_time``."""

from __future__ import annotations

import pytest

from ralphd.dist.protocol.clock import ControllerTime
from ralphd.testing.distfake import nominated
from ralphd.testing.distfake.clock import FakeClock

pytestmark = pytest.mark.component

GRACE_SECONDS = 1800


@pytest.mark.parametrize("variant", ["a_wall_clock_set_back"])
def test_guard_controller_time(variant: str) -> None:
    first = ControllerTime(FakeClock(epoch=2_000_000_000.0))
    last = first.now()
    expiry = last + GRACE_SECONDS * 1_000_000

    # the next start finds the machine's wall clock an hour behind the last reading
    clock = FakeClock(epoch=2_000_000_000.0 - 3600)
    due: list[int] = []
    with nominated.transition():
        time_ = ControllerTime(clock, last)
        time_.call_at(expiry, lambda: due.append(time_.now()))
        clock.advance(GRACE_SECONDS)

    assert due == [expiry], "drain: a wall clock set back left a stored expiry undue after its grace had passed"
