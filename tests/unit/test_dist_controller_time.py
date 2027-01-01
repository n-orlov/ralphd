"""The controller's time (P.1.6): a stored expiry is due when the time has passed by it, never earlier."""

from __future__ import annotations

import types

import pytest

from ralphd.dist.protocol import clock as real_clock
from ralphd.dist.protocol.clock import WAKE_CHECK, ControllerTime
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed.item_cpu import cpu_time  # noqa: F401

SECOND = 1_000_000  # controller time is in whole microseconds
GRACE = 1800 * SECOND
EPOCH = 2_000_000_000.0


def expiring(time_: ControllerTime, expiry: int) -> list[int]:
    """A timer for `expiry`; the list gets the reading at which it ran."""
    ran: list[int] = []
    time_.call_at(expiry, lambda: ran.append(time_.now()))
    return ran


def due_after(clock: FakeClock, time_: ControllerTime, expiry: int, seconds: float) -> None:
    """`expiry` comes exactly `seconds` of the running clock from now."""
    ran = expiring(time_, expiry)
    clock.advance(seconds - 0.001)
    assert ran == [] and time_.now() < expiry
    clock.advance(0.001)
    assert ran == [expiry] and time_.now() == expiry


def test_it_is_the_wall_clock_at_the_start_and_then_what_has_passed():
    clock = FakeClock(start=500.0, epoch=EPOCH)
    time_ = ControllerTime(clock)
    assert time_.now() == int(EPOCH) * SECOND
    clock.advance(12.5)
    assert time_.now() == int(EPOCH) * SECOND + 12_500_000


@pytest.mark.parametrize("down", [600, 1800, 7200])
def test_a_restart_after_a_reboot_keeps_the_expiry(down):
    before = FakeClock(start=90_000.0, epoch=EPOCH)
    first = ControllerTime(before)
    expiry, last = first.now() + GRACE, first.now()

    # the machine's clocks that only run since the boot begin again
    clock = FakeClock(start=1.0, epoch=EPOCH + down)
    time_ = ControllerTime(clock, last)

    assert time_.now() == last + down * SECOND
    if down < 1800:
        due_after(clock, time_, expiry, 1800 - down)
    else:
        ran = expiring(time_, expiry)
        clock.advance(0)
        assert ran == [last + down * SECOND]


@pytest.mark.parametrize("behind", [1, 3600, 10**8])
def test_a_wall_clock_behind_the_last_reading_does_not_take_the_time_back(behind):
    last = int(EPOCH) * SECOND
    clock = FakeClock(epoch=EPOCH - behind)
    time_ = ControllerTime(clock, last)

    assert time_.now() == last
    due_after(clock, time_, last + GRACE, 1800)


def test_a_wall_clock_ahead_of_the_last_reading_is_taken():
    last = int(EPOCH) * SECOND
    clock = FakeClock(epoch=EPOCH + 1000)
    time_ = ControllerTime(clock, last)

    assert time_.now() == last + 1000 * SECOND
    due_after(clock, time_, last + GRACE, 800)


class SteppedWall(FakeClock):
    """A wall clock that somebody sets while the process runs."""

    step = 0.0

    def time(self) -> float:
        return super().time() + self.step


@pytest.mark.parametrize("step", [-7200.0, 7200.0])
def test_the_wall_clock_is_read_once(step):
    clock = SteppedWall(epoch=EPOCH)
    time_ = ControllerTime(clock)
    clock.step = step

    assert time_.now() == int(EPOCH) * SECOND
    due_after(clock, time_, time_.now() + GRACE, 1800)


def test_a_suspension_past_a_pending_expiry_is_seen_after_the_wake():
    clock = FakeClock(epoch=EPOCH)
    time_ = ControllerTime(clock)
    expiry = time_.now() + GRACE
    ran = expiring(time_, expiry)
    clock.advance(10)

    clock.suspend(3600)
    assert ran == []  # the timers stood still
    clock.advance(WAKE_CHECK)

    assert len(ran) == 1 and expiry <= ran[0] <= expiry - GRACE + (10 + 3600 + int(WAKE_CHECK)) * SECOND


def test_a_suspension_short_of_a_pending_expiry_counts_towards_it():
    clock = FakeClock(epoch=EPOCH)
    time_ = ControllerTime(clock)
    expiry = time_.now() + GRACE
    ran = expiring(time_, expiry)

    clock.suspend(1000)
    clock.advance(799.999)
    assert ran == []
    clock.advance(0.001)

    assert ran == [expiry]


def test_a_reading_after_a_suspension_survives_a_restart_right_after_it():
    clock = FakeClock(epoch=EPOCH)
    time_ = ControllerTime(clock)
    clock.suspend(3600)
    noticed = time_.now()
    assert noticed == (int(EPOCH) + 3600) * SECOND

    # the restart finds the wall clock still where it was before the machine slept
    clock = FakeClock(epoch=EPOCH)
    time_ = ControllerTime(clock, noticed)

    assert time_.now() == noticed
    due_after(clock, time_, noticed + GRACE, 1800)


class SleepsBetweenTheReadings(FakeClock):
    """The machine is suspended once, right after the first of the start's two readings."""

    slept = False

    def _sleep_once(self) -> None:
        if not self.slept:
            self.slept = True
            self.suspend(3600)

    def time(self) -> float:
        read = super().time()
        self._sleep_once()
        return read

    def boottime_ns(self) -> int:
        read = super().boottime_ns()
        self._sleep_once()
        return read


def test_a_suspension_in_the_middle_of_the_start_never_makes_an_expiry_early():
    clock = SleepsBetweenTheReadings(epoch=EPOCH)
    time_ = ControllerTime(clock)
    true_now = int(EPOCH + 3600) * SECOND

    assert clock.slept and time_.now() <= true_now


class EarlyTimers(FakeClock):
    """Timers that fire before the time they were set for."""

    def call_later(self, delay, callback):
        return super().call_later(delay / 2, callback)


def test_a_timer_that_fires_early_reads_the_time_again():
    clock = EarlyTimers(epoch=EPOCH)
    time_ = ControllerTime(clock)
    expiry = time_.now() + 4 * SECOND
    ran = expiring(time_, expiry)

    clock.advance(3.9)
    assert ran == []
    clock.advance(0.2)

    assert len(ran) == 1 and ran[0] >= expiry


def test_a_cancelled_expiry_never_runs_and_leaves_no_timer():
    clock = FakeClock(epoch=EPOCH)
    time_ = ControllerTime(clock)
    ran: list[int] = []
    timer = time_.call_at(time_.now() + GRACE, lambda: ran.append(1))
    clock.advance(100)

    timer.cancel()

    assert clock.next_deadline() is None
    clock.suspend(3600)
    clock.advance(3600)
    assert ran == []


def test_the_system_clock_counts_suspension(monkeypatch):
    asked: list[int] = []
    boot = object()

    def clock_gettime_ns(which):
        asked.append(which)
        return 123

    monkeypatch.setattr(real_clock, "time",
                        types.SimpleNamespace(clock_gettime_ns=clock_gettime_ns, CLOCK_BOOTTIME=boot))

    assert real_clock.SystemClock().boottime_ns() == 123
    assert asked == [boot]
