"""Black-box test for task 059: the no-progress escalation guard must not
count instant agent-startup/infra failures (e.g. no LLM credentials -- the
agent process exits nonzero in well under a second, having done no
observable work at all) as approach-burning evidence.

Live incident this guards against: with no LLM credentials, 11 consecutive
~0.6s nonzero-exit iterations burned through all 3 approaches and hit
state=failed in seven seconds flat, without ever attempting real work.

Task 010 (#5) changed one thing about this shape, deliberately: an instant
zero-work failure is an infra fault, so it now goes through the infra-retry
wrapper first -- it is retried on the backoff schedule and REFUNDED, so
`iterationsUsed` no longer counts the failed attempts (the iteration
directories on disk still do, and are asserted here instead). The fail-fast
itself is unchanged: MAX_CONSECUTIVE_INSTANT_FAILURES identical instant
failures still abort with the same diagnosis, in seconds, without burning an
approach. Task 010 (B.4): the backoff schedule is all zeros, from the shared
stub-`pi` launcher and the shared supervisor harness alike (nothing here is
about the schedule -- the streak is what ends the run);
tests/test_instant_infra_retry.py proves the fast-fail against the real default
4h outage budget.

The nodes whose result depends on an attempt being "instant" drive the whole
job loop (`run_job`) on scripted attempts that report a 0.6 s duration. The
engine decides "instant" from the attempt's own measured wall time
(< INSTANT_FAILURE_MAX_DURATION_S, 5 s), so with a spawned engine and stub a
loaded agent that took longer than that to start the stub turned an instant
failure into an ordinary one. The scripted attempt makes the duration the
test's input. The work-fault half and the stagnation node do not depend on
that limit and keep their spawned engine.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import atomic_write_json
from tests.component.engine.test_instant_infra_retry import _instant_crash, _ok_result
from tests.conftest import LiveRun, ScriptedRunner, make_supervisor
from tests.event_wait import SCALE_ENV

__all__ = ["engine_factory"]

NO_CREDENTIALS = "stub: simulated instant startup failure (no LLM credentials)"

# How long a whole job of this module may take before the node calls it hung: the plain 60 s of
# the `wait_engine_exit(e, timeout=60)` over a real engine, and like it the same on every agent
# class. Never `scaled()`: `test_every_in_process_job_keeps_the_exit_bound_on_every_agent_class`.
JOB_EXIT_BOUND_S = 60


def _plan(sup: LoopSupervisor, _prompt: str) -> IterationResult:
    atomic_write_json(sup.run.root / "plan-proposal.json", {"version": 1, "tasks": [
        {"id": task_id, "title": f"do thing {task_id}",
         "successCriteria": f"thing {task_id} is done"}
        for task_id in ("001", "002")
    ]})
    result = _ok_result()
    result.final_text = "planned\n" + json.dumps(
        {"proposal_path": "plan-proposal.json", "summary": "planned"})
    return result


def _no_credentials(_sup: LoopSupervisor, _prompt: str) -> IterationResult:
    return _instant_crash(NO_CREDENTIALS)


def _run_to_the_end(root: Path, script: dict) -> tuple[str, LoopSupervisor]:
    """The whole job loop over scripted attempts: `script` is
    `{phase: [step, ...]}`, the last step of a phase repeating."""
    sup = make_supervisor(
        root, ScriptedRunner(script), run_id="e2e", prd=True,
        status={"state": "starting"}, on_complete="exit", max_approaches=3,
        iterations=30)
    state = asyncio.run(asyncio.wait_for(sup.run_job(), JOB_EXIT_BOUND_S))
    return state, sup


def _iteration_phases(sup: LoopSupervisor) -> list[str]:
    return [json.loads((d / "meta.json").read_text())["phase"]
            for d in sorted((sup.run.root / "iterations").iterdir())]


def test_instant_planning_failures_abort_fast_without_burning_approaches(tmp_path):
    state, sup = _run_to_the_end(tmp_path, {"planning": [_no_credentials]})
    assert state == "aborted"
    status = sup.run.read_status()
    # Must fail fast via the instant-failure carve-out (state=aborted, a
    # clear diagnostic reason) -- NOT via the no-progress escalation path
    # (which would eventually also reach a terminal failure, but only
    # after silently burning through all 3 approaches).
    assert status["state"] == "aborted"
    assert "credential" in status["reason"].lower() or "instant" in status["reason"].lower()
    # Never got past approach 1 -- the carve-out must trip well before any
    # approach-switch, in exactly MAX_CONSECUTIVE_INSTANT_FAILURES (3)
    # iterations, although every planning attempt would keep failing.
    assert status["approach"] == 1
    # Task 010: all three attempts were retried as infra faults, so they are
    # refunded -- the broken environment costs the job no iteration budget.
    assert status["iterationsUsed"] == 0
    assert _iteration_phases(sup) == ["planning", "planning", "planning"]


def test_instant_worker_failures_abort_fast_without_burning_approaches(tmp_path):
    # Planning succeeds normally, producing tasks.json, then every worker
    # iteration after that fails instantly -- mirrors the real incident,
    # where planning itself never even ran under the broken credentials (it
    # presumably used a cached/earlier tasks.json) and only the worker loop
    # kept crashing.
    state, sup = _run_to_the_end(
        tmp_path, {"planning": [_plan], "worker": [_no_credentials]})
    assert state == "aborted"
    status = sup.run.read_status()
    assert status["state"] == "aborted"
    assert "credential" in status["reason"].lower() or "instant" in status["reason"].lower()
    assert status["approach"] == 1
    # 1 planning + 3 consecutive instant worker failures on disk, not 1 + 9
    # (which would mean 3 approaches' worth of the OLD stagnation guard fired
    # instead of the carve-out). Only the healthy planning iteration is
    # charged: task 010 refunds the three retried instant attempts.
    assert status["iterationsUsed"] == 1
    assert _iteration_phases(sup) == ["planning", "worker", "worker", "worker"]
    tasks = sup.run.read_tasks()["tasks"]
    assert [t["status"] for t in tasks] == ["pending", "pending"]


def test_claim_rollback_is_two_directional_by_fault_class(tmp_path_factory):
    """Task 123 (#60): the harness's pre-spawn `in-progress` claim (task
    116) on the task a worker iteration is assigned must be rolled back to
    the task's PRIOR status when that iteration never reaches the model at
    all (an infra fault -- reuses the exact instant-startup-failure shape
    the two tests above already assert the terminal state for), but must
    be LEFT `in-progress` when the iteration genuinely reached the model
    and failed doing real work on it (a `work` fault) -- a real, if
    unsuccessful, attempt is not the same claim as a bet that never paid
    off, and rolling it back too would erase that the task was actually
    being worked on.

    Two separate runs, each over its OWN tmp dir: the two directions need
    two independent run dirs.
    """
    # Direction 1: infra fault (never reached the model) -> rolled back to
    # `pending` -- the same scripted instant failures as the test above,
    # asserted independently here so this node's own two assertions do not
    # depend on that test surviving unmodified.
    state, sup = _run_to_the_end(
        tmp_path_factory.mktemp("infra_fault"),
        {"planning": [_plan], "worker": [_no_credentials]})
    assert state == "aborted"
    infra_tasks = sup.run.read_tasks()["tasks"]
    assert [t["status"] for t in infra_tasks] == ["pending", "pending"]

    # Direction 2: work fault (reached the model, failed doing the task) ->
    # left `in-progress`, never silently reverted to `pending`. Because
    # this is the run's last (and only) approach, the worker never seeing
    # a verdict across 3 iterations trips the SAME last-approach
    # stagnation guard as `test_genuine_stagnation_guard_still_holds_
    # exhausted` below -- v0.36 requirement F.1 means it archives the
    # approach and holds `exhausted` on `approaches` rather than exiting
    # `failed` or parking.
    e_work = LiveRun(
        tmp_path_factory.mktemp("work_fault"),
        {"run_id": "e2e", "iterations": 12, "max_approaches": 1, "on_complete": "exit"},
        stub_env={"STUB_TASKS": "1", "STUB_WORKER_WORK_FAULT": "1"})
    try:
        status = e_work.wait_state(("exhausted",), timeout=60)
        assert status["exhaustedBudget"] == "approaches"
        assert status["state"] != "failed"
        assert status.get("verdict") is None, status
        work_tasks = json.loads((e_work.run_dir / "tasks.json").read_text())["tasks"]
        assert len(work_tasks) == 1
        assert work_tasks[0]["status"] == "in-progress"
    finally:
        e_work.stop()


def test_genuine_stagnation_guard_still_holds_exhausted(engine_factory):
    """Regression check: genuine no-progress (a worker that runs to
    completion every time but never changes tasks.json -- no crash, no
    instant exit) must still trip the ordinary 3-iterations-no-progress
    guard exactly as before task 059 -- but v0.36 requirement F.1 changed
    what tripping it means on the LAST approach (`max_approaches=1` here,
    so every approach is the last one): the approach is archived and the
    run holds `exhausted` on `approaches` instead of exiting `failed`
    silently or parking. The old `verdict: "unverified"` was written BY the
    `failed` ending, so its current-behaviour counterpart is asserted
    instead: a held run carries no settled verdict."""
    e = engine_factory(job={"on_complete": "exit", "max_approaches": 1},
                       stub_env={"STUB_WORKER_STALLS": "1"})
    status = e.wait_state(("exhausted",), timeout=60)
    assert status["exhaustedBudget"] == "approaches"
    assert status.get("pauseReason") is None
    assert status["state"] != "failed"
    assert status.get("verdict") is None, status


class _BoundRecorded(Exception):
    """Ends a node at its first wait for a whole job."""


@pytest.mark.parametrize("agent_scale", ["1", "3", "4"])
@pytest.mark.parametrize("node", [
    "test_instant_planning_failures_abort_fast_without_burning_approaches",
    "test_instant_worker_failures_abort_fast_without_burning_approaches",
    "test_claim_rollback_is_two_directional_by_fault_class",
])
def test_every_in_process_job_keeps_the_exit_bound_on_every_agent_class(
        monkeypatch, tmp_path_factory, node, agent_scale):
    """Loads this module afresh at the wait scale of an agent class (so a bound computed at import
    is seen too), runs the node and records how long it would wait for its job to end: 60 s."""
    monkeypatch.setenv(SCALE_ENV, agent_scale)
    spec = importlib.util.spec_from_file_location("_no_progress_at_scale", __file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    bounds = []

    def wait_for(awaitable, timeout):
        bounds.append(timeout)
        awaitable.close()
        raise _BoundRecorded

    monkeypatch.setattr(asyncio, "wait_for", wait_for)
    with pytest.raises(_BoundRecorded):
        getattr(module, node)(
            tmp_path_factory if "claim_rollback" in node else tmp_path_factory.mktemp("job"))
    assert bounds == [60]
