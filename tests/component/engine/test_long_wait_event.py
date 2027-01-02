"""v0.45 D.1/D.2: a run idle for 6 hours in one wait says `long_wait`.

The clock is fake and only the loop's own sleeps move it, so the time of a
condition check is the time the loop slept to. Nothing sleeps for real.
"""

from __future__ import annotations

import asyncio

import pytest

from ralphd.engine.deferral_poll import PollResult
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.state import atomic_write_json
from tests.component.engine.test_operator_needed_event import (  # noqa: F401
    BUILD,
    EVENT,
    NOW,
    OTHER,
    M,
    _at,
    _build,
    _complete,
    _cond,
    _defer,
    _events,
    _go,
    _raised,
    config_dir,
)
from tests.conftest import _real_asyncio_sleep

H = 3600


def _check_cmd(every: str = "1h", cmd: str = BUILD) -> dict:
    return {"cmd": cmd, "pollEvery": every, "max": "20h"}


class Checks:
    """A condition runner that reads the clock and leaves it where it is."""

    def __init__(self, clock, codes, hooks=None):
        self.clock, self.codes, self.hooks = clock, list(codes), hooks or {}
        self.at: list[float] = []

    async def __call__(self, cmd, *, cwd, bound_s, extra_env=None):
        self.at.append(self.clock.now - NOW)
        n = len(self.at)
        if n in self.hooks:
            self.hooks[n]()
        return PollResult(self.codes[min(n, len(self.codes)) - 1], False, "")


@pytest.fixture
def run(monkeypatch):
    """`_go` with a sleep that moves the run's fake clock."""
    def go(sup) -> str:
        clock = sup._clock

        async def sleep(delay, result=None):
            if delay >= 1:  # not the loop's own short pauses
                clock.now += delay
            await _real_asyncio_sleep(0)
            return result

        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "sleep", sleep)
            return _go(sup)
    return go


def _waiting(root, worker: list, *, codes=(1,), hooks=None, ids=(M,)):
    sup = _build(root, worker, ids=ids)
    sup._poll_runner = Checks(sup._clock, codes, hooks)
    return sup


def _green_after(failing: int) -> tuple[int, ...]:
    return (1,) * failing + (0,)


def _record(sup) -> dict:
    return sup.run.read_status().get("operatorNeeded") or {}


# -- D.1: the row --------------------------------------------------------------


def test_one_long_sleep_raises_it_at_six_hours(tmp_path, run):
    sup = _waiting(tmp_path / "run", [_defer(_at(8 * H)), _complete])
    seen: list = []
    emit = sup.run.emit

    def noted(type_, **data):
        if type_ == EVENT:
            seen.append((sup._clock.now - NOW, _record(sup)["idle"]))
        return emit(type_, **data)

    sup.run.emit = noted
    assert run(sup) == "succeeded", sup.run.read_status()
    assert _raised(sup) == [(M, "long_wait", _at(0))]
    assert seen == [(6 * H, {"since": _at(0)})]
    # one record of one wait, as if nothing had woken it
    assert [(e["boundedBy"], e["sleptUntil"])
            for e in _events(sup, "deferred_wait")] == [("until", _at(8 * H))]
    assert sup._clock.now == NOW + 8 * H


def test_many_checks_raise_it_between_two_of_them(tmp_path, run):
    """Checks every 50 minutes: 6 hours fall between the 7th and the 8th."""
    said_at: list = []
    kept: list = []
    sup = _waiting(tmp_path / "run",
                   [_defer(_check_cmd("50m")), _complete],
                   codes=_green_after(9))
    sup._poll_runner.hooks[7] = lambda: said_at.append(len(_raised(sup)))
    sup._poll_runner.hooks[8] = lambda: (
        said_at.append(len(_raised(sup))), kept.append(_record(sup)))
    assert run(sup) == "succeeded", sup.run.read_status()
    at = sup._poll_runner.at
    assert at[6] < 6 * H < at[7]
    assert said_at == [0, 1]
    assert kept == [{"waits": [], "idle": {"since": _at(0), "taskId": M}}]
    assert _raised(sup) == [(M, "long_wait", _at(0))]
    assert "operatorNeeded" not in sup.run.read_status()


@pytest.mark.parametrize("until, codes", [
    pytest.param(_at(8 * H), (1,), id="one-sleep"),
    pytest.param(_check_cmd("50m"), _green_after(9), id="many-checks"),
])
def test_the_checks_are_the_same_with_the_event(tmp_path, run, monkeypatch,
                                                until, codes):
    def outcome(root) -> tuple:
        sup = _waiting(root, [_defer(until), _complete], codes=codes)
        assert run(sup) == "succeeded", sup.run.read_status()
        return (len(_raised(sup)), sup._poll_runner.at, sup.iterations_used,
                [(e["boundedBy"], e["sleptUntil"])
                 for e in _events(sup, "deferred_wait")],
                sup.run.read_tasks()["tasks"], sup._clock.now)

    told = outcome(tmp_path / "told")
    with monkeypatch.context() as patch:
        patch.setattr(LoopSupervisor, "LONG_WAIT_S", float("inf"))
        silent = outcome(tmp_path / "silent")
    assert (told[0], silent[0]) == (1, 0)
    assert told[1:] == silent[1:]


@pytest.mark.parametrize("until, codes", [
    pytest.param(_at(6 * H - 1), (1,), id="one-sleep"),
    pytest.param(_check_cmd("50m"), _green_after(6), id="many-checks"),
])
def test_a_wait_that_ends_before_six_hours_is_silent(tmp_path, run, until,
                                                     codes):
    sup = _waiting(tmp_path / "run", [_defer(until), _complete], codes=codes)
    assert run(sup) == "succeeded", sup.run.read_status()
    assert 5 * H < sup._clock.now - NOW < 6 * H
    assert _raised(sup) == []
    assert "operatorNeeded" not in sup.run.read_status()


# -- D.1: six hours to the moment ----------------------------------------------


def _note_times(sup) -> list[float]:
    """The clock, counted from `NOW`, at each `long_wait` as it is written."""
    seen: list[float] = []
    emit = sup.run.emit

    def noted(type_, **data):
        if type_ == EVENT:
            seen.append(sup._clock.now - NOW)
        return emit(type_, **data)

    sup.run.emit = noted
    return seen


@pytest.mark.parametrize("late", [0.25, 0.5, 0.999])
@pytest.mark.parametrize("until, codes", [
    pytest.param(_at(8 * H), (1,), id="one-sleep"),
    pytest.param(_check_cmd("50m"), _green_after(9), id="many-checks"),
])
def test_the_six_hours_start_within_a_second(tmp_path, run, until, codes,
                                             late):
    sup = _waiting(tmp_path / "run", [_defer(until), _complete], codes=codes)
    sup._clock.now += late
    seen = _note_times(sup)
    assert run(sup) == "succeeded", sup.run.read_status()
    assert seen == [pytest.approx(6 * H + late, abs=1e-5)]
    assert _raised(sup) == [(M, "long_wait", _at(0))]


def test_half_a_second_short_of_six_hours_is_silent(tmp_path, run):
    sup = _waiting(tmp_path / "run", [_defer(_at(6 * H)), _complete])
    sup._clock.now += 0.5
    assert run(sup) == "succeeded", sup.run.read_status()
    assert sup._clock.now == NOW + 6 * H
    assert _raised(sup) == []


# A check every 3085 s: the 7th starts 5 s before the six hours are over.
BEFORE = _check_cmd("3085s")


class SlowCheck(Checks):
    """Check number `slow` ends 40 s after it started. With `heard`, it runs
    until that event is set."""

    def __init__(self, clock, codes, slow, heard=None):
        super().__init__(clock, codes)
        self.slow, self.heard = slow, heard

    async def __call__(self, cmd, **kwargs):
        result = await super().__call__(cmd, **kwargs)
        if len(self.at) == self.slow:
            started = self.clock.now
            if self.heard is not None:
                await self.heard.wait()
            self.clock.now = started + 40
        return result


@pytest.mark.parametrize("failing", [
    pytest.param(6, id="that-check-ends-the-wait"),
    pytest.param(7, id="that-check-fails"),
])
def test_six_hours_that_pass_during_a_check(tmp_path, run, failing):
    sup = _waiting(tmp_path / "run", [_defer(BEFORE), _complete])
    sup._poll_runner = checks = SlowCheck(sup._clock, _green_after(failing), 7)
    assert run(sup) == "succeeded", sup.run.read_status()
    assert checks.at == [3085 * n for n in range(1, failing + 2)]
    assert _raised(sup) == [(M, "long_wait", _at(0))]
    # raised before the task's own iteration ran
    kinds = [e["type"] for e in _events(sup, EVENT, "iteration.start")]
    assert kinds[:3] == ["iteration.start", EVENT, "iteration.start"]


def test_it_does_not_wait_for_a_running_check(tmp_path, run):
    """The check ends only once the event is out."""
    sup = _waiting(tmp_path / "run", [_defer(BEFORE), _complete])
    heard = asyncio.Event()
    sup._poll_runner = checks = SlowCheck(sup._clock, _green_after(6), 7,
                                          heard)
    seen = _note_times(sup)
    emit = sup.run.emit

    def told(type_, **data):
        emit(type_, **data)
        if type_ == EVENT:
            heard.set()

    sup.run.emit = told
    assert run(sup) == "succeeded", sup.run.read_status()
    assert seen == [6 * H]
    assert checks.at == [3085 * n for n in range(1, 8)]
    assert _raised(sup) == [(M, "long_wait", _at(0))]


def test_a_check_that_ends_before_six_hours_is_silent(tmp_path, run):
    sup = _waiting(tmp_path / "run", [_defer(_check_cmd("3079s")), _complete])
    # runs from 21,553 s to 21,593 s
    sup._poll_runner = checks = SlowCheck(sup._clock, _green_after(6), 7)
    assert run(sup) == "succeeded", sup.run.read_status()
    assert checks.at[-1] == 3079 * 7
    assert _raised(sup) == []


def test_six_hours_that_pass_during_the_first_check_after_a_resume(
        tmp_path, run):
    root = tmp_path / "run"
    first, tasks = _stopped_after(root, 4)(run)
    assert _raised(first) == []
    second = _resumed(root, tasks, 6 * H - 5, ())
    second._poll_runner = checks = SlowCheck(second._clock, (0,), 1)
    assert run(second) == "succeeded", second.run.read_status()
    assert checks.at == [6 * H - 5]
    assert _raised(second) == [(M, "long_wait", _at(0))]


def test_another_reason_silences_it_during_a_check(tmp_path, run):
    sup = _waiting(tmp_path / "run",
                   [_defer(BEFORE), _defer(_at(9 * H), needsOperator=True),
                    _complete, _complete], ids=(M, OTHER))
    sup._poll_runner = SlowCheck(sup._clock, _green_after(6), 7)
    assert run(sup) == "succeeded", sup.run.read_status()
    assert {r[:2] for r in _raised(sup)} == {(OTHER, "declared")}


# -- D.1: silent while something else is selectable -----------------------------


class LastCheck(Checks):
    """Both tasks are checked at 21,595 s, the 7th time. The check of `M` is
    over at once (its 8th succeeds); the one of `OTHER` ends at 21,635 s. With
    `ticking` the loop sees the clock pass the six hours in between, else it
    does not."""

    def __init__(self, clock, ticking, m_exit, other_starts=lambda: None):
        super().__init__(clock, (1,))
        self.ticking, self.m_exit = ticking, m_exit
        self.other_starts = other_starts

    async def __call__(self, cmd, **kwargs):
        await super().__call__(cmd, **kwargs)
        if self.clock.now - NOW < 7 * 3085:
            return PollResult(1, False, "")
        if cmd == BUILD:
            seventh = self.clock.now == NOW + 7 * 3085
            return PollResult(self.m_exit if seventh else 0, False, "")
        self.other_starts()
        for _ in range(200):  # turns of the loop, no time
            await _real_asyncio_sleep(0)
            if not self.ticking or self.clock.now >= NOW + 6 * H:
                break
        self.clock.now = NOW + 7 * 3085 + 40
        return PollResult(0, False, "")


ELSEWHERE = _check_cmd("3085s", "test -f elsewhere/done.marker")
TICKING = pytest.mark.parametrize("ticking", [
    pytest.param(True, id="six-hours-pass-while-it-runs"),
    pytest.param(False, id="seen-when-it-ends")])


@TICKING
@pytest.mark.parametrize("m_exit, raised", [
    pytest.param(0, [], id="released"),
    pytest.param(1, [(M, "long_wait", _at(0))], id="still-waiting"),
])
def test_a_task_released_by_its_check_is_selectable(tmp_path, run, ticking,
                                                    m_exit, raised):
    """The other task's check is still running when the six hours are over."""
    sup = _waiting(tmp_path / "run",
                   [_defer(BEFORE), _defer(ELSEWHERE), _complete, _complete,
                    _complete], ids=(M, OTHER))
    sup._poll_runner = LastCheck(sup._clock, ticking, m_exit)
    assert run(sup) == "succeeded", sup.run.read_status()
    assert _raised(sup) == raised


@TICKING
@pytest.mark.parametrize("until, undefer", [
    pytest.param(_at(7 * 3085 + 3), False, id="its-time-passed"),
    pytest.param(_at(9 * H), True, id="undeferred"),
])
def test_a_deferral_that_ended_during_anothers_check_is_selectable(
        tmp_path, run, ticking, until, undefer):
    """Written down only after that check, but over before the six hours."""
    sup = _waiting(tmp_path / "run",
                   [_defer(until), _defer(ELSEWHERE), _complete, _complete],
                   ids=(M, OTHER))
    sup._poll_runner = LastCheck(
        sup._clock, ticking, 1,
        (lambda: sup.request_undefer(M)) if undefer else lambda: None)
    assert run(sup) == "succeeded", sup.run.read_status()
    assert sup._clock.now == NOW + 7 * 3085 + 40
    assert _raised(sup) == []


@TICKING
def test_a_bound_that_passes_during_the_tasks_own_check(tmp_path, run,
                                                        ticking):
    """The check's return releases the task, so nothing is selectable yet."""
    sup = _waiting(tmp_path / "run",
                   [_defer({**ELSEWHERE, "max": "21598s"}), _complete])
    sup._poll_runner = LastCheck(sup._clock, ticking, 1)
    assert run(sup) == "succeeded", sup.run.read_status()
    assert _raised(sup) == [(M, "long_wait", _at(0))]


@pytest.mark.parametrize("held", [False, True])
def test_a_task_that_the_loop_holds_back_is_not_selectable(tmp_path, held):
    sup = _waiting(tmp_path / "run", [], ids=(M, OTHER))
    tasks = sup.run.read_tasks()
    tasks["tasks"][0]["deferredUntil"] = _at(9 * H)
    sup.run.write_tasks(tasks)
    sup.run.update_status(operatorNeeded={"waits": [],
                                          "idle": {"since": _at(0)}})
    sup._open_pre_review_gates = lambda doc: [
        {"id": "a1-final-1", "waits": [M], "holds": {OTHER}}] if held else []
    sup._clock.now += 6 * H
    sup._raise_long_wait()
    assert _raised(sup) == ([(M, "long_wait", _at(0))] if held else [])


@pytest.mark.parametrize("first, second", [
    pytest.param(_at(6 * H), _at(6 * H), id="both-at-six-hours"),
    pytest.param(_at(6 * H), _at(9 * H), id="the-first-at-six-hours"),
    pytest.param(_at(9 * H), _at(6 * H), id="the-second-at-six-hours"),
    pytest.param({**_check_cmd("50m"), "max": "6h"}, _at(9 * H),
                 id="the-bound-of-a-check"),
    pytest.param({**_check_cmd("50m"), "max": "6h"},
                 {**_check_cmd("50m"), "max": "6h"}, id="two-bounds"),
])
def test_a_task_due_at_six_hours_is_selectable_beside_another(
        tmp_path, run, first, second):
    sup = _waiting(tmp_path / "run", [
        _defer(first), _defer(second), _complete, _complete,
    ], ids=(M, OTHER))
    assert run(sup) == "succeeded", sup.run.read_status()
    assert _raised(sup) == []


def test_a_task_due_just_after_six_hours_is_not_selectable(tmp_path, run):
    sup = _waiting(tmp_path / "run", [
        _defer(_at(6 * H + 1)), _defer(_at(6 * H + 1)), _complete, _complete,
    ], ids=(M, OTHER))
    assert run(sup) == "succeeded", sup.run.read_status()
    assert _raised(sup) == [(M, "long_wait", _at(0))]


def _decided_at_six_hours(root, first: dict, second: dict,
                          late: float = 0.0) -> LoopSupervisor:
    """Two deferred tasks on record, the run idle since `late` after `NOW`,
    and the clock at the six hours."""
    sup = _waiting(root, [], ids=(M, OTHER))
    tasks = sup.run.read_tasks()
    for task, fields in zip(tasks["tasks"], (first, second)):
        task.update(fields)
    sup.run.write_tasks(tasks)
    sup.run.update_status(operatorNeeded={
        "waits": [], "idle": {"since": sup._bound_iso(NOW + late)}})
    sup._clock.now += 6 * H + late
    return sup


def test_a_release_accepted_at_six_hours_is_selectable(tmp_path):
    later = {"deferredUntil": _at(9 * H)}
    sup = _decided_at_six_hours(tmp_path / "run", later, later)
    sup.request_undefer(OTHER)
    sup._raise_long_wait()
    assert _raised(sup) == []


def test_the_boundary_holds_to_the_fraction_of_a_second(tmp_path):
    due = {"deferredUntil": LoopSupervisor._bound_iso(NOW + 6 * H + 0.25)}
    sup = _decided_at_six_hours(tmp_path / "run", due, due, late=0.25)
    sup._raise_long_wait()
    assert _raised(sup) == []


@pytest.mark.parametrize("running, raised", [
    pytest.param(True, [(OTHER, "long_wait", _at(0))], id="check-running"),
    pytest.param(False, [], id="no-check-running"),
])
def test_a_bound_at_six_hours_waits_for_the_tasks_own_check(
        tmp_path, running, raised):
    checked = {"deferredUntil": _at(6 * H), "deferredCondition": {
        **_check_cmd(), "deadlineAt": _at(6 * H)}}
    sup = _decided_at_six_hours(
        tmp_path / "run", {"deferredUntil": _at(9 * H)}, checked)
    if running:
        sup._poll_futures[OTHER] = None
    sup._raise_long_wait()
    assert _raised(sup) == raised


class EndsAt(Checks):
    """The first check that starts at 21,595 s or later ends at `ends` with
    `exit_code`; every other one fails at once. `ticking` as in
    `LastCheck`."""

    def __init__(self, clock, ends, exit_code, ticking=False):
        super().__init__(clock, (1,))
        self.ends, self.exit_code, self.ticking = ends, exit_code, ticking
        self.over = False

    async def __call__(self, cmd, **kwargs):
        result = await super().__call__(cmd, **kwargs)
        if self.clock.now - NOW < 7 * 3085 or self.over:
            return result
        self.over = True
        for _ in range(200 if self.ticking else 0):
            await _real_asyncio_sleep(0)
            if self.clock.now >= NOW + min(self.ends, 6 * H):
                break
        self.clock.now = NOW + self.ends
        return PollResult(self.exit_code, False, "")


@TICKING
@pytest.mark.parametrize("ends, exit_code, max_, raised", [
    pytest.param(6 * H, 0, "7h", False, id="succeeds-at-six-hours"),
    pytest.param(6 * H, 1, "6h", False, id="fails-at-its-bound"),
    pytest.param(6 * H, 1, "21598s", False, id="fails-past-its-bound"),
    pytest.param(6 * H, 1, "7h", True, id="fails-and-waits-on"),
    pytest.param(6 * H + 0.001, 0, "7h", True, id="succeeds-just-after"),
    pytest.param(6 * H + 0.001, 1, "6h", True, id="its-bound-just-after"),
])
def test_a_check_that_returns_at_six_hours_beside_another_task(
        tmp_path, run, ticking, ends, exit_code, max_, raised):
    """Its return is the release, so the return's moment decides."""
    sup = _waiting(tmp_path / "run", [
        _defer(_at(8 * H)), _defer({**ELSEWHERE, "max": max_}), _complete,
        _complete], ids=(M, OTHER))
    sup._poll_runner = checks = EndsAt(sup._clock, ends, exit_code, ticking)
    assert run(sup) == "succeeded", sup.run.read_status()
    assert checks.over
    assert [r[1:] for r in _raised(sup)] == (
        [("long_wait", _at(0))] if raised else [])


class AtSixHours(Checks):
    """Checks that take no time. All fail before six hours and succeed after
    them; at six hours those named in `green` succeed."""

    def __init__(self, clock, green):
        super().__init__(clock, (1,))
        self.green = green

    async def __call__(self, cmd, **kwargs):
        await super().__call__(cmd, **kwargs)
        now = self.clock.now - NOW
        met = now > 6 * H or (now == 6 * H and cmd in self.green)
        return PollResult(0 if met else 1, False, "")


HOURLY = _check_cmd("1h", ELSEWHERE["cmd"])


@pytest.mark.parametrize("first, second, green, raised", [
    pytest.param(_at(8 * H), HOURLY, {HOURLY["cmd"]}, False,
                 id="the-second-succeeds"),
    pytest.param(HOURLY, _at(8 * H), {HOURLY["cmd"]}, False,
                 id="the-first-succeeds"),
    pytest.param(_check_cmd(), HOURLY, {HOURLY["cmd"]}, False,
                 id="one-fails-and-one-succeeds"),
    pytest.param(_check_cmd(), HOURLY, {BUILD}, False,
                 id="one-succeeds-and-one-fails"),
    pytest.param(_at(8 * H), HOURLY, set(), True, id="it-fails"),
    pytest.param(_check_cmd(), HOURLY, set(), True, id="both-fail"),
])
def test_a_check_due_at_six_hours_is_heard_first(tmp_path, run, first, second,
                                                 green, raised):
    sup = _waiting(tmp_path / "run", [
        _defer(first), _defer(second), _complete, _complete], ids=(M, OTHER))
    sup._poll_runner = checks = AtSixHours(sup._clock, green)
    seen = _note_times(sup)
    assert run(sup) == "succeeded", sup.run.read_status()
    assert 6 * H in checks.at
    assert seen == ([6 * H] if raised else [])


def _then(emit, hook):
    """`emit` that calls `hook` once `long_wait` is out."""
    def told(type_, **data):
        emit(type_, **data)
        if type_ == EVENT:
            hook()
    return told


def test_a_check_due_at_six_hours_that_goes_on_is_not_waited_for(tmp_path,
                                                                 run):
    """It starts at six hours and ends only once the event is out."""
    sup = _waiting(tmp_path / "run", [
        _defer(_at(8 * H)), _defer(HOURLY), _complete, _complete],
        ids=(M, OTHER))
    heard = asyncio.Event()
    sup._poll_runner = checks = SlowCheck(sup._clock, _green_after(5), 6,
                                          heard)
    seen = _note_times(sup)
    sup.run.emit = _then(sup.run.emit, heard.set)
    assert run(sup) == "succeeded", sup.run.read_status()
    assert seen == [6 * H]
    assert checks.at == [H * n for n in range(1, 7)]


def test_a_check_due_at_six_hours_keeps_the_schedule(tmp_path, run,
                                                     monkeypatch):
    def outcome(root) -> tuple:
        sup = _waiting(root, [_defer(_at(8 * H)), _defer(HOURLY), _complete,
                              _complete], ids=(M, OTHER),
                       codes=_green_after(6))
        assert run(sup) == "succeeded", sup.run.read_status()
        return (len(_raised(sup)), sup._poll_runner.at, sup.iterations_used,
                [(e["boundedBy"], e["sleptUntil"])
                 for e in _events(sup, "deferred_wait")],
                sup.run.read_tasks()["tasks"], sup._clock.now)

    told = outcome(tmp_path / "told")
    with monkeypatch.context() as patch:
        patch.setattr(LoopSupervisor, "LONG_WAIT_S", float("inf"))
        silent = outcome(tmp_path / "silent")
    assert (told[0], silent[0]) == (1, 0)
    assert told[1:] == silent[1:]


@pytest.mark.parametrize("until, codes", [
    pytest.param(_at(6 * H), (1,), id="its-time"),
    pytest.param(_check_cmd(), _green_after(5), id="its-check"),
])
def test_the_only_deferred_task_released_at_six_hours_raises_it(
        tmp_path, run, until, codes):
    sup = _waiting(tmp_path / "run", [_defer(until), _complete], codes=codes)
    assert run(sup) == "succeeded", sup.run.read_status()
    assert sup._clock.now == NOW + 6 * H
    assert _raised(sup) == [(M, "long_wait", _at(0))]


def test_the_only_deferred_task_still_notifies_at_six_hours(tmp_path, run):
    sup = _waiting(tmp_path / "run", [_defer(_check_cmd()), _complete],
                   codes=_green_after(5))
    assert run(sup) == "succeeded", sup.run.read_status()
    assert sup._poll_runner.at[-1] == 6 * H
    trace = [(e["type"], e["taskId"], e.get("reason"))
             for e in _events(sup, EVENT, "task.deferral_poll")
             if e["type"] == EVENT or e.get("at") == _at(6 * H)]
    assert len(trace) == 2
    assert (EVENT, M, "long_wait") in trace


def test_the_only_deferred_tasks_check_that_fails_at_six_hours(tmp_path, run):
    """The event is raised then; the release waits for a later check."""
    sup = _waiting(tmp_path / "run", [_defer(_check_cmd()), _complete],
                   codes=_green_after(6))
    seen = _note_times(sup)
    assert run(sup) == "succeeded", sup.run.read_status()
    assert seen == [6 * H]
    assert sup._poll_runner.at == [H * n for n in range(1, 8)]


@TICKING
@pytest.mark.parametrize("exit_code", [0, 1])
def test_the_only_deferred_tasks_check_that_returns_at_six_hours(
        tmp_path, run, ticking, exit_code):
    """The check is running when the six hours end with its return."""
    sup = _waiting(tmp_path / "run", [_defer(ELSEWHERE), _complete])
    sup._poll_runner = checks = EndsAt(sup._clock, 6 * H, exit_code, ticking)
    if exit_code:
        checks.codes = (1,) * 7 + (0,)
    assert run(sup) == "succeeded", sup.run.read_status()
    assert checks.over
    assert len(checks.at) == (8 if exit_code else 7)
    assert _raised(sup) == [(M, "long_wait", _at(0))]


@pytest.mark.parametrize("first", [
    pytest.param(_at(9 * H), id="times"),
    pytest.param(_check_cmd("1h"), id="the-other-is-checked-first"),
])
def test_it_names_the_task_whose_wait_ends_first(tmp_path, run, first):
    sup = _waiting(tmp_path / "run",
                   [_defer(first), _defer(_at(8 * H)), _complete, _complete],
                   ids=(M, OTHER), codes=_green_after(8))
    assert run(sup) == "succeeded", sup.run.read_status()
    assert _raised(sup) == [(OTHER, "long_wait", _at(0))]


@pytest.mark.parametrize("until, extra, reason", [
    pytest.param(_at(9 * H), {"needsOperator": True}, "declared",
                 id="declared"),
    pytest.param({**_cond(), "max": "20h", "pollEvery": "1h"}, {},
                 "operator_files", id="operator-files"),
])
def test_another_reason_for_any_deferred_task_leaves_it_out(
        tmp_path, run, until, extra, reason):
    sup = _waiting(tmp_path / "run",
                   [_defer(_at(8 * H)), _defer(until, **extra), _complete,
                    _complete],
                   ids=(M, OTHER), codes=_green_after(9))
    assert run(sup) == "succeeded", sup.run.read_status()
    assert sup._clock.now - NOW >= 8 * H
    assert {r[:2] for r in _raised(sup)} == {(OTHER, reason)}


def test_an_iteration_starts_the_six_hours_over(tmp_path, run):
    sup = _waiting(tmp_path / "run",
                   [_defer(_at(4 * H)), _defer(_at(8 * H)), _complete])
    assert run(sup) == "succeeded", sup.run.read_status()
    assert sup._clock.now == NOW + 8 * H
    assert _raised(sup) == []


# -- D.2: once per idle time ---------------------------------------------------


def test_a_ruling_does_not_repeat_it(tmp_path, run):
    sup = _waiting(tmp_path / "run", [_defer(_check_cmd()), _complete],
                   codes=_green_after(14))
    sup._poll_runner.hooks[8] = lambda: sup.run.add_ruling("not yet")
    assert run(sup) == "succeeded", sup.run.read_status()
    assert sup._clock.now - NOW > 12 * H
    assert _raised(sup) == [(M, "long_wait", _at(0))]


def test_a_steer_does_not_repeat_it(tmp_path, run):
    sup = _waiting(tmp_path / "run", [_defer(_check_cmd()), _complete],
                   codes=_green_after(11))
    sup._poll_runner.hooks[8] = lambda: sup.run.add_steering("not yet")
    assert run(sup) == "succeeded", sup.run.read_status()
    # a steer iteration ran, after it was raised and before the task's own
    assert [e["phase"] for e in _events(sup, "iteration.start")][:3] == [
        "worker", "steer", "worker"]
    assert sup._clock.now - NOW == 12 * H
    assert _raised(sup) == [(M, "long_wait", _at(0))]


def _stopped_after(root, checks: int) -> tuple:
    """Run a wait until its check number `checks`, then stop the engine."""
    def go(run):
        first = _waiting(root, [_defer(_check_cmd())])
        first._poll_runner.hooks[checks] = lambda: setattr(
            first, "_abort_reason", "test: engine stopped")
        run(first)
        return first, first.run.read_tasks()["tasks"]
    return go


def _resumed(root, tasks, at: float, codes) -> object:
    second = _waiting(root, [_complete], codes=codes)
    atomic_write_json(second.run.tasks_file, {"version": 1, "tasks": tasks})
    second._clock.now = NOW + at
    return second


def test_a_resume_does_not_repeat_it(tmp_path, run):
    root = tmp_path / "run"
    first, tasks = _stopped_after(root, 8)(run)
    assert len(_raised(first)) == 1
    second = _resumed(root, tasks, 9 * H, _green_after(8))
    assert run(second) == "succeeded", second.run.read_status()
    assert second._clock.now - NOW > 15 * H
    assert _raised(second) == [(M, "long_wait", _at(0))]


def test_a_resume_goes_on_counting(tmp_path, run):
    root = tmp_path / "run"
    first, tasks = _stopped_after(root, 4)(run)
    assert _raised(first) == []
    second = _resumed(root, tasks, 5 * H, _green_after(3))
    assert run(second) == "succeeded", second.run.read_status()
    assert _raised(second) == [(M, "long_wait", _at(0))]


def test_an_iteration_clears_it(tmp_path, run):
    """The task's own iteration runs and it waits on the same condition."""
    sup = _waiting(tmp_path / "run",
                   [_defer(_check_cmd()), _defer(_check_cmd()), _complete],
                   codes=_green_after(7) + _green_after(7))
    assert run(sup) == "succeeded", sup.run.read_status()
    raised = _raised(sup)
    assert [r[:2] for r in raised] == [(M, "long_wait")] * 2
    assert raised[0][2] == _at(0) < raised[1][2]


@pytest.mark.parametrize("until", [
    pytest.param(_at(8 * H), id="one-sleep"),
    pytest.param(_check_cmd(), id="many-checks"),
])
def test_an_event_that_cannot_be_written_is_tried_again(tmp_path, run, until):
    sup = _waiting(tmp_path / "run", [_defer(until), _complete],
                   codes=_green_after(9))
    emit = sup.run.emit
    refused: list = []

    def failing(type_, **data):
        if type_ == EVENT and not refused:
            refused.append(data["taskId"])
            raise OSError("disk full")
        return emit(type_, **data)

    sup.run.emit = failing
    assert run(sup) == "succeeded", sup.run.read_status()
    assert refused == [M]
    # in one sleep there is no later wait to try it at
    assert len(_raised(sup)) == (1 if isinstance(until, dict) else 0)
