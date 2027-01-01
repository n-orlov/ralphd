"""R4.4: a parked run reminds in a doubling series.

Everything is driven on a fake clock: `_now_epoch` and the `_wait_pause_event`
seam move together, so days pass without a sleep.
"""

from __future__ import annotations

import asyncio

import pytest

from ralphd.cli import callbacks_reader
from ralphd.cli.callbacks_store import Run
from ralphd.engine import state
from tests.component.engine.test_confirm_last_cure_pass import (
    _parked as _last_round_park)
from tests.component.engine.test_input_timeout import (
    MIN, T0, FakeClock, _events, _parked, _run_paused)
from tests.component.judges.test_rejection_ladder import _make, _status
from tests.event_wait import scaled
from tests.parklib import ParkedRun, task

DAY = 24 * 60 * MIN


class EngineDies(BaseException):
    """No `Exception`: the engine would turn one into a failed run."""


def _record(sup, clock) -> list[float]:
    """The fake-clock times of the `input.reminder` events from now on."""
    times: list[float] = []
    emit = sup.run.emit

    def recording(type_, **fields):
        if type_ == "input.reminder":
            times.append(clock.t)
        return emit(type_, **fields)
    sup.run.emit = recording
    return times


def _wait_until(sup, clock, end: float, then) -> None:
    """Move the clock through each wait; from `end` on call `then`."""
    async def wait(timeout_s: float) -> bool:
        assert 0 < timeout_s <= sup._INPUT_WAIT_SLICE_S
        clock.t += timeout_s
        if clock.t >= end:
            then()
        return sup._pause.is_set()
    sup._wait_pause_event = wait


def _dead_end_park(tmp_path, **cfg):
    clock = FakeClock()
    sup = _make(tmp_path, "review", **cfg)
    clock.install(sup)
    sup._park_for_dead_end("unreachable", ["002"])
    assert _status(sup)["state"] == "awaiting_input"
    return sup, clock


def test_the_gaps_double_from_the_input_timeout_up_to_a_day(tmp_path):
    sup, clock = _dead_end_park(tmp_path)
    times = _record(sup, clock)
    _wait_until(sup, clock, T0 + 4 * DAY, sup.answer)

    _run_paused(sup)

    minutes = [(t - T0) / MIN for t in [T0, *times]]
    gaps = [b - a for a, b in zip(minutes, minutes[1:])]
    assert gaps == [60, 120, 240, 480, 960, 1440, 1440]
    question_ids = {e["questionId"] for e in _events(sup, "input.parked")}
    assert len(question_ids) == 1
    assert [e["items"] for e in _events(sup, "input.reminder")] == [
        list(question_ids)] * len(times)


def test_a_timeout_of_zero_reminds_once_a_day(tmp_path):
    sup, clock = _dead_end_park(tmp_path, input_timeout_min=0)
    times = _record(sup, clock)
    _wait_until(sup, clock, T0 + 7 * DAY + MIN, sup.answer)

    _run_paused(sup)

    assert times == [T0 + day * DAY for day in range(1, 8)]
    assert not _events(sup, "input.timed_out")


def test_a_fractional_timeout_still_doubles_each_gap(tmp_path):
    sup, clock = _dead_end_park(tmp_path, input_timeout_min=10.025)
    times = _record(sup, clock)
    _wait_until(sup, clock, T0 + 80 * MIN, sup.answer)

    _run_paused(sup)

    assert times == [T0 + 601, T0 + 3 * 601, T0 + 7 * 601]


@pytest.mark.parametrize("timeout_min", [10, 10.025, 10.99, 0.5, 0.001])
def test_a_park_with_an_expiry_is_reminded_before_it_lapses(
        tmp_path, timeout_min):
    sup, clock = _parked(tmp_path, input_timeout_min=timeout_min)
    expiry = state.input_expiry_epoch(_status(sup)["inputQuestion"])
    times = _record(sup, clock)

    _run_paused(sup)

    assert times == [expiry]
    assert [e["type"] for e in state.read_events(sup.run.root)
            if e["type"] in ("input.reminder", "input.timed_out")] == [
                "input.reminder", "input.timed_out"]


def test_time_passing_while_the_engine_looks_skips_no_reminder(tmp_path):
    """The clock crosses the expiry between two readings of one turn."""
    sup, clock = _parked(tmp_path, input_timeout_min=10)
    step = 0.25
    crossed = []

    def reading() -> float:
        clock.t += step
        return clock.t
    sup._now_epoch = reading

    async def wait(timeout_s: float) -> bool:
        # back one step short of the expiry: the next reading but one is at it
        end = min(clock.t + timeout_s, T0 + 600 - 2 * step)
        crossed.append(end)
        clock.t = max(clock.t, end)
        return sup._pause.is_set()
    sup._wait_pause_event = wait

    _run_paused(sup)

    assert crossed[-1] == T0 + 600 - 2 * step
    assert len(_events(sup, "input.timed_out")) == 1
    assert len(_events(sup, "input.reminder")) == 1


def test_a_question_that_replaces_the_parked_one_starts_a_new_series(tmp_path):
    sup = _last_round_park(tmp_path, "review")
    times = _record(sup, sup._test_clock)
    sup.set_cure_pass_ceiling(1)      # replaced at its expiry by a second park

    _run_paused(sup)

    assert times == [T0 + 60 * MIN, T0 + 120 * MIN]
    assert [e["items"] for e in _events(sup, "input.reminder")] == [
        [e["questionId"]] for e in _events(sup, "input.parked")]


def test_a_park_waited_out_at_the_boundary_reminds_too(tmp_path):
    sup, clock = _dead_end_park(tmp_path)
    times = _record(sup, clock)
    _wait_until(sup, clock, T0 + 200 * MIN, sup.answer)

    asyncio.run(asyncio.wait_for(sup._gate(), scaled(30)))

    assert times == [T0 + 60 * MIN, T0 + 180 * MIN]
    assert "reminderSeries" not in _status(sup), "the answer ends the series"


def test_an_operator_pause_has_no_reminder(tmp_path):
    sup = _make(tmp_path, "review")
    clock = FakeClock().install(sup)
    sup.pause()
    waited = []

    async def go():
        gate = asyncio.ensure_future(sup._gate())
        await asyncio.sleep(0)
        waited.append(clock.waits[:])
        sup.resume()
        await gate
    asyncio.run(asyncio.wait_for(go(), scaled(30)))

    assert waited == [[]] and not _events(sup, "input.reminder")


@pytest.mark.parametrize("first_min, moved_to_min, reminded_min", [
    (60, 300, 300), (600, 30, 30), (0, 45, 45)])
def test_a_live_timeout_change_moves_a_first_reminder_not_yet_sent(
        tmp_path, first_min, moved_to_min, reminded_min):
    sup, clock = _dead_end_park(tmp_path, input_timeout_min=first_min)
    times = _record(sup, clock)

    async def wait(timeout_s: float) -> bool:
        if not clock.waits:
            sup.set_input_timeout_min(moved_to_min)
        clock.waits.append(timeout_s)
        clock.t += timeout_s
        if times:
            sup.answer()
        return sup._pause.is_set()
    sup._wait_pause_event = wait

    _run_paused(sup)

    assert times == [T0 + reminded_min * MIN]


def _stuck_run(tmp_path, monkeypatch, capsys) -> ParkedRun:
    return ParkedRun(tmp_path, monkeypatch, capsys,
                     [task("001", "failed"), task("002", "pending", "001")])


def _engine_run(run: ParkedRun, clock: FakeClock, end: float, then):
    clock.install(run.sup)
    times = _record(run.sup, clock)
    _wait_until(run.sup, clock, end, then)
    with pytest.raises(EngineDies):
        asyncio.run(asyncio.wait_for(run.sup._run_job_core(), scaled(15)))
    return times


def _die():
    raise EngineDies


@pytest.mark.parametrize("back_min, reminded_min", [
    # back in the middle of the gap that ends at 420
    (300, [420, 900]),
    # back after 420 and 900 fell due: one reminder, and the gap runs from then
    (2000, [2000, 2480])])
def test_the_series_goes_on_after_a_restart_and_a_later_park_starts_anew(
        tmp_path, monkeypatch, capsys, back_min, reminded_min):
    run = _stuck_run(tmp_path, monkeypatch, capsys)
    clock = FakeClock()
    before = _engine_run(run, clock, T0 + 200 * MIN, _die)
    assert before == [T0 + 60 * MIN, T0 + 180 * MIN]

    run.restart()
    clock.t = T0 + back_min * MIN
    answered = []

    def answer_once_then_die():
        if answered:
            _die()
        answered.append(clock.t)
        run.sup.answer()          # what waits still waits: a second park

    clock.install(run.sup)
    times = _record(run.sup, clock)

    async def wait(timeout_s: float) -> bool:
        clock.t += timeout_s
        if not answered and len(times) == len(reminded_min):
            answer_once_then_die()
        elif answered and len(times) == len(reminded_min) + 2:
            _die()
        return run.sup._pause.is_set()
    run.sup._wait_pause_event = wait

    with pytest.raises(EngineDies):
        asyncio.run(asyncio.wait_for(run.sup._run_job_core(), scaled(15)))

    assert times[:2] == [T0 + m * MIN for m in reminded_min]
    [answered_at] = answered
    assert times[2:] == [answered_at + 60 * MIN, answered_at + 180 * MIN]
    first, second = [e["questionId"] for e in run.events("input.parked")]
    assert [e["items"] for e in run.events("input.reminder")] == (
        [[first]] * 4 + [[second]] * 2)


def test_each_reminder_is_one_wake_that_names_the_park(
        tmp_path, monkeypatch, capsys):
    run = _stuck_run(tmp_path, monkeypatch, capsys)
    _engine_run(run, FakeClock(), T0 + 100 * MIN, _die)

    assert run.wakes() == [("input_needed", "unreachable_tasks"),
                           ("input_needed", "reminder")]
    reading = callbacks_reader.read_run(
        Run.at(run.ctl.registry, run.id), callbacks_reader.Position(),
        launches=[{"id": "launch-1", "offset": 0}])
    reminder = reading.events[-1]
    question = run.sup.run.read_status()["inputQuestion"]
    assert callbacks_reader.event_object(
        Run.at(run.ctl.registry, run.id), reminder)["items"] == [
            question["questionId"]]


def test_a_park_an_older_engine_wrote_is_named_and_reminded_once(tmp_path):
    sup, clock = _dead_end_park(tmp_path)
    question = _status(sup)["inputQuestion"]
    del question["questionId"]
    sup.run.update_status(inputQuestion=question)
    clock.t = T0 + 10 * DAY
    times = _record(sup, clock)
    _wait_until(sup, clock, T0 + 10 * DAY + 10 * MIN, sup.answer)

    _run_paused(sup)

    assert times == [T0 + 10 * DAY]
    [event] = _events(sup, "input.reminder")
    assert event["items"] == [state.waiting_item_id(question)]
    assert len(event["items"][0]) == 12
