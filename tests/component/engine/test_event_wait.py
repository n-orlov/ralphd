"""The shared event-wait helper (tests/event_wait.py), on a fake clock.

Nothing here sleeps for real: the fake sleep advances the fake clock, so a
helper that waited out a fixed deadline instead of returning at its event
shows up as fake time spent past the event.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import os
from types import SimpleNamespace

import pytest

from tests import event_wait
from tests.event_wait import (
    BASE_BOUND_S,
    SCALE_ENV,
    HeldCap,
    StatusWatch,
    scaled,
    wait_bound,
    wait_for_event,
    wait_for_event_async,
)
from tests.hermetic_probe import run_planted

pytest_plugins = ["pytester"]

# What this pytest process was started with, read at collection (before any fixture runs).
STARTED_WITH = os.environ.get(SCALE_ENV, "")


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

    # the coroutine form is the same wait, yielding to the loop instead of sleeping
    async_clock = FakeClock()
    yielded: list[float] = []

    async def pause(seconds: float) -> None:
        yielded.append(seconds)
        async_clock.sleep(seconds)
        await asyncio.sleep(0)

    got = asyncio.run(wait_for_event_async(
        lambda: "up" if async_clock.now >= 1002.0 else None, what="event", clock=async_clock, sleep=pause))
    assert got == "up" and yielded and async_clock.now < 1002.0 + event_wait.POLL_INTERVAL_S + 1e-6
    with pytest.raises(TimeoutError, match="never came"):
        asyncio.run(wait_for_event_async(lambda: None, what="never came", bound=4.0, clock=async_clock, sleep=pause))

    # the async twin, `StatusWatch`, reads no clock at all: it wakes on the status publication
    # it waits for, sees every publication (not a sample), and returns None when the driven
    # task ends first
    class FakeRun:
        def __init__(self) -> None:
            self.status: dict = {}

        def update_status(self, **patch):
            self.status = {**self.status, **patch}
            return self.status

    run = FakeRun()
    watch = StatusWatch(run)

    async def subject(states):
        for name in states:
            run.update_status(state=name)
            await asyncio.sleep(0)

    async def drive():
        task = asyncio.ensure_future(subject(["running", "paused", "running", "awaiting_input"]))
        parked = await watch.until(lambda s: s.get("state") == "awaiting_input", task)
        await task
        never = await watch.until(lambda s: s.get("state") == "failed",
                                  asyncio.ensure_future(subject(["running"])))
        return parked, never

    parked, never = asyncio.run(drive())
    assert parked == {"state": "awaiting_input"}
    assert never is None
    assert [s["state"] for s in watch.states("paused", "awaiting_input")] == [
        "paused", "awaiting_input"]
    assert len(watch.published) == 5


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


def _under_a_held_cap(monkeypatch, check, agent):
    """What a runner's cap wait of 0.01 s returns for `agent`, with the cap held until `check`."""
    cap = HeldCap(monkeypatch, SimpleNamespace(asyncio=asyncio), 0.01, check, what="the agent's start")

    async def go():
        task = asyncio.ensure_future(agent())
        done, _ = await asyncio.wait({task}, timeout=0.01)
        task.cancel()
        return bool(done)

    return cap, asyncio.run(go())


def test_a_held_cap_starts_only_once_its_event_has_happened(monkeypatch):
    answers = [None, None, True]
    left = list(answers)
    cap, finished = _under_a_held_cap(monkeypatch, lambda: left.pop(0), asyncio.Event().wait)
    assert left == [], "the cap fired before the event it counts from"
    assert not finished and cap.since_armed() >= 0.01


def test_a_held_cap_does_not_wait_for_the_event_of_an_agent_that_has_ended(monkeypatch):
    async def dead_agent():
        return None

    _, finished = _under_a_held_cap(monkeypatch, lambda: None, dead_agent)
    assert finished


def test_the_default_bound_is_at_most_sixty_seconds_on_a_fast_agent():
    assert BASE_BOUND_S == 60.0
    assert wait_bound({}) == 60.0
    assert wait_bound({SCALE_ENV: "1"}) <= 60.0


def test_the_bound_scales_from_the_one_environment_value():
    assert wait_bound({SCALE_ENV: "2.5"}) == pytest.approx(150.0)
    assert wait_bound({SCALE_ENV: "0.5"}) == pytest.approx(30.0)


def test_a_client_timeout_scales_and_is_unchanged_on_a_fast_agent():
    assert scaled(5, {SCALE_ENV: "3"}) == pytest.approx(15.0)
    assert scaled(5, {}) == 5.0
    assert scaled(5, {SCALE_ENV: "fast"}) == 5.0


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
# RALPHD_* name from the test's environment. The planted tests run under that fixture in this
# process. "pytest started with the value set" is reproduced by importing a FRESH copy of
# tests/event_wait.py under that environment (what the process's own first import does) and
# installing the value it captured into the live module with monkeypatch, which restores the
# live module's own value afterwards. Nothing here reloads the live module from outside a
# planted test: a reload while the fixture hides the name used to overwrite the process's
# value for every later wait in the process.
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


def _fresh_import_scale(monkeypatch, raw):
    """What tests/event_wait.py captures when its first import runs with `raw` as the
    process's value (None: unset). A separate module object, so the live one is untouched."""
    if raw is None:
        monkeypatch.delenv(SCALE_ENV, raising=False)
    else:
        monkeypatch.setenv(SCALE_ENV, raw)
    spec = importlib.util.spec_from_file_location("_fresh_event_wait", event_wait.__file__)
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    monkeypatch.delenv(SCALE_ENV, raising=False)
    return fresh._PROCESS_SCALE


def _planted_under(pytester, monkeypatch, raw, body, where="tests/component/engine/test_planted_wait.py"):
    monkeypatch.setattr(event_wait, "_PROCESS_SCALE", _fresh_import_scale(monkeypatch, raw))
    return run_planted(pytester, where, body)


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


def test_the_first_import_captures_the_process_value(monkeypatch):
    assert _fresh_import_scale(monkeypatch, "1.75") == "1.75"
    assert _fresh_import_scale(monkeypatch, None) == ""
    assert SCALE_ENV not in os.environ


# The rule behind cure 01-11: once the process's value is captured, nothing a test does under the
# hermetic fixture (reload the helper, set and drop its own value) loses it for a LATER wait,
# and the actual supervisor wait (`_wait_for_supervisor`) consumes it. The planted module runs
# its tests in file order, in this process, through the real fixture. The supervisor probe runs
# on a fake clock: the fake sleep advances it, and the stub supervisor's marker lands at 63 s,
# past the fast-agent 60 s bound and inside the 105 s bound a 1.75 scale gives.
PLANTED_SURVIVES = """
import importlib
import json
import os

import pytest

from tests import event_wait
from tests.event_wait import SCALE_ENV, wait_bound
import tests.component.cli.test_cli_start_nodetach as nodetach


def test_1_a_reload_under_the_fixture_keeps_the_process_value(hermetic_environment):
    assert SCALE_ENV not in os.environ
    before = wait_bound
    importlib.reload(event_wait)
    assert SCALE_ENV not in os.environ, "the reload put the ambient value back"
    assert event_wait.wait_bound() == {bound}
    assert before() == {bound}, "a binding taken before the reload lost the value"


def test_2_a_value_the_test_sets_itself_wins_then_goes(hermetic_environment, monkeypatch):
    monkeypatch.setenv(SCALE_ENV, "3")
    assert wait_bound() == 180.0
    monkeypatch.delenv(SCALE_ENV)
    assert wait_bound() == {bound}


def test_3_the_override_did_not_stick(hermetic_environment):
    assert SCALE_ENV not in os.environ
    assert wait_bound() == {bound}


def _probe(tmp_path, monkeypatch, marker_at):
    class Clock:
        now = 1000.0
    start = Clock.now
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    def sleep(seconds):
        Clock.now += seconds
        if Clock.now - start >= marker_at:
            (run_dir / ".stub-supervisor-done").write_text(json.dumps({{"at": Clock.now - start}}))

    kw = nodetach.wait_for_event.__kwdefaults__
    monkeypatch.setitem(kw, "clock", lambda: Clock.now)
    monkeypatch.setitem(kw, "sleep", sleep)
    monkeypatch.setitem(kw, "interval", 1.0)
    return nodetach._wait_for_supervisor(run_dir)


def test_4_the_supervisor_wait_consumes_the_process_value(hermetic_environment, tmp_path, monkeypatch):
    assert SCALE_ENV not in os.environ
    if {bound} > 63:
        assert _probe(tmp_path, monkeypatch, 63.0)["at"] == pytest.approx(63.0)
    else:
        with pytest.raises(TimeoutError, match="waited {bound:g}s"):
            _probe(tmp_path, monkeypatch, 63.0)


def test_5_and_hangs_cost_exactly_that_bound(hermetic_environment, tmp_path, monkeypatch):
    with pytest.raises(TimeoutError, match="waited {bound:g}s"):
        _probe(tmp_path, monkeypatch, {bound} + 30.0)
"""


@pytest.mark.parametrize(
    ("raw", "bound"),
    [
        ("1.75", 105.0),  # the value the review probe used
        ("1", 60.0),  # a fast agent: the marker at 63 s is past its 60 s bound
        ("2.75", 165.0),  # a slow class
        (None, 60.0),  # unset
    ],
)
def test_the_process_value_survives_a_reload_and_an_override_and_reaches_the_supervisor_wait(
        pytester, monkeypatch, raw, bound):
    result = _planted_under(pytester, monkeypatch, raw, PLANTED_SURVIVES.format(bound=bound),
                            where="tests/component/engine/test_planted_survives.py")
    result.assert_outcomes(passed=5)
    assert SCALE_ENV not in os.environ


def test_the_planted_tests_left_this_process_its_own_value():
    """Runs after the planted modules above (file order, one xdist worker per file): what
    pytest itself started with still reaches the helper, which is exactly what a CI shard that
    exports the scale for its agent class relies on."""
    assert event_wait._PROCESS_SCALE == STARTED_WITH
    assert SCALE_ENV not in os.environ
    assert wait_bound() == BASE_BOUND_S * event_wait.wait_scale({SCALE_ENV: STARTED_WITH})
