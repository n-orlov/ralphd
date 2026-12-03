"""The shared event-wait helper (tests/event_wait.py), on a fake clock.

Nothing here sleeps for real: the fake sleep advances the fake clock, so a
helper that waited out a fixed deadline instead of returning at its event
shows up as fake time spent past the event.
"""

from __future__ import annotations

import importlib
import os

import pytest

from tests import event_wait
from tests.hermetic_probe import run_planted
from tests.event_wait import (
    BASE_BOUND_S,
    SCALE_ENV,
    wait_bound,
    wait_for_event,
)


pytest_plugins = ["pytester"]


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


def test_a_non_finite_scale_falls_back_to_one():
    assert wait_bound({SCALE_ENV: "inf"}) == 60.0
    assert wait_bound({SCALE_ENV: "nan"}) == 60.0


# What CI sets reaches the helper through the REAL autouse hermetic fixture, which removes every
# RALPHD_* name from the test's environment. The planted test runs under that fixture in this
# process; the module is re-imported under the outer environment first, which is what a pytest
# started by CI with the value set does at its own import.
PLANTED_SCALE = """
import os

from tests.event_wait import SCALE_ENV, wait_bound, wait_scale


def test_component_wait_bound_under_the_hermetic_fixture(hermetic_environment):
    assert hermetic_environment is not None
    assert SCALE_ENV not in os.environ, "the fixture put the ambient value back into the test"
    assert wait_scale() == {scale}
    assert wait_bound() == {bound}
"""

PLANTED_OVERRIDE = """
import os

from tests.event_wait import SCALE_ENV, wait_bound


def test_a_value_the_test_sets_itself_wins(hermetic_environment, monkeypatch):
    assert SCALE_ENV not in os.environ
    monkeypatch.setenv(SCALE_ENV, "3")
    assert wait_bound() == 180.0
"""


def _planted_under(pytester, monkeypatch, raw, body):
    if raw is None:
        monkeypatch.delenv(SCALE_ENV, raising=False)
    else:
        monkeypatch.setenv(SCALE_ENV, raw)
    importlib.reload(event_wait)
    try:
        return run_planted(pytester, "tests/component/engine/test_planted_wait.py", body)
    finally:
        monkeypatch.delenv(SCALE_ENV, raising=False)
        importlib.reload(event_wait)


@pytest.mark.parametrize(
    ("raw", "scale", "bound"),
    [
        ("1.25", 1.25, 75.0),  # the value the review probe used
        ("1", 1.0, 60.0),  # a fast agent: never above 60 s
        ("0.5", 0.5, 30.0),
        ("4", 4.0, 240.0),  # a slow class
        ("fast", 1.0, 60.0),
        ("0", 1.0, 60.0),
        ("-2", 1.0, 60.0),
        (None, 1.0, 60.0),
    ],
)
def test_the_configured_scale_reaches_the_helper_under_the_hermetic_fixture(
        pytester, monkeypatch, raw, scale, bound):
    result = _planted_under(pytester, monkeypatch, raw,
                            PLANTED_SCALE.format(scale=scale, bound=bound))
    result.assert_outcomes(passed=1)
    assert SCALE_ENV not in os.environ or raw is None


def test_a_scale_the_test_sets_itself_still_wins_over_the_process_value(pytester, monkeypatch):
    result = _planted_under(pytester, monkeypatch, "1.25", PLANTED_OVERRIDE)
    result.assert_outcomes(passed=1)
