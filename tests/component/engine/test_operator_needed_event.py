"""v0.45 D.1/D.2: a run that waits for its operator says so.

Where the loop waits (nothing selectable, a task deferred) it emits
`deferred_wait.operator_needed` with `taskId`, `reason` and `since`, once per
task and condition. Everything is scripted: a fake clock the loop reads through
`_now_epoch`, a scripted poll runner and scripted hats. Nothing sleeps.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest

from ralphd.engine import deferral_poll, state
from ralphd.engine import loop as loop_mod
from ralphd.engine.deferral_poll import PollResult
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import RunDir, atomic_write_json, utc_from_epoch
from tests.conftest import scripted_supervisor
from tests.event_wait import scaled

M = "001"
OTHER = "002"
EVENT = "deferred_wait.operator_needed"
NOW = 1_900_000_000.0
BUILD = "test -f build/done.marker"
STEERED = "grep -q go-ahead /run/ralphd/steering/*.md"


def _ok(payload: dict) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = json.dumps(payload)
    r.duration_s = 5.0
    r.usage = {"input": 10, "output": 5, "totalTokens": 15}
    return r


def _complete(sup, prompt) -> IterationResult:
    task_id = re.search(r"- \*\*id\*\*: (\S+)", prompt).group(1)
    return _ok({"verdict": "complete", "task_id": task_id})


def _defer(until, **extra):
    payload = {"verdict": "deferred", "reason": "waiting", "until": until,
               **extra}
    return lambda sup, prompt: _ok(payload)


def _cond(cmd: str = STEERED) -> dict:
    return {"cmd": cmd, "pollEvery": "30s", "max": "2h"}


def _at(seconds: float) -> str:
    return utc_from_epoch(NOW + seconds)


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self) -> float:
        return self.now


class Polls:
    """Each call advances the fake clock to the next poll slot, runs the hook
    for that call, and returns the next scripted exit code (the last repeats)."""

    def __init__(self, clock: Clock, codes, hooks=None):
        self.clock, self.codes, self.hooks = clock, list(codes), hooks or {}
        self.at: list[float] = []

    async def __call__(self, cmd, *, cwd, bound_s, extra_env=None):
        self.clock.now += 30
        self.at.append(self.clock.now - NOW)
        n = len(self.at)
        if n in self.hooks:
            self.hooks[n]()
        return PollResult(self.codes[min(n, len(self.codes)) - 1], False, "")


_supervisor = scripted_supervisor(run_id="operator-needed", iterations=30,
                                  max_approaches=1, vigilant=False,
                                  on_complete="exit",
                                  infra_outage_budget_s=1000.0)


@pytest.fixture(autouse=True)
def config_dir(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "config"
    path.mkdir()
    monkeypatch.setattr(loop_mod, "CONFIG_DIR", path)
    return path


def _build(root: Path, worker: list, *, ids=(M,), codes=(0,), hooks=None):
    RunDir(root=root).update_status(state="starting")
    sup = _supervisor(root, {
        "worker": worker,
        "steer": [lambda s, p: _ok({"settled": True})],
        "review": [lambda s, p: _ok({"verdict": "verified"})],
    })
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": [
        {"id": i, "title": f"task {i}", "status": "pending",
         "successCriteria": f"{i} works"} for i in ids]})
    sup.iterations_used = 1
    clock = Clock()
    sup._now_epoch = clock  # type: ignore[method-assign]
    sup._deadline_epoch = NOW + 10**9
    sup._poll_runner = Polls(clock, codes, hooks)
    sup._clock = clock  # type: ignore[attr-defined]
    return sup


def _go(sup) -> str:
    return asyncio.run(asyncio.wait_for(sup._run_job_core(), scaled(30.0)))


def _events(sup, *types: str) -> list[dict]:
    path = sup.run.root / "events.jsonl"
    if not path.exists():
        return []
    rows = [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
    return [r for r in rows if not types or r.get("type") in types]


def _raised(sup) -> list[tuple[str, str, str]]:
    return [(e["taskId"], e["reason"], e["since"])
            for e in _events(sup, EVENT)]


# -- D.1: the rows -------------------------------------------------------------


@pytest.mark.parametrize("until, extra, reason", [
    pytest.param(_at(600), {"needsOperator": True}, "declared",
                 id="declared-time-only"),
    pytest.param(_cond(BUILD), {"needsOperator": True}, "declared",
                 id="declared-build-condition"),
    pytest.param(_cond(), {}, "operator_files", id="operator-files"),
    pytest.param(_cond(), {"needsOperator": False}, "operator_files",
                 id="operator-files-not-declared"),
    pytest.param(_cond(), {"needsOperator": True}, "declared",
                 id="both-rows"),
])
def test_the_first_wait_raises_the_event(tmp_path, until, extra, reason):
    sup = _build(tmp_path / "run", [_defer(until, **extra), _complete],
                 codes=(1, 1, 0))
    assert _go(sup) == "succeeded", sup.run.read_status()
    assert _raised(sup) == [(M, reason, _at(0))]
    kinds = [e["type"] for e in _events(sup, EVENT, "deferred_wait")]
    assert kinds[0] == EVENT


def test_a_declared_wait_behind_a_task_is_raised(tmp_path):
    """The waiting task has no time of its own: only the report says so."""
    behind = lambda s, p: _ok({  # noqa: E731
        "verdict": "deferred", "reason": "needs the other",
        "untilTasks": [OTHER], "needsOperator": True})
    sup = _build(tmp_path / "run",
                 [behind, _defer(_at(60)), _complete], ids=(M, OTHER))
    assert _go(sup) == "succeeded", sup.run.read_status()
    assert _raised(sup) == [(M, "declared", _at(0))]


@pytest.mark.parametrize("cmd", [
    "/run/ralphd/steering",
    "test -f /run/ralphd/steering/002-go.md",
    "ls /run/ralphd/rulings",
    "grep -q ok '/config/amendments/001-001.md'",
    'cat "/run/ralphd/rulings"',
    "DIR=/config/amendments ./check.sh",
    "true;/run/ralphd/steering/go",
    "true|/config/amendments",
    "true &&/run/ralphd/rulings",
    "(/run/ralphd/steering)",
    "true\n/config/amendments",
    "ls /run/ralphd/steering;true",
    "ls /run/ralphd/steering|wc -l",
    "ls /run/ralphd/steering&",
])
def test_a_command_that_names_an_operator_directory_matches(cmd):
    assert deferral_poll.names_operator_files(cmd)


@pytest.mark.parametrize("cmd", [
    BUILD,
    "curl -K /config/creds/ci.env https://ci.example.invalid/status",
    "test -f /workspace/run/ralphd/steering",
    "test -f run/ralphd/steering/go",
    "ls /run/ralphd/steering-old",
    "ls /config/amendments.bak",
    "cat /config/job.yaml",
    "ls /run/ralphd",
    "ls x/config/amendments",
])
def test_any_other_command_does_not_match(cmd):
    assert not deferral_poll.names_operator_files(cmd)


# -- D.1: the silent cases ------------------------------------------------------


@pytest.mark.parametrize("cmd", [
    pytest.param(BUILD, id="build"),
    pytest.param("test -s /config/creds/ci.env && ./ci-green.sh",
                 id="credentials-file"),
    pytest.param("test -d /workspace/run/ralphd/steering",
                 id="workspace-path"),
])
def test_a_wait_that_needs_nobody_is_silent(tmp_path, cmd):
    sup = _build(tmp_path / "run", [_defer(_cond(cmd)), _complete],
                 codes=(1, 0))
    assert _go(sup) == "succeeded", sup.run.read_status()
    assert _raised(sup) == []
    assert "operatorNeeded" not in sup.run.read_status()


def test_no_event_while_another_task_is_selectable(tmp_path):
    seen: list = []

    def other(sup, prompt):
        seen.append(_raised(sup))
        return _complete(sup, prompt)

    sup = _build(tmp_path / "run",
                 [_defer(_cond(), needsOperator=True), other, _complete],
                 ids=(M, OTHER))
    assert _go(sup) == "succeeded", sup.run.read_status()
    assert seen == [[]]
    assert [r[0] for r in _raised(sup)] == [M]


# -- D.2: once per wait ---------------------------------------------------------


def test_many_waits_on_one_condition_raise_one_event(tmp_path):
    kept: list = []
    sup = _build(tmp_path / "run", [_defer(_cond()), _complete],
                 codes=(1, 1, 1, 0))
    sup._poll_runner.hooks[3] = lambda: kept.append(
        sup.run.read_status()["operatorNeeded"]["waits"][0])
    assert _go(sup) == "succeeded", sup.run.read_status()
    assert len(_events(sup, "deferred_wait")) == 4
    assert len(_raised(sup)) == 1
    assert (kept[0]["taskId"], kept[0]["reason"], kept[0]["since"],
            kept[0]["waiting"]) == (M, "operator_files", _at(0), True)
    # its own iteration has run: nothing waits any more
    assert [e["waiting"] for e in
            sup.run.read_status()["operatorNeeded"]["waits"]] == [False]


def test_the_same_condition_after_the_tasks_own_iteration_stays_silent(
        tmp_path):
    sup = _build(tmp_path / "run",
                 [_defer(_cond()), _defer(_cond()), _complete],
                 codes=(0, 1, 0))
    assert _go(sup) == "succeeded", sup.run.read_status()
    assert len(sup._poll_runner.at) == 3
    assert len(_raised(sup)) == 1


def test_another_condition_is_raised_again(tmp_path):
    sup = _build(tmp_path / "run",
                 [_defer(_cond()), _defer(_cond("ls /config/amendments")),
                  _complete])
    assert _go(sup) == "succeeded", sup.run.read_status()
    assert [r[2] for r in _raised(sup)] == [_at(0), _at(30)]


OTHER_FILES = "ls /config/amendments"


@pytest.mark.parametrize("first, second, extra", [
    pytest.param(_cond(), _cond(OTHER_FILES), {}, id="commands"),
    pytest.param(_cond(BUILD), _at(3600), {"needsOperator": True},
                 id="command-and-time"),
])
def test_a_condition_waited_for_before_another_one_stays_silent(
        tmp_path, first, second, extra):
    """A, B, then A and B again: one event for each of the two."""
    kept: list = []
    sup = _build(tmp_path / "run",
                 [_defer(first, **extra), _defer(second, **extra),
                  _defer(first, **extra), _defer(second, **extra), _complete])
    note = sup._note_operator_needed

    def noted(tasks_doc):
        note(tasks_doc)
        kept.append([e["waiting"] for e in
                     sup.run.read_status()["operatorNeeded"]["waits"]])

    sup._note_operator_needed = noted
    assert _go(sup) == "succeeded", sup.run.read_status()
    assert len(_events(sup, "deferred_wait")) == 4
    assert [r[2] for r in _raised(sup)] == [_at(0), _at(30)]
    # only the wait that is on now is marked as waiting
    assert kept == [[True], [False, True], [True, False], [False, True]]


def test_a_resume_remembers_every_condition(tmp_path):
    root = tmp_path / "run"
    first = _build(root, [_defer(_cond()), _defer(_cond(OTHER_FILES))],
                   codes=(0, 1))
    first._poll_runner.hooks[3] = lambda: setattr(
        first, "_abort_reason", "test: engine stopped")
    _go(first)
    assert len(_raised(first)) == 2
    stopped = first.run.read_tasks()["tasks"]

    second = _build(root, [_defer(_cond()), _complete])
    atomic_write_json(second.run.tasks_file,
                      {"version": 1, "tasks": stopped})
    second._clock.now = NOW + 120
    assert _go(second) == "succeeded", second.run.read_status()
    assert len(second._poll_runner.at) == 2
    assert len(_raised(second)) == 2


def test_a_resume_does_not_repeat_the_event(tmp_path):
    root = tmp_path / "run"
    first = _build(root, [_defer(_cond())], codes=(1,))
    first._poll_runner.hooks[2] = lambda: setattr(
        first, "_abort_reason", "test: engine stopped")
    _go(first)
    assert len(_raised(first)) == 1
    stopped = first.run.read_tasks()["tasks"]

    second = _build(root, [_complete], codes=(1, 0))
    atomic_write_json(second.run.tasks_file,
                      {"version": 1, "tasks": stopped})
    second._clock.now = NOW + 60
    assert _go(second) == "succeeded", second.run.read_status()
    assert len(second._poll_runner.at) == 2
    assert len(_raised(second)) == 1


@pytest.mark.parametrize("arrives", ["steer", "ruling", "amendment"])
def test_an_operator_input_clears_the_memory(tmp_path, config_dir, arrives):
    sup = _build(tmp_path / "run", [_defer(_cond()), _complete],
                 codes=(1, 1, 0))
    sup._poll_runner.hooks[1] = {
        "steer": lambda: sup.run.add_steering("not yet"),
        "ruling": lambda: sup.run.add_ruling("not yet"),
        "amendment": lambda: state.write_amendment(
            config_dir, M, f"{M} works, later"),
    }[arrives]
    assert _go(sup) == "succeeded", sup.run.read_status()
    assert [r[:2] for r in _raised(sup)] == [(M, "operator_files")] * 2


def test_an_undefer_clears_the_memory(tmp_path):
    sup = _build(tmp_path / "run",
                 [_defer(_cond()), _defer(_cond()), _complete],
                 codes=(1, 1, 0))
    sup._poll_runner.hooks[1] = lambda: sup.request_undefer(M)
    assert _go(sup) == "succeeded", sup.run.read_status()
    assert [e["taskId"] for e in _events(sup, "task.undeferred")] == [M]
    assert len(_raised(sup)) == 2


def test_another_tasks_iteration_clears_the_memory(tmp_path):
    sup = _build(tmp_path / "run",
                 [_defer(_cond()), _defer(_at(45)), _complete],
                 ids=(M, OTHER), codes=(1, 0))
    assert _go(sup) == "succeeded", sup.run.read_status()
    assert [(r[0], r[2]) for r in _raised(sup)] == [(M, _at(0)), (M, _at(30))]


# -- D.2: the wait itself does not change ---------------------------------------


def _outcome(sup) -> dict:
    status = sup.run.read_status()
    return {
        "polls": sup._poll_runner.at,
        "waits": [(e["boundedBy"], e["sleptUntil"])
                  for e in _events(sup, "deferred_wait")],
        "iterations": sup.iterations_used,
        "tasks": [{k: v for k, v in t.items() if k != "deferredNeedsOperator"}
                  for t in sup.run.read_tasks()["tasks"]],
        "splits": status.get("workerSplitProposals"),
    }


def _run_wait(root: Path, **extra):
    sup = _build(root, [_defer(_cond(BUILD), **extra), _complete],
                 codes=(1, 1, 0))
    assert _go(sup) == "succeeded", sup.run.read_status()
    return sup


def test_the_checks_and_the_budgets_are_the_same_with_the_event(tmp_path):
    silent = _run_wait(tmp_path / "silent")
    told = _run_wait(tmp_path / "told", needsOperator=True)
    assert len(_raised(told)) == 1 and _raised(silent) == []
    assert _outcome(told) == _outcome(silent)


def test_the_wait_goes_on_when_the_event_cannot_be_written(tmp_path,
                                                           monkeypatch):
    plain = _run_wait(tmp_path / "plain")
    sup = _build(tmp_path / "failing",
                 [_defer(_cond(BUILD), needsOperator=True), _complete],
                 codes=(1, 1, 0))
    emit = sup.run.emit
    refused: list = []

    def failing(type_, **data):
        if type_ == EVENT:
            refused.append(data["taskId"])
            raise OSError("disk full")
        return emit(type_, **data)

    monkeypatch.setattr(sup.run, "emit", failing)
    assert _go(sup) == "succeeded", sup.run.read_status()
    # tried again at each wait, since nothing was said
    assert refused == [M, M, M]
    assert "operatorNeeded" not in sup.run.read_status()
    assert _outcome(sup) == _outcome(plain)


def test_a_field_of_another_type_is_refused(tmp_path):
    sup = _build(tmp_path / "run",
                 [_defer(_at(60), needsOperator="yes"),
                  _defer(_at(60), needsOperator=True), _complete])
    assert _go(sup) == "succeeded", sup.run.read_status()
    assert [r[1] for r in _raised(sup)] == ["declared"]
