"""The shared event-wait helper (tests/event_wait.py), on a fake clock.

Nothing here sleeps for real: the fake sleep advances the fake clock, so a
helper that waited out a fixed deadline instead of returning at its event
shows up as fake time spent past the event.
"""

from __future__ import annotations

import pytest

from tests import event_wait
from tests.event_wait import (
    BASE_BOUND_S,
    SCALE_ENV,
    wait_bound,
    wait_for_event,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def test_the_helper_returns_at_its_event_and_not_at_its_deadline():
    clock = FakeClock()
    started = clock.now
    event_at = started + 3.0

    def check():
        return {"killed": True} if clock.now >= event_at else None

    got = wait_for_event(check, what="event", clock=clock, sleep=clock.sleep)
    assert got == {"killed": True}
    spent = clock.now - started
    assert spent < 3.0 + event_wait.POLL_INTERVAL_S + 1e-6, spent
    assert spent < wait_bound() / 10, "waited out (a large part of) the bound"


def test_an_event_that_is_already_there_costs_no_wait():
    clock = FakeClock()
    assert wait_for_event(lambda: "x", what="event", clock=clock, sleep=clock.sleep) == "x"
    assert clock.sleeps == []


def test_a_falsy_but_present_value_is_an_event():
    clock = FakeClock()
    assert wait_for_event(dict, what="event", clock=clock, sleep=clock.sleep) == {}
    assert clock.sleeps == []


def test_an_event_that_never_comes_raises_at_the_bound_naming_what():
    clock = FakeClock()
    started = clock.now
    with pytest.raises(TimeoutError, match="supervisor never finished"):
        wait_for_event(lambda: None, what="supervisor never finished", bound=7.0,
                       clock=clock, sleep=clock.sleep)
    assert clock.now - started == pytest.approx(7.0)


def test_the_last_check_runs_at_the_deadline():
    clock = FakeClock()
    started = clock.now
    got = wait_for_event(lambda: "late" if clock.now >= started + 2.0 else None,
                         what="event", bound=2.0, clock=clock, sleep=clock.sleep)
    assert got == "late"


def test_the_default_bound_is_at_most_sixty_seconds_on_a_fast_agent():
    assert BASE_BOUND_S == 60.0
    assert wait_bound({}) == 60.0
    assert wait_bound({SCALE_ENV: "1"}) <= 60.0


def test_the_bound_scales_from_the_one_environment_value():
    assert wait_bound({SCALE_ENV: "2.5"}) == pytest.approx(150.0)
    assert wait_bound({SCALE_ENV: "0.5"}) == pytest.approx(30.0)


@pytest.mark.parametrize("raw", ["", "fast", "0", "-3", "nan-ish"])
def test_a_bad_scale_falls_back_to_one(raw):
    assert wait_bound({SCALE_ENV: raw}) == 60.0


def test_the_default_wait_uses_the_scaled_bound(monkeypatch):
    monkeypatch.setenv(SCALE_ENV, "0.1")
    clock = FakeClock()
    started = clock.now
    with pytest.raises(TimeoutError):
        wait_for_event(lambda: None, what="event", clock=clock, sleep=clock.sleep)
    assert clock.now - started == pytest.approx(6.0)
