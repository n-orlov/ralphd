"""v0.41 A.1 / A.2 / A.4: the four dead-end kinds are detected by the engine at
their own loop points; an unreachable plan is never reviewed; `dead_end: pause`
parks `unreachable` and `validation_exhausted`.

Every node drives the real `_step_worker` with fake hats (a per-phase script) and
a recording stand-in for the park's wait; none sleeps. The resolver is a later
task's seam (`_dispatch_dead_end_resolver`): the nodes that need to see the
`resolving` state install a spy there, which reads status.json while the
resolver would be working and then does nothing.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from ralphd.engine.runner import IterationResult
from tests.conftest import ScriptedRunner, attach_runner, make_supervisor
from tests.covers import covers
from tests.event_wait import scaled, wait_bound

pytestmark = covers("SPEC §4.6", reference=True)

FAKE_NOW = 1_800_000_000.0


class _Parked(Exception):
    """Raised by the stubbed park wait: the run reached `awaiting_input`."""


def _ok(payload: dict | str) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = payload if isinstance(payload, str) else json.dumps(payload)
    r.duration_s = 1.0
    r.usage = {"input": 1, "output": 1, "totalTokens": 2}
    return r


def _task(tid: str, status: str = "pending", **over) -> dict:
    task = {"id": tid, "title": f"task {tid}", "status": status,
            "successCriteria": f"task {tid} works"}
    task.update(over)
    return task


def _supervisor(tmp_path: Path, tasks: list[dict], **cfg):
    defaults = dict(
        run_id="dead-end", cfg_defaults=False, max_approaches=2,
        vigilant=False, on_complete="exit", iterations=30,
        route_task_selection=False, infra_retry_backoff_s=[0.0],
        infra_retry_backoff_max_s=0.0, infra_outage_budget_s=0.0,
        approach=1, tasks=tasks)
    defaults.update(cfg)
    sup = make_supervisor(tmp_path / "run", **defaults)
    sup._now_epoch = lambda: FAKE_NOW
    return sup


def _events(sup, kind: str | None = None) -> list[dict]:
    path = sup.run.root / "events.jsonl"
    evs = [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
    return [e for e in evs if kind is None or e.get("type") == kind]


def _status(sup) -> dict:
    return json.loads((sup.run.root / "status.json").read_text())


def _park_recorder(sup) -> dict:
    snapshot: dict = {}

    async def parked():
        snapshot.update(sup.run.read_status())
        raise _Parked()

    sup._park_until_resumed = parked
    return snapshot


def _resolver_spy(sup) -> list[dict]:
    """Record the `deadEnd` status while the resolver would be working."""
    seen: list[dict] = []

    async def spy(kind, task_ids):
        seen.append(dict(sup.run.read_status().get("deadEnd") or {}))
        phases = getattr(sup.runner, "phases_seen", None)
        if phases is not None:
            seen[-1]["phasesSeen"] = list(phases)
        return None

    sup._dispatch_dead_end_resolver = spy
    return seen


def _no_task_worker(sup, prompt):
    return _ok({"verdict": "no_verdict"})


def _completing_worker(sup, prompt):
    doc = sup.run.read_tasks()
    claimed = [t["id"] for t in doc["tasks"] if t.get("status") == "in-progress"]
    for t in doc["tasks"]:
        if t["id"] in claimed:
            t["status"] = "completed"
    sup.run.write_tasks(doc)
    return _ok({"verdict": "complete", "task_id": claimed[0]})


def _completing_worker_vigilant(sup, prompt):
    """What a vigilant worker's completion looks like on disk: the task
    waits for its verifier."""
    doc = sup.run.read_tasks()
    claimed = [t["id"] for t in doc["tasks"] if t.get("status") == "in-progress"]
    for t in doc["tasks"]:
        if t["id"] in claimed:
            t["status"] = "awaiting-validation"
    sup.run.write_tasks(doc)
    return _ok({"verdict": "complete", "task_id": claimed[0]})


def _rejecting_verify(sup, prompt):
    """Rejects task 001 (so it exhausts) and verifies anything else."""
    doc = sup.run.read_tasks()
    tid = next(t["id"] for t in doc["tasks"]
               if t.get("status") == "awaiting-validation")
    if tid != "001":
        return _ok({"task_id": tid, "verdict": "verified"})
    return _ok({"task_id": tid, "verdict": "rejected",
                "reason": "criterion 2 is not met"})


def _detected(sup) -> list[dict]:
    return _events(sup, "dead_end.detected")


# -- unreachable ------------------------------------------------------------

def _unreachable_plan() -> list[dict]:
    return [
        _task("001", "failed"),
        _task("002", "pending", dependsOn=["001"]),
    ]


def test_unreachable_is_detected_with_its_tasks_and_status(tmp_path):
    sup = _supervisor(tmp_path, _unreachable_plan())
    attach_runner(sup, ScriptedRunner({"worker": [_no_task_worker]}))
    resolving = _resolver_spy(sup)
    snapshot = _park_recorder(sup)

    with pytest.raises(_Parked):
        asyncio.run(sup._step_worker())

    [ev] = _detected(sup)
    assert ev["kind"] == "unreachable"
    assert ev["taskIds"] == ["001", "002"]
    assert ev["approach"] == 1
    assert resolving == [{"kind": "unreachable", "tasks": ["001", "002"],
                          "approach": 1, "state": "resolving",
                          "phasesSeen": []}]
    assert snapshot["deadEnd"] == {"kind": "unreachable",
                                   "tasks": ["001", "002"], "approach": 1,
                                   "state": "escalated"}


@pytest.mark.parametrize("setting", ["resolve", "pause"])
def test_an_unreachable_plan_is_never_reviewed_and_spends_no_cure_pass(
        tmp_path, setting):
    """A sweep that depends on a task that fails its third validation: the
    next phase is dead-end handling (`resolving` under `resolve`, a park under
    `pause`) and no review hat is ever dispatched."""
    plan = [
        _task("001", "validation-failed", validationAttempts=2),
        _task("002", "pending", title="sweep", dependsOn=["001"]),
    ]
    sup = _supervisor(tmp_path, plan, dead_end=setting, vigilant=True)
    runner = attach_runner(sup, ScriptedRunner({
        "verify": [_rejecting_verify],
        "worker": [_completing_worker_vigilant],
        "review": [lambda s, p: _ok({"verdict": "verified"})]}))
    resolving = _resolver_spy(sup)
    snapshot = _park_recorder(sup)

    with pytest.raises(_Parked):
        asyncio.run(sup._step_worker())

    assert "review" not in runner.phases_seen, runner.phases_seen
    assert runner.phases_seen == ["worker", "verify"], runner.phases_seen
    assert not _events(sup, "operator_escalation")
    assert sup._cure_passes_for_approach(1) == 0
    assert snapshot["state"] == "awaiting_input"
    assert snapshot["deadEnd"]["state"] == "escalated"
    if setting == "resolve":
        # the exhausted task, then the plan it makes unreachable
        assert [(r["kind"], r["state"]) for r in resolving] == [
            ("validation_exhausted", "resolving"),
            ("unreachable", "resolving")]
        assert snapshot["deadEnd"]["kind"] == "unreachable"
        assert snapshot["deadEnd"]["tasks"] == ["001", "002"]
    else:
        assert resolving == [], "pause never dispatches the resolver"
        assert snapshot["deadEnd"]["kind"] == "validation_exhausted"


def test_pause_parks_unreachable_with_a_question_naming_kind_and_tasks(tmp_path):
    sup = _supervisor(tmp_path, _unreachable_plan(), dead_end="pause")
    attach_runner(sup, ScriptedRunner({"worker": [_no_task_worker]}))
    snapshot = _park_recorder(sup)

    with pytest.raises(_Parked):
        asyncio.run(sup._step_worker())

    assert snapshot["state"] == "awaiting_input"
    assert snapshot["pauseReason"] == "operator_input_needed"
    question = snapshot["inputQuestion"]
    assert question["kind"] == "dead_end"
    assert question["deadEndKind"] == "unreachable"
    assert question["tasks"] == ["001", "002"]
    assert "unreachable" in question["text"]
    assert "001" in question["text"] and "002" in question["text"]
    assert question["expiresAt"] is None
    assert any(e["type"] == "input.parked" for e in _events(sup))


def test_an_answer_releases_the_park_and_a_repaired_plan_runs_on(tmp_path):
    sup = _supervisor(tmp_path, _unreachable_plan(), dead_end="pause")
    runner = attach_runner(sup, ScriptedRunner({
        "worker": [_completing_worker, _no_task_worker]}))
    parks = []

    async def parked():
        parks.append(sup.run.read_status())
        # the operator repairs the plan, then answers
        doc = sup.run.read_tasks()
        for t in doc["tasks"]:
            if t["id"] == "002":
                t["dependsOn"] = []
        sup.run.write_tasks(doc)
        # the public entry the API and `ralphctl answer` use
        record = sup.answer()
        assert record["outcome"] == "dead_end_released"
        assert record["tasks"] == ["001", "002"]
        return 0.0

    sup._park_until_resumed = parked
    outcome = asyncio.run(sup._step_worker())

    assert len(parks) == 1
    # 002 ran after the repair; the failed 001 then routes the run on to review
    assert outcome[1] == "review"
    assert runner.calls.get("worker", 0) >= 1
    assert {t["id"]: t["status"] for t in sup.run.read_tasks()["tasks"]}[
        "002"] == "completed"
    assert "deadEnd" not in _status(sup)
    assert [e["outcome"] for e in _events(sup, "input.answered")] == [
        "dead_end_released"]


def test_an_answer_with_any_option_is_refused_and_leaves_the_park(tmp_path):
    from ralphd.engine import answer as answering

    sup = _supervisor(tmp_path, _unreachable_plan(), dead_end="pause")
    attach_runner(sup, ScriptedRunner({"worker": [_no_task_worker]}))
    _park_recorder(sup)
    with pytest.raises(_Parked):
        asyncio.run(sup._step_worker())

    for options in ({"waive": ["F1"]}, {"cure_rounds": 0},
                    {"secret_handled": True}):
        with pytest.raises(answering.AnswerRefused):
            sup.answer(**options)
    assert _status(sup)["state"] == "awaiting_input"
    assert not _events(sup, "input.answered")


# -- no_selectable ----------------------------------------------------------

def test_no_selectable_is_detected_at_the_graph_fault(tmp_path):
    plan = [_task("001", dependsOn=["002"]), _task("002", dependsOn=["001"])]
    sup = _supervisor(tmp_path, plan)
    attach_runner(sup, ScriptedRunner({"worker": [_no_task_worker]}))
    resolving = _resolver_spy(sup)

    outcome = asyncio.run(sup._step_worker())

    assert outcome == ("advance", "replan", "unschedulable_task_graph")
    [ev] = _detected(sup)
    assert ev["kind"] == "no_selectable"
    assert ev["taskIds"] == ["001", "002"]
    assert ev["approach"] == 1
    assert [r["state"] for r in resolving] == ["resolving"]
    assert _status(sup)["deadEnd"] == {
        "kind": "no_selectable", "tasks": ["001", "002"], "approach": 1,
        "state": "escalated"}


# -- stagnation -------------------------------------------------------------

def test_stagnation_is_detected_when_the_guard_fires(tmp_path):
    plan = [_task("001"), _task("002", dependsOn=["001"])]
    sup = _supervisor(tmp_path, plan)
    attach_runner(sup, ScriptedRunner({"worker": [_no_task_worker]}))
    resolving = _resolver_spy(sup)

    outcome = asyncio.run(sup._step_worker())

    assert outcome == ("advance", "replan", "stagnation_exhausted")
    [ev] = _detected(sup)
    assert ev["kind"] == "stagnation"
    assert ev["taskIds"] == ["001", "002"]
    assert ev["approach"] == 1
    assert [r["state"] for r in resolving] == ["resolving"]
    assert resolving[0]["tasks"] == ["001", "002"]
    assert _status(sup)["deadEnd"] == {
        "kind": "stagnation", "tasks": ["001", "002"], "approach": 1,
        "state": "escalated"}


def test_stagnation_on_the_last_iteration_the_budget_allows_is_detected(
        tmp_path):
    """The guard firing on the budget's last iteration is still the
    `stagnation` dead end: detected and recorded before the budget tail."""
    plan = [_task("001"), _task("002", dependsOn=["001"])]
    # the guard fires on the fourth no-task iteration of this plan (the first
    # pass claims 001, which is progress)
    sup = _supervisor(tmp_path, plan, iterations=4)
    runner = attach_runner(sup, ScriptedRunner({"worker": [_no_task_worker]}))
    resolving = _resolver_spy(sup)

    outcome = asyncio.run(sup._step_worker())

    assert outcome == ("tail",)
    assert runner.calls.get("worker", 0) == 4 and not sup.budget_left()
    [ev] = _detected(sup)
    assert ev["kind"] == "stagnation"
    assert ev["taskIds"] == ["001", "002"]
    assert [r["tasks"] for r in resolving] == [["001", "002"]]
    assert _status(sup)["deadEnd"] == {
        "kind": "stagnation", "tasks": ["001", "002"], "approach": 1,
        "state": "escalated"}


# -- validation_exhausted ---------------------------------------------------

def _exhausting_plan() -> list[dict]:
    return [_task("001", "validation-failed", validationAttempts=2),
            _task("002", "pending")]


def test_validation_exhausted_is_detected_before_the_next_task_is_picked(
        tmp_path):
    sup = _supervisor(tmp_path, _exhausting_plan(), vigilant=True)
    runner = attach_runner(sup, ScriptedRunner({
        "verify": [_rejecting_verify],
        "worker": [_completing_worker_vigilant, _completing_worker_vigilant,
                   _no_task_worker]}))
    resolving = _resolver_spy(sup)

    asyncio.run(sup._step_worker())

    [ev] = _detected(sup)
    assert ev["kind"] == "validation_exhausted"
    assert ev["taskIds"] == ["001"]
    assert ev["approach"] == 1
    assert [r["state"] for r in resolving] == ["resolving"]
    assert resolving[0]["tasks"] == ["001"]
    # detected before the scheduler picked 002: only the retry of 001 and
    # its verify had run when the resolver was asked
    assert resolving[0]["phasesSeen"] == ["worker", "verify"]
    # resolve with nothing resolved follows the 0.40 path: 002 ran
    statuses = {t["id"]: t["status"] for t in sup.run.read_tasks()["tasks"]}
    assert statuses["001"] == "failed" and statuses["002"] in (
        "completed", "awaiting-validation", "validated")
    assert "deadEnd" not in _status(sup)


def test_pause_parks_validation_exhausted_before_the_next_task(tmp_path):
    sup = _supervisor(tmp_path, _exhausting_plan(), vigilant=True,
                      dead_end="pause")
    runner = attach_runner(sup, ScriptedRunner({
        "verify": [_rejecting_verify],
        "worker": [_completing_worker_vigilant, _completing_worker_vigilant,
                   _no_task_worker]}))
    snapshot = _park_recorder(sup)

    with pytest.raises(_Parked):
        asyncio.run(sup._step_worker())

    # only the retry that exhausted 001 ran; 002 was never picked
    assert runner.phases_seen == ["worker", "verify"], runner.phases_seen
    assert snapshot["state"] == "awaiting_input"
    assert snapshot["pauseReason"] == "operator_input_needed"
    question = snapshot["inputQuestion"]
    assert question["kind"] == "dead_end"
    assert question["deadEndKind"] == "validation_exhausted"
    assert question["tasks"] == ["001"]
    assert "validation_exhausted" in question["text"] and "001" in question["text"]
    assert snapshot["deadEnd"] == {"kind": "validation_exhausted",
                                   "tasks": ["001"], "approach": 1,
                                   "state": "escalated"}


def test_a_validation_exhausted_task_is_detected_once_per_approach(tmp_path):
    """After the operator answers, the same failed task does not park again."""
    sup = _supervisor(tmp_path, [_task("001", "failed",
                                       failureKind="validation-exhausted",
                                       validationAttempts=3),
                                 _task("002", "pending")], dead_end="pause")
    attach_runner(sup, ScriptedRunner({"worker": [_completing_worker]}))
    parks = []

    async def parked():
        parks.append(1)
        sup._answer_dead_end(sup.run.read_status()["inputQuestion"], False)
        return 0.0

    sup._park_until_resumed = parked
    asyncio.run(sup._step_worker())

    assert len(parks) == 1
    assert len(_detected(sup)) == 1


def _sweep_behind_a_last_attempt() -> list[dict]:
    return [_task("001", "validation-failed", validationAttempts=2),
            _task("002", "pending", title="sweep", dependsOn=["001"])]


def test_validation_exhausted_on_the_last_iteration_is_detected_at_once(
        tmp_path):
    """The verify that used up the last attempt ran on the budget's last
    iteration: the dead end is detected at that moment, not at a next pass
    that never comes."""
    sup = _supervisor(tmp_path, _sweep_behind_a_last_attempt(),
                      vigilant=True, iterations=2)
    runner = attach_runner(sup, ScriptedRunner({
        "verify": [_rejecting_verify],
        "worker": [_completing_worker_vigilant]}))
    resolving = _resolver_spy(sup)

    outcome = asyncio.run(sup._step_worker())

    assert outcome == ("tail",)
    assert runner.phases_seen == ["worker", "verify"], runner.phases_seen
    [ev] = _detected(sup)
    assert ev["kind"] == "validation_exhausted"
    assert ev["taskIds"] == ["001"]
    assert ev["approach"] == 1
    assert [(r["kind"], r["tasks"], r["state"]) for r in resolving] == [
        ("validation_exhausted", ["001"], "resolving")]


def test_pause_parks_validation_exhausted_on_the_last_iteration(tmp_path):
    sup = _supervisor(tmp_path, _sweep_behind_a_last_attempt(),
                      vigilant=True, iterations=2, dead_end="pause")
    runner = attach_runner(sup, ScriptedRunner({
        "verify": [_rejecting_verify],
        "worker": [_completing_worker_vigilant]}))
    snapshot = _park_recorder(sup)

    with pytest.raises(_Parked):
        asyncio.run(sup._step_worker())

    assert runner.phases_seen == ["worker", "verify"], runner.phases_seen
    assert snapshot["state"] == "awaiting_input"
    assert snapshot["pauseReason"] == "operator_input_needed"
    assert snapshot["inputQuestion"]["deadEndKind"] == "validation_exhausted"
    assert snapshot["inputQuestion"]["tasks"] == ["001"]
    assert snapshot["deadEnd"] == {"kind": "validation_exhausted",
                                   "tasks": ["001"], "approach": 1,
                                   "state": "escalated"}


@pytest.mark.parametrize("setting", ["resolve", "pause"])
def test_a_blocked_task_waiting_on_its_verifier_is_unreachable_not_reviewed(
        tmp_path, setting):
    """A failed prerequisite whose dependent waits on its verifier: the
    dependent is blocked (non-terminal, a dead task in its `dependsOn`), so
    the plan is unreachable and never reviewed, under either setting."""
    plan = [_task("001", "failed"),
            _task("002", "awaiting-validation", dependsOn=["001"])]
    for vigilant in (True, False):
        root = tmp_path / f"v{int(vigilant)}"
        sup = _supervisor(root, [dict(t) for t in plan], vigilant=vigilant,
                          dead_end=setting)
        runner = attach_runner(sup, ScriptedRunner({
            "verify": [lambda s, p: _ok({"task_id": "002",
                                         "verdict": "verified"})],
            "worker": [_no_task_worker],
            "review": [lambda s, p: _ok({"verdict": "verified"})]}))
        resolving = _resolver_spy(sup)
        snapshot = _park_recorder(sup)

        with pytest.raises(_Parked):
            asyncio.run(sup._step_worker())

        assert "review" not in runner.phases_seen, runner.phases_seen
        assert sup._cure_passes_for_approach(1) == 0
        unreachable = [e for e in _detected(sup)
                       if e["kind"] == "unreachable"]
        assert [e["taskIds"] for e in unreachable] == [["001", "002"]]
        assert unreachable[0]["blockedTaskIds"] == ["002"]
        assert snapshot["state"] == "awaiting_input"
        assert snapshot["inputQuestion"]["deadEndKind"] == "unreachable"
        assert snapshot["deadEnd"]["kind"] == "unreachable"
        assert snapshot["deadEnd"]["tasks"] == ["001", "002"]
        assert len(resolving) == (1 if setting == "resolve" else 0)


def test_a_cycle_beside_a_blocked_task_is_unreachable_not_no_selectable(
        tmp_path):
    """`no_selectable` requires that nothing is blocked; a graph holding a
    cycle AND a task behind a failed one is unreachable."""
    plan = [_task("001", "failed"),
            _task("002", dependsOn=["001"]),
            _task("003", dependsOn=["004"]),
            _task("004", dependsOn=["003"])]
    sup = _supervisor(tmp_path, plan, dead_end="pause")
    runner = attach_runner(sup, ScriptedRunner({
        "worker": [_no_task_worker],
        "review": [lambda s, p: _ok({"verdict": "verified"})]}))
    snapshot = _park_recorder(sup)

    with pytest.raises(_Parked):
        asyncio.run(sup._step_worker())

    assert [e["kind"] for e in _detected(sup)] == ["unreachable"]
    [ev] = _detected(sup)
    assert ev["taskIds"] == ["001", "002"]
    assert ev["blockedTaskIds"] == ["002"]
    assert runner.phases_seen == []
    assert snapshot["deadEnd"]["kind"] == "unreachable"
    assert snapshot["deadEnd"]["tasks"] == ["001", "002"]


# -- no dead end ------------------------------------------------------------

def test_a_run_with_no_dead_end_emits_no_dead_end_event_and_no_status_key(
        tmp_path):
    sup = _supervisor(tmp_path, [_task("001"), _task("002", dependsOn=["001"])])
    attach_runner(sup, ScriptedRunner({"worker": [_completing_worker]}))

    asyncio.run(sup._step_worker())

    assert not [e for e in _events(sup) if e["type"].startswith("dead_end.")]
    assert "deadEnd" not in _status(sup)


def test_unpause_of_a_dead_end_park_points_at_the_plan_repair_and_answer(tmp_path):
    from ralphd.engine import state

    sup = _supervisor(tmp_path, _unreachable_plan(), dead_end="pause")
    attach_runner(sup, ScriptedRunner({"worker": [_no_task_worker]}))
    snapshot = _park_recorder(sup)
    with pytest.raises(_Parked):
        asyncio.run(sup._step_worker())

    text = state.unpause_refusal("run-1", snapshot)
    assert "dead end (unreachable)" in text
    assert "ralphctl answer run-1" in text


def test_a_restarted_engine_over_a_dead_end_park_resumes_at_the_worker(tmp_path):
    """A fresh process finds the park on disk (`_step_paused`): once released
    it re-reads the plan at the worker, never at review."""
    from ralphd.engine import transitions

    sup = _supervisor(tmp_path, _unreachable_plan(), dead_end="pause")
    attach_runner(sup, ScriptedRunner({"worker": [_no_task_worker]}))
    _park_recorder(sup)
    with pytest.raises(_Parked):
        asyncio.run(sup._step_worker())

    restarted = _supervisor(tmp_path, _unreachable_plan(), dead_end="pause",
                            status=sup.run.read_status())

    async def released():
        return False                      # the park never expires

    restarted._wait_for_answer_or_expiry = released
    restarted._pause.set()                # the answer released the gate
    outcome = asyncio.run(restarted._step_paused())

    assert outcome == ("advance", "worker", "paused_resumed_dead_end")
    assert "paused_resumed_dead_end" in transitions.guard_names(
        "paused", vigilant=False)


# -- v0.42 B.3: `amend --reopen` ----------------------------------------------

REOPEN_CRITERIA = "001 works, and the failing case is rejected"


def _exhausted_plan() -> list[dict]:
    return [_task("001", "failed", failureKind="validation-exhausted",
                  validationAttempts=3, tierLadderExhausted=True),
            _task("002", "pending")]


def _record_reopen(task_id: str = "001", text: str = REOPEN_CRITERIA,
                   approach: int | None = 1) -> str:
    from ralphd.engine import loop as loop_mod
    from ralphd.engine import state
    return state.write_amendment(loop_mod.CONFIG_DIR, task_id, text,
                                 reopen=True, approach=approach)


def _task_row(sup, tid: str) -> dict:
    return next(t for t in sup.run.read_tasks()["tasks"] if t["id"] == tid)


def test_a_reopened_failed_task_is_pending_and_the_dead_end_park_is_released(
        tmp_path):
    import hashlib

    sup = _supervisor(tmp_path, _exhausted_plan(), dead_end="pause")
    attach_runner(sup, ScriptedRunner({"worker": [_completing_worker]}))
    parks = []

    async def parked():
        parks.append(sup.run.read_status())
        fname = _record_reopen()
        decided = sup.apply_operator_reopen_rulings()   # what POST /reopen runs
        assert [(d["file"], d["applied"]) for d in decided] == [(fname, True)]
        # no bare `answer`: the park is already gone
        assert sup.run.read_status()["state"] == "running"
        assert sup.run.read_status().get("inputQuestion") is None
        row = _task_row(sup, "001")
        assert row["status"] == "pending"
        assert row["validationAttempts"] == 0
        assert row["priorValidationAttempts"] == 3
        assert "failureKind" not in row and "tierLadderExhausted" not in row
        assert row["successCriteria"] == REOPEN_CRITERIA
        assert row["criteriaOfRecord"] == REOPEN_CRITERIA
        assert row["criteriaFingerprint"] == hashlib.sha256(
            REOPEN_CRITERIA.encode()).hexdigest()
        return 0.0

    sup._park_until_resumed = parked
    asyncio.run(sup._step_worker())

    assert len(parks) == 1
    assert parks[0]["inputQuestion"]["kind"] == "dead_end"
    # the worker then took the reopened task (the first pending one)
    assert _task_row(sup, "001")["status"] == "completed"
    [ev] = _events(sup, "task.reopened")
    assert (ev["taskId"], ev["previous"], ev["source"]) == (
        "001", "failed", "operator")
    assert [e["outcome"] for e in _events(sup, "input.answered")] == [
        "dead_end_released"]


def test_a_reopen_is_refused_on_a_validated_task_and_names_the_status(tmp_path):
    sup = _supervisor(tmp_path, [_task("001", "validated"),
                                 _task("002", "pending")])
    fname = _record_reopen()

    [decided] = sup.apply_operator_reopen_rulings()

    assert decided["applied"] is False
    assert "'validated'" in decided["reason"]
    assert _task_row(sup, "001")["status"] == "validated"
    assert _task_row(sup, "001")["successCriteria"] == "task 001 works"
    [refused] = _events(sup, "amendment.refused")
    assert (refused["file"], refused["mode"]) == (fname, "reopen")
    assert "'validated'" in refused["reason"]
    assert _events(sup, "task.reopened") == []
    # a refusal is decided once: it is not retried at every boundary
    assert sup.apply_operator_reopen_rulings() == []
    assert len(_events(sup, "amendment.refused")) == 1


def test_a_reopen_for_another_approach_is_not_applied(tmp_path):
    sup = _supervisor(tmp_path, _exhausted_plan())
    _record_reopen(approach=2)           # the run is on approach 1

    assert sup.apply_operator_reopen_rulings() == []
    assert _task_row(sup, "001")["status"] == "failed"


def test_a_reopen_is_idempotent_across_an_engine_restart(tmp_path):
    sup = _supervisor(tmp_path, _exhausted_plan())
    _record_reopen()
    assert [d["applied"] for d in sup.apply_operator_reopen_rulings()] == [True]
    # the task fails again after the reopen, then the engine restarts: the
    # process caches are gone, the event log is what a new process reads
    doc = sup.run.read_tasks()
    doc["tasks"][0].update(status="failed", failureKind="validation-exhausted",
                           validationAttempts=3)
    sup.run.write_tasks(doc)
    del sup._reopen_handled
    del sup._validation_exhausted_seen

    assert sup.apply_operator_reopen_rulings() == []
    assert _task_row(sup, "001")["status"] == "failed"
    assert len(_events(sup, "task.reopened")) == 1


def test_a_second_exhaustion_after_the_reopen_is_detected_again(tmp_path):
    sup = _supervisor(tmp_path, _exhausted_plan(), dead_end="pause")
    attach_runner(sup, ScriptedRunner({"worker": [_completing_worker]}))
    seen_after: list = []

    async def parked():
        _record_reopen()
        sup.apply_operator_reopen_rulings()
        # the reopened task exhausts its attempts again
        doc = sup.run.read_tasks()
        doc["tasks"][0].update(status="failed", validationAttempts=3,
                               failureKind="validation-exhausted")
        sup.run.write_tasks(doc)
        seen_after.append(sup._new_validation_exhausted_ids(
            sup.run.read_tasks()))
        # and again for a restarted engine, which rebuilds its memory from
        # the event log: the first detection must not suppress the second
        sup._validation_exhausted_seen = None
        seen_after.append(sup._new_validation_exhausted_ids(
            sup.run.read_tasks()))
        return 0.0

    sup._park_until_resumed = parked
    asyncio.run(sup._step_worker())

    assert seen_after == [["001"], ["001"]]


def test_a_reopen_leaves_a_park_that_does_not_name_the_task_parked(tmp_path):
    sup = _supervisor(tmp_path, _unreachable_plan(), dead_end="pause")
    attach_runner(sup, ScriptedRunner({"worker": [_no_task_worker]}))
    _park_recorder(sup)
    with pytest.raises(_Parked):
        asyncio.run(sup._step_worker())
    doc = sup.run.read_tasks()
    doc["tasks"].append(_task("009", "failed"))
    sup.run.write_tasks(doc)
    _record_reopen("009")

    [decided] = sup.apply_operator_reopen_rulings()

    assert decided["applied"] is True
    assert _task_row(sup, "009")["status"] == "pending"
    assert sup.run.read_status()["state"] == "awaiting_input"
    assert sup.run.read_status()["inputQuestion"]["kind"] == "dead_end"


def test_post_reopen_applies_the_recorded_ruling_and_wakes_the_parked_run(
        tmp_path):
    """`ralphctl amend --reopen` records the ruling, then rings this route."""
    from fastapi.testclient import TestClient

    from ralphd.engine.api import create_app

    sup = _supervisor(tmp_path, _exhausted_plan(), dead_end="pause")
    attach_runner(sup, ScriptedRunner({"worker": [_no_task_worker]}))
    _park_recorder(sup)
    with pytest.raises(_Parked):
        asyncio.run(sup._step_worker())
    assert sup.run.read_status()["state"] == "awaiting_input"
    fname = _record_reopen()

    client = TestClient(create_app(sup.cfg, sup.run, sup))
    resp = client.post("/reopen")

    assert resp.status_code == 200, resp.text
    assert [(d["file"], d["applied"]) for d in resp.json()["decided"]] == [
        (fname, True)]
    assert sup.run.read_status()["state"] == "running"
    assert _task_row(sup, "001")["status"] == "pending"
    assert client.post("/reopen").json() == {"decided": []}


def _park_on(tmp_path, kind: str):
    """A run parked on `kind` (`dead_end` or `petition_hold`) that task 001
    caused, through the engine's own park writer."""
    if kind == "dead_end":
        sup = _supervisor(tmp_path, _exhausted_plan(), dead_end="pause")
        attach_runner(sup, ScriptedRunner({"worker": [_no_task_worker]}))
        _park_recorder(sup)
        with pytest.raises(_Parked):
            asyncio.run(sup._step_worker())
    else:
        sup = _supervisor(tmp_path, [
            _task("001", "petitioned", validationAttempts=2),
            _task("002", "pending", dependsOn=["001"])])
        sup._park_for_petition_hold(sup.run.read_tasks(), {"002": ["001"]},
                                    ["001"])
    parked = sup.run.read_status()
    assert parked["state"] == "awaiting_input"
    assert parked["inputQuestion"]["kind"] == kind
    return sup, parked


@pytest.mark.parametrize("kind", ["dead_end", "petition_hold"])
def test_a_fresh_engine_over_a_park_a_recorded_reopen_released_goes_to_the_worker(
        tmp_path, kind):
    """The reopen is applied at the new episode's opening, before
    `_resume_point`: the park it releases is gone, so the episode starts at
    the worker, which takes the reopened task -- never `paused`, whose
    opening read would find no question and take the default review edge."""
    sup, parked = _park_on(tmp_path, kind)
    _record_reopen()

    restarted = _supervisor(tmp_path, sup.run.read_tasks()["tasks"],
                            dead_end="pause", status=parked,
                            iterations_used=1)
    attach_runner(restarted, ScriptedRunner(
        {"worker": [_completing_worker, _completing_worker]}))
    real_step = restarted._run_step
    steps: list[str] = []

    async def step_spy(step, skip_planning):
        steps.append(step)
        if step == "worker":
            return await real_step(step, skip_planning)
        return ("done", "stopped")        # stop at the first non-worker step

    restarted._run_step = step_spy
    assert asyncio.run(asyncio.wait_for(restarted._run_job_core(),
                                        timeout=scaled(30.0))) == "stopped"

    assert steps == ["worker", "review"], steps
    row = _task_row(restarted, "001")
    assert row["status"] == "completed"
    assert row["successCriteria"] == REOPEN_CRITERIA
    assert row["validationAttempts"] == 0
    assert restarted.run.read_status().get("inputQuestion") is None
    [ev] = _events(restarted, "task.reopened")
    assert ev["previous"] == ("failed" if kind == "dead_end" else "petitioned")
    assert [e["outcome"] for e in _events(restarted, "input.answered")] == [
        f"{kind}_released"]


def test_a_refused_reopen_never_reaches_the_judges_as_a_criteria_ruling(
        tmp_path):
    """A reopen refused on a validated task changed no criteria, so review
    and the peer gate are not told its text REPLACES the criteria -- and it
    does not withdraw the operator's earlier ruling on that task either."""
    from ralphd.engine import loop as loop_mod
    from ralphd.engine import state

    sup = _supervisor(tmp_path, [_task("001", "validated"),
                                 _task("002", "pending")])
    earlier = "001 works on the restated input"
    state.write_amendment(loop_mod.CONFIG_DIR, "001", earlier, approach=1)
    _record_reopen()
    # not decided yet: it may still be refused, so it binds nobody
    for audience in ("review", "verdict_gate"):
        text = sup._operator_amendment_review_context(audience)
        assert REOPEN_CRITERIA not in text
        assert earlier in text and "NOT authoritative" not in text

    [decided] = sup.apply_operator_reopen_rulings()
    assert decided["applied"] is False

    for audience in ("review", "verdict_gate"):
        text = sup._operator_amendment_review_context(audience)
        assert REOPEN_CRITERIA not in text
        assert earlier in text and "NOT authoritative" not in text


def test_an_applied_reopen_reaches_the_judges_as_the_task_criteria(tmp_path):
    """The control: once applied, the reopen's text is the task's criteria
    of record, and the judges are handed it as the binding ruling."""
    sup = _supervisor(tmp_path, _exhausted_plan())
    _record_reopen()
    assert [d["applied"] for d in sup.apply_operator_reopen_rulings()] == [True]

    text = sup._operator_amendment_review_context()
    assert REOPEN_CRITERIA in text
    assert "REPLACE" in text


# -- v0.42 B.4: `abort` ends a parked or paused run ---------------------------
#
# Both nodes run the engine's own entry point, `ralphd.engine.main.amain()`
# (whose return value is the process exit code), in this event loop. The API
# is the real uvicorn server on an ephemeral loopback port, and the abort is
# a real `POST /abort` to it. That is the same request `ralphctl abort` and
# the hub's abort button send. Only the hats (scripted), the clock and the
# backoff are fakes. A node passes only when `amain()` itself returns: the
# API server shut down, its port closed, and the run dir's lock released.

_B4_JOB = {
    "run_id": "abort-run", "max_approaches": 2, "vigilant": False,
    "on_complete": "exit", "iterations": 30, "route_task_selection": False,
    "infra_retry_backoff_s": [0.0], "infra_retry_backoff_max_s": 0.0,
    "infra_outage_budget_s": 0.0, "dead_end": "pause"}


def _engine_entrypoint(tmp_path: Path, monkeypatch, tasks: list[dict],
                       script: dict, built: list, job: dict | None = None):
    """Wire `amain()` onto a run dir holding `tasks` and one spent iteration
    (so the run resumes straight into the worker loop). Each supervisor
    `amain()` builds gets the scripted `script` hats, the fake clock and a
    watch on its park, and is appended to `built`. Returns the `amain`
    coroutine function and the `signal(name)` lookup of the `parked` and
    `listening` events."""
    import uvicorn  # noqa: F401 - the real server amain() starts

    from ralphd.engine import config as config_mod
    from ralphd.engine import main as main_mod
    from ralphd.engine import skills as skills_mod
    from ralphd.engine.loop import LoopSupervisor
    from tests.conftest import _no_backoff

    job = dict(_B4_JOB if job is None else job)
    seed = _supervisor(tmp_path, tasks, **{
        k: v for k, v in job.items() if k != "run_id"})
    cfg_dir, ws = tmp_path / "cfg", tmp_path / "run"
    cfg_dir.mkdir(exist_ok=True)
    (cfg_dir / "prd.md").write_text("# PRD\n\nDo the thing.\n")
    (cfg_dir / "job.yaml").write_text(json.dumps(job))
    for mod in (config_mod, main_mod, skills_mod):
        monkeypatch.setattr(mod, "CONFIG_DIR", cfg_dir)
    monkeypatch.setenv("RALPHD_RUN_DIR", str(seed.run.root))
    monkeypatch.setenv("RALPHD_WORKSPACE_DIR", str(ws))
    monkeypatch.setenv("RALPHD_PORT", "0")
    monkeypatch.setenv("RALPHD_BIND", "127.0.0.1")
    for var in ("RALPHD_HOST_WORKSPACE", "RALPHD_HOST_WORKSPACES",
                "RALPHD_HOST_RUN_DIR"):
        monkeypatch.delenv(var, raising=False)

    signals: dict = {}

    def signal(name: str) -> asyncio.Event:
        # created lazily, inside the event loop amain() runs in
        return signals.setdefault(name, asyncio.Event())

    real_write_port = main_mod._write_api_port

    def write_port(run_root, port):
        real_write_port(run_root, port)
        signal("listening").set()     # the API is bound and listening

    monkeypatch.setattr(main_mod, "_write_api_port", write_port)

    class _Engine(LoopSupervisor):
        def __init__(self, cfg, run, workspace):
            super().__init__(cfg, run, workspace)
            self.scripted = attach_runner(self, ScriptedRunner(
                {phase: list(steps) for phase, steps in script.items()}))
            self._wait_out_backoff = _no_backoff  # type: ignore[method-assign]
            self._now_epoch = lambda: FAKE_NOW  # type: ignore[method-assign]
            self.iterations_used = max(self.iterations_used, 1)
            self._approach = 1
            real_park = self._park_until_resumed

            async def park():
                # the engine is actually waiting on a park (the real
                # `_park_until_resumed`, observed and then delegated to)
                signal("parked").set()
                return await real_park()

            self._park_until_resumed = park  # type: ignore[method-assign]
            built.append(self)

    monkeypatch.setattr(main_mod, "LoopSupervisor", _Engine)
    return main_mod.amain, signal


def _lock_is_held(run_root: Path) -> bool:
    """True while another open file description holds `.lock` (flock
    conflicts across descriptions even within one process)."""
    import fcntl

    with open(run_root / ".lock", "a+") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return False


def _port_is_open(port: int) -> bool:
    """Whether THIS process -- the one `amain()` ran in -- still holds a
    listening socket on `port`. A TCP connect is not that question: the
    engine's port is ephemeral, and once it is freed another test on a
    parallel worker can bind the same number, so a connect that succeeds
    proves nothing about the engine (seen red under the per-task check's
    eight-worker load). On Linux the answer is read exactly: the socket
    inodes among this process's own fds, matched against the LISTEN rows
    of the tcp tables for `port`. Elsewhere it falls back to a connect."""
    import os
    import socket

    fd_dir = "/proc/self/fd"
    if not os.path.isdir(fd_dir):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=5):
                return True
        except OSError:
            return False
    inodes = set()
    for fd in os.listdir(fd_dir):
        try:
            target = os.readlink(os.path.join(fd_dir, fd))
        except OSError:
            continue
        if target.startswith("socket:["):
            inodes.add(target[len("socket:["):-1])
    for table in ("/proc/self/net/tcp", "/proc/self/net/tcp6"):
        try:
            with open(table) as f:
                rows = f.read().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            cols = row.split()
            local, state, inode = cols[1], cols[3], cols[9]
            if (state == "0A" and inode in inodes
                    and int(local.rsplit(":", 1)[1], 16) == port):
                return True
    return False


async def _abort_a_parked_engine(entry, built: list):
    """Run `amain()` until its supervisor is parked and the API listening,
    send one `POST /abort` to the served API, and wait (bounded) for
    `amain()` to return. Returns what was seen at the abort and after the
    exit."""
    import httpx

    amain, signal = entry
    engine = asyncio.create_task(amain())
    ready = asyncio.ensure_future(asyncio.gather(
        signal("parked").wait(), signal("listening").wait()))
    done, _ = await asyncio.wait({engine, ready}, timeout=scaled(30),
                                 return_when=asyncio.FIRST_COMPLETED)
    assert ready in done, (
        f"engine ended before parking: {engine.result()!r}"
        if engine in done else "engine never parked with the API up")
    sup = built[0]
    root = sup.run.root
    seen = {
        "state": _status(sup)["state"],
        "inputQuestion": _status(sup).get("inputQuestion"),
        "worker_calls": sup.scripted.calls.get("worker", 0),
        "iteration_starts": len(_events(sup, "iteration.start")),
        "lock_held_while_parked": _lock_is_held(root),
        "port": int((root / "api.port").read_text()),
    }
    async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{seen['port']}", timeout=wait_bound()) as c:
        resp = await c.post("/abort", json={})
    seen["abort_status"] = resp.status_code
    # a normal engine exit: amain() itself returns, it does not hang in the
    # API shutdown or the shutdown funnel
    seen["exit_code"] = await asyncio.wait_for(engine, scaled(30))
    seen["port_open_after_exit"] = _port_is_open(seen["port"])
    seen["lock_held_after_exit"] = _lock_is_held(root)
    return sup, seen


def _assert_ended_aborted_and_resumable(sup, seen: dict) -> None:
    assert seen["abort_status"] == 200
    assert seen["lock_held_while_parked"] is True
    # the engine exited normally: exit code of a run that did not succeed,
    # API port closed, run dir lock released
    assert seen["exit_code"] == 1
    assert seen["port_open_after_exit"] is False
    assert seen["lock_held_after_exit"] is False
    status = _status(sup)
    assert status["state"] == "aborted"
    assert status["termination"]["class"] == "operator"
    assert status["termination"]["action"] == "abort"
    # nothing was dispatched once the abort landed: no further hat call and
    # no further `iteration.start` (the event the engine emits per iteration;
    # one per worker call before the abort, so the name is not vacuous)
    assert sup.scripted.calls.get("worker", 0) == seen["worker_calls"]
    assert seen["iteration_starts"] == seen["worker_calls"]
    assert len(_events(sup, "iteration.start")) == seen["iteration_starts"]
    # `resume` stays eligible: it refuses only an `exhausted` hold, and an
    # operator abort is a terminal `aborted`, never that hold
    from ralphd.cli.main import _exhausted_resume_refusal
    assert _exhausted_resume_refusal("abort-run", status, None) is None


def test_abort_of_a_dead_end_park_ends_the_run_aborted_with_one_request(
        tmp_path, monkeypatch):
    built: list = []
    entry = _engine_entrypoint(
        tmp_path, monkeypatch, _unreachable_plan(),
        {"worker": [_no_task_worker] * 4, "review": [], "planner": []}, built)

    sup, seen = asyncio.run(_abort_a_parked_engine(entry, built))

    assert seen["state"] == "awaiting_input"
    assert seen["inputQuestion"]["kind"] == "dead_end"
    _assert_ended_aborted_and_resumable(sup, seen)
    assert sup._abort_reason == "aborted by operator"
    assert len(built) == 1


def test_a_dead_end_park_on_the_budgets_last_iteration_holds_until_abort(
        tmp_path, monkeypatch):
    """SPEC's dead-end text: a `validation_exhausted` park reached on the
    budget's last iteration is taken and holds in `awaiting_input` (never the
    `exhausted` hold), and `POST /abort` ends it `aborted` with no answer."""
    built: list = []
    entry = _engine_entrypoint(
        tmp_path, monkeypatch, _sweep_behind_a_last_attempt(),
        {"worker": [_completing_worker_vigilant] * 2,
         "verify": [_rejecting_verify] * 2, "review": [], "planner": []},
        built, job={**_B4_JOB, "vigilant": True, "iterations": 3})

    sup, seen = asyncio.run(_abort_a_parked_engine(entry, built))

    assert seen["state"] == "awaiting_input"
    assert seen["inputQuestion"]["kind"] == "dead_end"
    assert seen["inputQuestion"]["deadEndKind"] == "validation_exhausted"
    assert seen["inputQuestion"]["tasks"] == ["001"]
    # the park was reached with the iteration budget spent
    assert sup.iterations_used == 3
    assert seen["lock_held_while_parked"] is True
    assert seen["abort_status"] == 200
    assert seen["exit_code"] == 1
    assert seen["port_open_after_exit"] is False
    assert seen["lock_held_after_exit"] is False
    status = _status(sup)
    assert status["state"] == "aborted"
    assert status["termination"]["class"] == "operator"
    assert status["termination"]["action"] == "abort"
    # no answer, and nothing dispatched once the abort landed (vigilant: the
    # worker and its verify each started an iteration before the park)
    assert _events(sup, "input.answered") == []
    assert seen["worker_calls"] == 1
    assert sup.scripted.calls.get("worker", 0) == 1
    assert sup.scripted.calls.get("verify", 0) == 1
    assert len(_events(sup, "iteration.start")) == seen["iteration_starts"] == 2
    assert len(built) == 1


def test_abort_of_an_operator_pause_ends_the_run_aborted_with_one_request(
        tmp_path, monkeypatch):
    def pausing_worker(sup_, prompt):
        # the operator's `ralphctl pause` lands while this iteration runs, so
        # the run holds `paused` at the next boundary
        sup_.pause("hold for the weekend")
        return _completing_worker(sup_, prompt)

    built: list = []
    entry = _engine_entrypoint(
        tmp_path, monkeypatch, [_task("001"), _task("002")],
        {"worker": [pausing_worker, _completing_worker, _completing_worker],
         "review": [], "planner": []}, built)

    sup, seen = asyncio.run(_abort_a_parked_engine(entry, built))

    assert seen["state"] == "paused"
    assert seen["worker_calls"] == 1
    _assert_ended_aborted_and_resumable(sup, seen)
    assert len(built) == 1
