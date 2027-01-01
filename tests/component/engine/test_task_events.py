"""SPEC §5.4: what the `task` and `task.verify_rejected` events record.

Each status move once, with the status it came from and the approach it was made
in, across a restart too; an inserted task as a creation; and every rejection of
a verifier with its reason, which the task record alone does not keep.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from ralphd.engine import state
from ralphd.engine.loop import REJECTED_EVENT, rejection_reasons
from ralphd.engine.runner import IterationResult
from tests.conftest import ScriptedRunner, attach_runner, make_supervisor
from tests.covers import covers

pytestmark = covers("SPEC §5.4", reference=True)


def _task(tid: str, status: str = "pending", **over) -> dict:
    return {"id": tid, "title": f"task {tid}", "status": status,
            "successCriteria": f"task {tid} works", **over}


def _supervisor(tmp_path: Path, tasks=None, *, approach: int = 1, **cfg):
    return make_supervisor(tmp_path / "run", run_id="task-events",
                           approach=approach, tasks=tasks, **cfg)


def _moves(sup) -> list[tuple]:
    return [(e["taskId"], e["oldStatus"], e["newStatus"]) for e in
            state.read_events(sup.run.root, types=("task",))]


def _set(sup, **statuses) -> None:
    doc = sup.run.read_tasks()
    for task in doc["tasks"]:
        task["status"] = statuses.get(f"t{task['id']}", task["status"])
    sup.run.write_tasks(doc)


def test_task_events_are_stamped_with_the_approach_that_recorded_them(tmp_path):
    sup = _supervisor(tmp_path, [_task("002")], approach=2)
    sup._emit_task_status("002", "pending", "in-progress")
    sup._emit_task_changes()
    stamps = [e.get("approach") for e in
              state.read_events(sup.run.root, types=("task",))]
    assert stamps and set(stamps) == {2}


def test_a_resumed_process_logs_real_moves_with_their_old_status(tmp_path):
    """The resumed diff's baseline is the log: an unchanged task logs nothing,
    a task the plan moved while no process ran logs the move from the status
    the log last recorded, and a new run's empty log is an empty baseline."""
    sup = _supervisor(tmp_path, [_task("001"), _task("002")])
    assert sup._last_task_snapshot == {}
    sup._emit_task_changes()
    _set(sup, t002="failed")
    sup._emit_task_changes()
    _set(sup, t001="in-progress")               # moved while no process ran
    again = _supervisor(tmp_path)
    assert again._last_task_snapshot == {"001": "pending", "002": "failed"}
    before = len(_moves(again))
    again._emit_task_changes()
    assert _moves(again)[before:] == [("001", "pending", "in-progress")]


def test_a_steer_delete_and_reinsert_under_one_id_logs_a_creation(tmp_path):
    """The plan diff alone sees `failed -> pending`; the insert itself records
    that a new task begins."""
    sup = _supervisor(tmp_path, [_task("001"), _task("003", "failed")])
    sup._emit_task_changes()
    before = len(_moves(sup))
    tools = state.STEER_HAT_TOOLS
    assert tools["task-delete"](sup.run, "003")["deleted"] is True
    assert tools["task-insert"](sup.run, {
        "id": "003", "title": "a different task under the reused id",
        "successCriteria": "the new dependent works",
        "dependsOn": ["001"]})["inserted"] is True
    sup._emit_task_changes()
    assert ("003", None, "pending") in _moves(sup)[before:]


def _ok(payload: dict) -> IterationResult:
    result = IterationResult(exit_code=0)
    result.final_text = json.dumps(payload)
    result.duration_s = 1.0
    result.usage = {"input": 1, "output": 1, "totalTokens": 2}
    return result


def test_every_real_verify_rejection_is_an_event_in_order(tmp_path):
    reasons = ["rejection one: no test", "rejection two: flaky",
               "rejection three: still red"]
    left = iter(reasons)
    sup = _supervisor(
        tmp_path, [_task("001", "validation-failed", validationAttempts=0),
                   _task("002", dependsOn=["001"])],
        vigilant=True, max_approaches=2, iterations=30, on_complete="exit",
        route_task_selection=False)
    attach_runner(sup, ScriptedRunner({
        "worker": [lambda s, p: _ok({"verdict": "complete", "task_id": "001"})],
        "verify": [lambda s, p: _ok({"task_id": "001", "verdict": "rejected",
                                     "reason": next(left)})]}))

    class Parked(Exception):
        """001 used up its attempts: the run parks."""

    async def park(*args, **kwargs):
        raise Parked

    sup._park_until_resumed = park
    with pytest.raises(Parked):
        asyncio.run(sup._step_worker())

    events = state.read_events(sup.run.root, types=[REJECTED_EVENT])
    assert [(e["taskId"], e["attempt"], e["reason"]) for e in events] == [
        ("001", n, reason) for n, reason in enumerate(reasons, start=1)]
    [spent] = [t for t in sup.run.read_tasks()["tasks"] if t["id"] == "001"]
    assert [r["reason"] for r in rejection_reasons(events, spent)] == reasons


def test_a_run_dir_with_no_rejection_events_still_has_the_latest_reason():
    task = _task("002", "failed", validationAttempts=3,
                 validationNotes="attempt three: load test still red")
    assert rejection_reasons([], task) == [
        {"attempt": 3, "reason": "attempt three: load test still red"}]
