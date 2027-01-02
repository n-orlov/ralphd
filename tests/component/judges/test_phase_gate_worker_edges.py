"""PRD v0.37 requirements B.6 and B.7: while a gate before the last phase is
not `passed`, a worker's `plan_complete` verdict is refused (the refusal names
the phase), and the review that is due is the open phase's (scope "phase"),
never the final one, however its tasks ended. A stalled approach parks and is
not reviewed.

`LoopSupervisor._step_worker` is driven with fake hats over a hand-seeded
`tasks.json`; nothing sleeps."""

from __future__ import annotations

import asyncio
import json

import pytest

from ralphd.engine.runner import IterationResult
from ralphd.engine.state import atomic_write_json
from tests.conftest import ScriptedRunner, make_supervisor


def _ok(text: str) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = text
    r.duration_s = 1.0
    r.usage = {"input": 1, "output": 1, "totalTokens": 2}
    return r


def _reply(**payload):
    return lambda sup, prompt="": _ok(json.dumps(payload))


def _phases(one_gate="closed"):
    return [{"id": "one", "title": "Phase one", "reviewFocus": "f1",
             "gate": one_gate, "records": []},
            {"id": "two", "title": "Phase two", "reviewFocus": "f2",
             "gate": "closed", "records": []}]


class _Review:
    """The review fake: records the prompt and the iteration meta it ran
    under, and passes."""

    def __init__(self):
        self.seen: list[dict] = []

    def __call__(self, sup, prompt=""):
        n = sup.iterations_used
        meta = json.loads((sup.run.iteration_dir(n) / "meta.json").read_text())
        self.seen.append({"meta": meta, "prompt": prompt})
        return _ok(json.dumps({"verdict": "verified", "reason": "fine"}))


def _build(tmp_path, tasks, worker, *, phases=None, **cfg):
    review = _Review()
    sup = make_supervisor(
        tmp_path / "run", ScriptedRunner({"worker": worker,
                                          "review": [review]}),
        run_id="phase-gate-worker-edges", cfg_defaults=False,
        max_approaches=1, vigilant=False, on_complete="exit",
        infra_retry_backoff_s=[0.0], infra_retry_backoff_max_s=0.0,
        infra_outage_budget_s=0.0, approach=1, iterations=20,
        tasks=tasks, **cfg)
    atomic_write_json(sup.run.tasks_file, {
        "version": 1, "tasks": [dict(t) for t in tasks],
        "phases": phases if phases is not None else _phases()})
    return sup, review


class _Parked(BaseException):
    """No `Exception`: the engine would turn one into a failed run."""


def _parked_question(sup) -> dict:
    """Run the worker step until it parks; the question it asks."""
    async def parked():
        raise _Parked

    sup._park_until_resumed = parked
    with pytest.raises(_Parked):
        asyncio.run(sup._step_worker())
    return sup.run.read_status()["inputQuestion"]


def _events(sup, kind):
    return [json.loads(l) for l in
            (sup.run.root / "events.jsonl").read_text().splitlines()
            if l.strip() and json.loads(l).get("type") == kind]


class _PhaseTwoStarts(SystemExit):
    """Ends the engine from a hat's script."""


def _next_phase_starts(sup, prompt=""):
    raise _PhaseTwoStarts


@pytest.mark.parametrize("status,worker", [
    ("in-progress", [_reply(verdict="complete", task_id="001")]),
    ("completed", []), ("failed", []), ("skipped", [])])
def test_the_review_that_is_due_is_the_open_phase_s(tmp_path, status, worker):
    tasks = [{"id": "001", "title": "t1", "status": status, "phase": "one",
              "successCriteria": "c1"},
             {"id": "002", "title": "t2", "status": "pending", "phase": "two",
              "successCriteria": "c2"}]
    sup, review = _build(tmp_path, tasks, [*worker, _next_phase_starts])

    with pytest.raises(_PhaseTwoStarts):
        asyncio.run(sup._step_worker())

    assert len(review.seen) == 1, "exactly one review ran, the phase review"
    [seen] = review.seen
    assert seen["meta"]["scope"] == "phase"
    assert seen["meta"]["planPhase"] == "one"
    assert "## Phase review" in seen["prompt"]
    assert [e["planPhase"] for e in _events(sup, "phase_gate.due")] == ["one"]
    assert [e["planPhase"] for e in _events(sup, "phase_gate.passed")] == ["one"]
    assert not [e for e in _events(sup, "signal")
                if e.get("signal") == "VERIFIED"]


def test_doomed_plan_unverifiable_dispatches_the_open_phase_review(tmp_path):
    """v0.41 A (SPEC §4.6) retired the behaviour this node was named for: the
    declared `doomed_plan_unverifiable` edge is no longer taken, because an
    unreachable plan is a dead end and is never reviewed -- the open phase's
    review included. The node keeps its id (the shim guard freezes the
    reference lists) and now asserts the replacement: the plan parks as a
    dead end before any worker iteration, and no review of any scope runs."""
    class _Parked(Exception):
        pass

    tasks = [{"id": "001", "title": "t1", "status": "failed", "phase": "one",
              "successCriteria": "c1"},
             {"id": "002", "title": "t2", "status": "pending", "phase": "one",
              "dependsOn": ["001"], "successCriteria": "c2"}]
    sup, review = _build(tmp_path, tasks, [_reply(verdict="no_verdict")])

    async def parked():
        raise _Parked()

    sup._park_until_resumed = parked
    with pytest.raises(_Parked):
        asyncio.run(sup._step_worker())
    assert review.seen == [], "no review runs for an unreachable plan"
    assert not _events(sup, "phase_gate.due")
    assert sup.run.read_status()["deadEnd"]["kind"] == "unreachable"
    assert sup.runner.calls.get("worker", 0) == 0, (
        "a doomed plan stops before any worker iteration")


def test_a_petition_in_the_open_phase_parks_and_its_review_does_not_start(
        tmp_path):
    tasks = [{"id": "001", "title": "t1", "status": "petitioned",
              "phase": "one", "successCriteria": "c1"},
             {"id": "002", "title": "t2", "status": "pending", "phase": "two"}]
    sup, review = _build(tmp_path, tasks, [_reply(verdict="no_verdict")])
    question = _parked_question(sup)
    assert question["kind"] == "petition_hold"
    assert question["heldTasks"][0]["dependents"] == ["002"]
    assert review.seen == [] and sup.runner.phases_seen == []


@pytest.mark.parametrize("edge,tasks,worker", [
    ("verdict_ready",
     [{"id": "001", "title": "t", "status": "in-progress",
       "successCriteria": "c"}],
     _reply(verdict="complete", task_id="001")),
])
def test_a_plan_without_phases_still_reaches_the_final_review(
        tmp_path, edge, tasks, worker):
    """Control: the redirect never applies when there are no phases."""
    sup, review = _build(tmp_path, tasks, [worker], phases=[])
    atomic_write_json(sup.run.tasks_file, {
        "version": 1, "tasks": [dict(t) for t in tasks]})
    outcome = asyncio.run(sup._step_worker())
    assert outcome == ("advance", "review", edge)
    assert review.seen == []


def test_the_open_last_phase_still_reaches_the_final_review(tmp_path):
    """Control: with every earlier gate passed, the open phase is the last,
    which has no gate; the edge goes to the final review."""
    tasks = [{"id": "001", "title": "t", "status": "in-progress",
              "phase": "two", "successCriteria": "c"}]
    sup, review = _build(tmp_path, tasks, [_reply(verdict="complete",
                                                  task_id="001")],
                         phases=_phases("passed"))
    outcome = asyncio.run(sup._step_worker())
    assert outcome == ("advance", "review", "verdict_ready")
    assert review.seen == []


def _all_done_plan():
    return [{"id": "001", "title": "t1", "status": "completed",
             "phase": "one", "successCriteria": "c1"},
            {"id": "002", "title": "t2", "status": "completed",
             "phase": "two", "successCriteria": "c2"}]


def test_plan_complete_is_refused_while_a_gate_before_the_last_phase_is_not_passed(tmp_path):
    sup, _review = _build(tmp_path, _all_done_plan(),
                          [_reply(verdict="plan_complete")])
    data = sup.run.read_tasks()
    # every task is terminal, so the only reason left to refuse is the gate
    assert sup._outstanding_for_completion(data) == []
    errors = sup._apply_worker_plan_complete_report(
        {"verdict": "plan_complete"}, None, data)
    assert len(errors) == 1
    assert "'one'" in errors[0] and "not passed" in errors[0]
    # once the gate passed, the same claim is honoured
    data["phases"][0]["gate"] = "passed"
    assert sup._apply_worker_plan_complete_report(
        {"verdict": "plan_complete"}, None, data) == []


def test_a_stall_on_a_phased_plan_parks_and_is_not_reviewed(tmp_path):
    tasks = [{"id": "001", "title": "t1", "status": "pending", "phase": "one",
              "successCriteria": "c1"},
             {"id": "002", "title": "t2", "status": "pending", "phase": "two",
              "successCriteria": "c2"}]
    sup, review = _build(tmp_path, tasks, [_reply(verdict="no_verdict")])
    question = _parked_question(sup)
    assert question["deadEndKind"] == "stagnation"
    assert review.seen == [], "a stagnant approach is not sent to review"
    assert not (sup.run.root / "approaches" / "01").exists()
