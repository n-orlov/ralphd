"""PRD v0.46 R5.4, R5.5: a park has no outcome of its own.

Rows 2 to 4, 6 to 9, 11 and 12 of R1 are each run up to their park and then left for 7
days of a fake clock with a one minute input timeout: the question stays, the
supervisor was woken once for it and then by the reminders, and nothing was
cured, replanned or archived. The same holds with
`operator_input_needed_pause: false`. Last, a run directory that 0.45 left
parked with an expiry goes on waiting (`tests/fixtures/compat_045/parked`).
"""

from __future__ import annotations

import asyncio
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ralphd.cli import callbacks_reader
from ralphd.cli.callbacks_store import Run
from ralphd.engine import findings, state
from ralphd.engine import loop as loop_mod
from ralphd.engine.config import JobConfig
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.state import RunDir, read_events
from tests.component.engine.test_dead_end_parks import GraphHats, faulty_plan
from tests.component.engine.test_input_timeout import MIN, T0, FakeClock
from tests.component.engine.test_stagnation_parks import Claims, split_plan
from tests.conftest import ScriptedRunner, attach_runner
from tests.covers import covers
from tests.event_wait import scaled
from tests.parklib import (LeftParked, ParkedRun, completing_worker, ok, reply,
                           task)

pytestmark = covers("SPEC §4.5", reference=True)

WEEK = 7 * 24 * 60 * MIN
FIXTURE = Path(__file__).parents[2] / "fixtures" / "compat_045" / "parked"


def reminders_due(first_min: int, until_s: float) -> list[float]:
    """The fake-clock times of the series that starts `first_min` after `T0`."""
    due, gap, out = T0 + first_min * MIN, first_min * MIN, []
    while due < until_s:
        out.append(due)
        gap = min(2 * gap, 24 * 60 * MIN)
        due += gap
    return out


def leave_for_a_week(sup, start: float = T0) -> dict:
    """Run the job with nobody there until 7 days after `start`. Returns what
    the first wait saw and when each reminder went out."""
    clock = FakeClock(start).install(sup)
    sup._INPUT_WAIT_SLICE_S = 3600.0
    seen: dict = {"reminders": []}
    emit = sup.run.emit

    def recording(type_, **fields):
        if type_ == "input.reminder":
            seen["reminders"].append(clock.t)
        return emit(type_, **fields)

    async def wait(timeout_s: float) -> bool:
        seen.setdefault("status", sup.run.read_status())
        seen.setdefault("events", len(read_events(sup.run.root)))
        clock.t += timeout_s
        if clock.t >= start + WEEK:
            raise LeftParked
        return sup._pause.is_set()

    sup.run.emit = recording
    sup._wait_pause_event = wait
    with pytest.raises(LeftParked):
        asyncio.run(asyncio.wait_for(sup._run_job_core(), scaled(15)))
    return seen


# -- the rows ----------------------------------------------------------------

def _rejecting_review(sup, prompt=""):
    findings.write_findings_json(sup.run.findings_json_file, [
        {"severity": "blocking", "curable": True, "clause": "requirement A",
         "evidence": "the A output is missing",
         "cured_when": "the A output is there"}])
    return ok({"verdict": "rejected", "reason": "requirement A is unmet"})


def _row(row: int):
    """(plan, script, settings, wake reason) of a run that reaches `row`."""
    rejection = {"review": [_rejecting_review]}
    if row == 2:
        # the one petition leaves nothing else to do, and no judge is asked
        return ([task("001"), task("002", "pending", "001"),
                 task("003", "pending", "002")],
                {"worker": [reply(verdict="no_verdict", petition={
                    "obligation": "task 001 works", "type": "environmental",
                    "evidence": "there is no device"})], "review": []},
                {"vigilant": True}, "petition_hold")
    if row == 3:
        return ([task("001", "validation-failed", validationAttempts=2),
                 task("002", "pending", "001")],
                {"verify": [reply(task_id="001", verdict="rejected",
                                  reason="criterion 2 is not met")]},
                {"vigilant": True}, "validation_exhausted")
    if row == 4:
        return ([task("001", "failed"), task("002", "pending", "001")], {}, {},
                "unreachable_tasks")
    if row == 6:
        hats = GraphHats("cycle", breaks=2)
        return faulty_plan("cycle"), hats.script(), {}, "no_selectable_tasks"
    if row == 7:
        return ([task("001")], {"worker": [reply(verdict="no_verdict")]}, {},
                "stagnation")
    if row == 8:
        return split_plan(), {"worker": [Claims(99)]}, {}, "stagnation"
    if row == 9:
        return None, {"planning": [reply(done=True)]}, {}, "plan_not_accepted"
    if row == 11:
        return ([task("001")], rejection, {"cure_pass_ceiling": 0},
                "cure_ceiling")
    return ([task("001")], rejection,
            {"cure_pass_ceiling": 1, "confirm_last_cure_pass": True},
            "last_cure_pass")


@pytest.mark.parametrize("pause", [True, False],
                         ids=["default", "pause-off"])
@pytest.mark.parametrize("row", [2, 3, 4, 6, 7, 8, 9, 11, 12])
def test_a_week_changes_nothing_at_a_park(
        tmp_path, monkeypatch, capsys, row, pause):
    plan, script, cfg, reason = _row(row)
    run = ParkedRun(tmp_path, monkeypatch, capsys, plan, script,
                    input_timeout_min=1, max_approaches=3,
                    extra={"operator_input_needed_pause": pause}, **cfg)

    seen = leave_for_a_week(run.sup)

    status = run.sup.run.read_status()
    question = status["inputQuestion"]
    assert status["state"] == "awaiting_input"
    assert question == seen["status"]["inputQuestion"]
    assert question["expiresAt"] is None and "onTimeout" not in question

    due = reminders_due(1, T0 + WEEK)
    assert seen["reminders"] == due
    assert [w for w in run.wakes() if w[0] == "input_needed"] == [
        ("input_needed", reason),
        *[("input_needed", "reminder")] * len(due)]

    # nothing but reminders happened: no hat, no cure, no replan, no archive
    assert {e["type"] for e in read_events(run.root)[seen["events"]:]} == {
        "input.reminder", "notification.escalation"}
    assert status["approach"] == 1
    assert status.get("curePasses") in (None, {})
    assert not any((run.root / "approaches").rglob("*"))
    assert not run.events("input.timed_out")
    assert run.hats.phases_seen.count("planning") == {6: 1, 9: 3}.get(row, 0)


# -- a park of a 0.45 run ---------------------------------------------------------

def _load_0_45(tmp_path, monkeypatch) -> LoopSupervisor:
    """A fresh engine over a copy of the fixture, with fake hats."""
    root = tmp_path / "run"
    if not root.exists():
        shutil.copytree(FIXTURE, root)
        (root / "config").mkdir()
    monkeypatch.setattr(loop_mod, "CONFIG_DIR", root / "config")
    (tmp_path / "ws").mkdir(exist_ok=True)
    sup = LoopSupervisor(
        JobConfig(run_id="legacy-045", iterations=30, max_approaches=3,
                  vigilant=False, on_complete="exit", peer_verdict_gate=False,
                  route_task_selection=False, prd_brief=False,
                  input_timeout_min=1, infra_retry_backoff_s=[0.0],
                  infra_retry_backoff_max_s=0.0, infra_outage_budget_s=0.0),
        RunDir(root=root), tmp_path / "ws")
    attach_runner(sup, ScriptedRunner({
        "worker": [completing_worker],
        "review": [reply(verdict="verified")]}))
    return sup


def test_a_0_45_park_past_its_expiry_goes_on_waiting(tmp_path, monkeypatch):
    saved = json.loads((FIXTURE / "status.json").read_text())
    assert saved["engineVersion"].startswith("0.45")
    question = saved["inputQuestion"]
    expired = state.parse_utc(question["expiresAt"])
    sup = _load_0_45(tmp_path, monkeypatch)
    assert T0 > expired

    seen = leave_for_a_week(sup)

    status = sup.run.read_status()
    assert status["state"] == "awaiting_input"
    assert status["inputQuestion"] == question
    assert status["approach"] == 2
    assert not any((sup.run.root / "approaches").rglob("*"))
    assert sup.runner.phases_seen == []  # type: ignore[attr-defined]
    # it fell due long ago: one reminder at once, then the doubling series
    assert seen["reminders"][:3] == [T0, T0 + 2 * MIN, T0 + 6 * MIN]

    # and an answer still releases it
    sup = _load_0_45(tmp_path, monkeypatch)
    FakeClock().install(sup)

    async def answers(timeout_s: float) -> bool:
        sup.answer(waive=["F1"])
        return True

    sup._wait_pause_event = answers
    final = asyncio.run(asyncio.wait_for(sup._run_job_core(), scaled(15)))
    assert final == "succeeded"


def test_the_callbacks_reader_reads_a_0_45_timeout_line(tmp_path):
    root = tmp_path / "runs" / "legacy-045"
    shutil.copytree(FIXTURE, root)
    run = Run.at(tmp_path, "legacy-045")
    lines = (root / "events.jsonl").read_bytes().splitlines(keepends=True)
    assert json.loads(lines[2])["type"] == "input.timed_out"

    reading = callbacks_reader.read_run(
        run, callbacks_reader.Position(),
        launches=[{"id": "launch-1", "offset": 0}])

    assert [(w.type, w.reason) for w in reading.events] == [
        ("input_needed", "cure_ceiling")] * 2
    assert reading.position.offset == sum(map(len, lines))
    now = datetime(2027, 1, 1, tzinfo=UTC)
    # the timeout closed the park before it; the later park is open
    assert callbacks_reader.open_park(
        run, sum(map(len, lines[:3])), now=now) is None
    assert callbacks_reader.open_park(
        run, sum(map(len, lines)), now=now).reason == "cure_ceiling"


def test_a_death_after_a_replaced_question_is_written_still_tells_of_it(
        tmp_path, monkeypatch, capsys):
    """The replacement of a cut last-round question is one status write and
    then its event: the engine dies between the two."""
    plan, script, cfg, _ = _row(12)
    run = ParkedRun(tmp_path, monkeypatch, capsys, plan, script,
                    input_timeout_min=1, **cfg)
    leave_for_a_week(run.sup)
    run.sup.set_cure_pass_ceiling(0)        # the one round that was left

    def dies(*args, **kwargs):
        raise LeftParked

    run.sup.run.emit = dies
    with pytest.raises(LeftParked):
        run.sup.answer()
    replaced = run.sup.run.read_status()["inputQuestion"]
    assert replaced["trigger"] == "cure_rounds_spent"

    run.restart()
    leave_for_a_week(run.sup)

    assert run.sup.run.read_status()["inputQuestion"] == replaced
    assert [(e["trigger"], e["expiresAt"])
            for e in run.events("input.parked")] == [
        ("last_cure_pass", None), ("cure_rounds_spent", None)]
    assert not any((run.root / "approaches").rglob("*"))
