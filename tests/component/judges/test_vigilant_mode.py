"""SPEC §4.4, vigilant mode, observed at the lowest layer that sees it: the supervisor's own methods
over a bare run directory, with a fake verify hat that answers one fixed way.

The clause says four things, and each is a checkpoint here:

* a worker's finished task is claimed (`awaiting-validation`) and a claim a crash left behind is
  still a claim in the next process, while a verified task is never claimed again;
* the task-failure bookkeeping table of `_verify_task`: a verdict of `verified`, a rejected verdict
  with its reason, the third rejection (`failed`, `validation-exhausted`), and a task that reaches
  verify already out of attempts (no verifier is dispatched, one event names it). The rows for a
  verdict-less attempt are owned beside them by `test_verify_no_verdict.py`;
* a plan phase is due when its gate is closed and every task of it is terminal;
* a rewrite of a task's success criteria is restored and flagged, which
  `test_criteria_fingerprint.py` owns beside this module.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from ralphd.engine.runner import IterationResult
from ralphd.engine.state import (
    TASK_FAILURE_VALIDATION_EXHAUSTED,
    VALIDATION_ATTEMPT_LIMIT,
    TASK_TERMINAL_STATUSES,
    due_phase_id,
    phase_is_due,
    read_events,
)
from tests.conftest import make_supervisor
from tests.covers import covers

pytestmark = covers("SPEC §4.4")


class _Verifier:
    """A verify hat that answers every call with one verdict and counts its dispatches."""

    def __init__(self, verdict: str):
        self.verdict = verdict
        self.calls = 0
        self.running = False

    def interrupt(self) -> bool:
        return self.running

    async def run(self, prompt, transcript, **kw) -> IterationResult:
        self.calls += 1
        tid = prompt.split("- **id**: ", 1)[1].split("\n", 1)[0].strip()
        payload = {"task_id": tid, "verdict": self.verdict}
        if self.verdict == "rejected":
            payload["reason"] = "criterion 2 is not met"
        r = IterationResult(exit_code=0, duration_s=1.0)
        r.final_text = json.dumps(payload)
        r.usage = {"input": 1, "output": 1, "totalTokens": 2}
        return r


def _task(tid, status, **fields):
    return {"id": tid, "title": tid, "successCriteria": "the thing is done", "status": status,
            "origin": "planner", "dependsOn": [], "tier": "normal", **fields}


def _supervisor(tmp_path, tasks, verdict="verified", **cfg):
    return make_supervisor(
        tmp_path / "run", run_id="vigilant44", iterations=40, max_approaches=1, vigilant=True,
        on_complete="exit", infra_retry_backoff_s=[0.0], infra_retry_backoff_max_s=0.0,
        infra_outage_budget_s=0.0, tasks=tasks, runner_factory=lambda sup: _Verifier(verdict), **cfg)


def _record(sup, tid="001"):
    return next(t for t in sup.run.read_tasks()["tasks"] if t["id"] == tid)


def test_a_finished_task_is_claimed_and_a_claim_survives_a_new_process(tmp_path):
    sup = _supervisor(tmp_path, [_task("001", "completed"), _task("002", "validated"),
                                 _task("003", "pending")])
    relabelled = sup._relabel_vigilant_claims(sup.run.read_tasks())
    status = {t["id"]: t["status"] for t in relabelled["tasks"]}
    assert status == {"001": "awaiting-validation", "002": "validated", "003": "pending"}

    # the process dies between the worker iteration and its verify iteration: the next process reads the
    # claim off the disk and relabels nothing, so the task is still the one verify is owed
    again = _supervisor(tmp_path, None)
    kept = again._relabel_vigilant_claims(again.run.read_tasks())
    assert {t["id"] for t in kept["tasks"] if t["status"] == "awaiting-validation"} == {"001"}
    assert {t["id"]: t["status"] for t in kept["tasks"]} == status


def test_a_verified_task_is_validated_and_signalled(tmp_path):
    sup = _supervisor(tmp_path, [_task("001", "awaiting-validation")])
    assert asyncio.run(sup._verify_task(_record(sup))) is True
    assert _record(sup)["status"] == "validated"
    assert sup.runner.calls == 1
    signals = [e for e in read_events(sup.run.root) if e.get("type") == "signal"]
    assert [(e["signal"], e["taskId"]) for e in signals] == [("taskVerified", "001")]


@pytest.mark.parametrize(("attempts", "status", "kind"), [
    pytest.param(0, "validation-failed", None, id="first rejection"),
    pytest.param(VALIDATION_ATTEMPT_LIMIT - 1, "failed", TASK_FAILURE_VALIDATION_EXHAUSTED,
                 id="the last attempt"),
])
def test_a_rejection_counts_an_attempt_and_the_last_one_fails_the_task(tmp_path, attempts, status, kind):
    sup = _supervisor(tmp_path, [_task("001", "awaiting-validation", validationAttempts=attempts)],
                      verdict="rejected")
    assert asyncio.run(sup._verify_task(_record(sup))) is False
    record = _record(sup)
    assert record["status"] == status
    assert record["validationAttempts"] == attempts + 1
    assert record["validationNotes"] == "criterion 2 is not met"
    assert record.get("failureKind") == kind


def test_a_task_that_reaches_verify_out_of_attempts_is_failed_without_a_verifier(tmp_path):
    sup = _supervisor(tmp_path, [_task("001", "awaiting-validation",
                                       validationAttempts=VALIDATION_ATTEMPT_LIMIT)])
    assert asyncio.run(sup._verify_task(_record(sup))) is False
    assert sup.runner.calls == 0
    record = _record(sup)
    assert (record["status"], record["failureKind"]) == ("failed", TASK_FAILURE_VALIDATION_EXHAUSTED)
    events = [e for e in read_events(sup.run.root) if e.get("type") == "task.verify_skipped_exhausted"]
    assert [(e["taskId"], e["limit"]) for e in events] == [("001", VALIDATION_ATTEMPT_LIMIT)]


_PHASES = [{"id": "one", "gate": "closed"}, {"id": "two", "gate": "closed"}]


def _plan(statuses, gate="closed", phase="one"):
    phases = [{**p, "gate": gate} if p["id"] == phase else dict(p) for p in _PHASES]
    return {"phases": phases,
            "tasks": [{"id": f"{i:03d}", "phase": phase, "status": s} for i, s in enumerate(statuses, 1)]}


@pytest.mark.parametrize(("data", "due"), [
    pytest.param(_plan(["validated", "completed"]), True, id="validated and completed"),
    pytest.param(_plan(list(TASK_TERMINAL_STATUSES)), True, id="every terminal status, failures included"),
    pytest.param(_plan(["validated", "awaiting-validation"]), False, id="a task still awaiting validation"),
    pytest.param(_plan(["validated", "validation-failed"]), False, id="a task whose verify was rejected"),
    pytest.param(_plan(["validated", "pending"]), False, id="a task not started"),
    pytest.param(_plan([]), False, id="a phase with no task"),
    pytest.param(_plan(["validated"], gate="reviewing"), False, id="a gate under review"),
    pytest.param(_plan(["validated"], gate="passed"), False, id="a gate that passed"),
    pytest.param({"tasks": [{"id": "001", "status": "validated"}]}, False, id="an unphased plan"),
])
def test_a_phase_is_due_when_its_gate_is_closed_and_all_its_tasks_are_terminal(data, due):
    assert phase_is_due(data, "one") is due
    assert due_phase_id(data) == ("one" if due else None)
