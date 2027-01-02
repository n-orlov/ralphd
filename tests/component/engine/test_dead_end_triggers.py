"""The limits of the dead-end triggers, and what a petition's remedy cure does to
them (v0.42 B.2). The parks themselves are in `test_dead_end_parks.py` and
`test_stagnation_parks.py`.

Every node drives the real `_step_worker` with fake hats (a per-phase script)
and a stubbed park wait: nothing sleeps and nothing touches a real harness.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from ralphd.engine import petitions
from ralphd.engine.runner import IterationResult
from tests.conftest import ScriptedRunner, attach_runner, make_supervisor
from tests.covers import covers
from tests.event_wait import scaled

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
        run_id="dead-end-triggers", cfg_defaults=False, max_approaches=2,
        vigilant=False, on_complete="exit", iterations=40,
        route_task_selection=False, infra_retry_backoff_s=[0.0],
        infra_retry_backoff_max_s=0.0, infra_outage_budget_s=0.0,
        contract_retry_max=1, approach=1, tasks=tasks)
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


def _tasks(sup) -> dict[str, dict]:
    return {t["id"]: t for t in sup.run.read_tasks()["tasks"]}


def _park_recorder(sup) -> dict:
    snapshot: dict = {}

    async def parked():
        snapshot.update(sup.run.read_status())
        raise _Parked()

    sup._park_until_resumed = parked
    return snapshot


def _no_verdict(sup, prompt=""):
    return _ok({"verdict": "no_verdict"})


def _completing_worker(sup, prompt=""):
    """Completes the claimed task; a pass with nothing claimed does nothing."""
    doc = sup.run.read_tasks()
    claimed = [t["id"] for t in doc["tasks"] if t.get("status") == "in-progress"]
    if not claimed:
        return _ok({"verdict": "no_verdict"})
    for t in doc["tasks"]:
        if t["id"] in claimed:
            t["status"] = ("awaiting-validation" if sup.cfg.vigilant
                           else "completed")
    sup.run.write_tasks(doc)
    return _ok({"verdict": "complete", "task_id": claimed[0]})


# -- a graph fault -------------------------------------------------------------

def _cycle_plan() -> list[dict]:
    return [_task("001", dependsOn=["002"]), _task("002", dependsOn=["001"])]


def _cycle_flow(tmp_path, **cfg):
    sup = _supervisor(tmp_path, _cycle_plan(), **cfg)
    runner = attach_runner(sup, ScriptedRunner({
        "worker": [_completing_worker]}))
    return sup, runner


def test_pause_keeps_the_graph_fault_replan_with_no_resolver(tmp_path):
    sup, runner = _cycle_flow(tmp_path)

    outcome = asyncio.run(sup._step_worker())

    assert outcome == ("advance", "replan", "unschedulable_task_graph")
    assert runner.phases_seen == []
    assert not _events(sup, "dead_end.escalated")


# -- stagnation -----------------------------------------------------------

def _stagnation_plan() -> list[dict]:
    return [_task("001"), _task("002", dependsOn=["001"])]


def _stagnation_flow(tmp_path, **cfg):
    sup = _supervisor(tmp_path, _stagnation_plan(), **cfg)
    return sup, attach_runner(sup, ScriptedRunner({"worker": [_no_verdict]}))


# -- the limits this wave leaves alone ----------------------------------------

def test_the_validation_attempt_limit_is_unchanged():
    from ralphd.engine.loop import VALIDATION_ATTEMPT_LIMIT

    assert VALIDATION_ATTEMPT_LIMIT == 3


def test_the_guard_fires_on_the_fourth_worker_call_as_on_040(tmp_path):
    sup, runner = _stagnation_flow(tmp_path)
    snapshot = _park_recorder(sup)

    with pytest.raises(_Parked):
        asyncio.run(sup._step_worker())

    assert runner.calls["worker"] == 4
    assert snapshot["inputQuestion"]["deadEndKind"] == "stagnation"


# ---------------------------------------------------------------------------
# v0.42 B.2: a refuted petition's failed task does not park the run while its
# remedy cure is worked, and a remedy cure that is itself petitioned, refuted
# with another substance remedy, gets the next remedy cure.
# ---------------------------------------------------------------------------

REMEDY_TITLE = "make the impossible thing work"
FIRST_OBLIGATION = f"Task 001: {REMEDY_TITLE}"
PETITION_CONTRACT = """# PRD v0-test

## Petition protocol

A task whose criteria cannot be satisfied as written files a petition per
`docs/petition-format.md`.
"""


def _seed_petition_run(sup) -> None:
    (sup.run.root / "prd.md").write_text(PETITION_CONTRACT)
    reports = sup.workspace / "artifacts" / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "test-petitions.md").write_text(
        "# Test wave petitions\n\n"
        f"## Petition: {FIRST_OBLIGATION}\n\n"
        f"**Obligation**: {FIRST_OBLIGATION}\n"
        "**Type**: self-referential\n"
        "**Evidence**: criterion 2 names its own not-yet-existing sha\n")


def _refute(obligation: str, remedy: str, **extra):
    def step(sup, prompt=""):
        return _ok("adjudicating\n" + json.dumps({
            "verdict": "adjudicated",
            "petition_adjudications": [{
                "obligation": obligation, "adjudication": "REFUTED",
                "remedy": remedy, **extra}]}))
    return step


def _verifier_rejecting(*rejected_ids):
    """Rejects the named tasks every time and verifies any other."""
    def step(sup, prompt=""):
        claimed = [t["id"] for t in sup.run.read_tasks()["tasks"]
                   if t.get("status") == "awaiting-validation"]
        if claimed[0] in rejected_ids:
            return _ok({"task_id": claimed[0], "verdict": "rejected",
                        "reason": "criterion 2 still does not hold"})
        return _ok({"task_id": claimed[0], "verdict": "verified"})
    return step


def _remedy_chain_supervisor(tmp_path: Path):
    plan = [
        _task("001", "petitioned", title=REMEDY_TITLE,
              successCriteria="criterion 2 holds"),
        _task("002", dependsOn=["001"], title="build on it"),
        _task("003", dependsOn=["001"], title="also build on it"),
    ]
    sup = _supervisor(tmp_path, plan, vigilant=True, max_approaches=1)
    _seed_petition_run(sup)
    return sup


def _run_chain_to_the_end(sup, judge, verifier=None):
    runner = attach_runner(sup, ScriptedRunner({
        "review": [judge], "worker": [_completing_worker],
        "verify": [verifier or _verifier_rejecting("cure-01-01")]}))
    snapshot = _park_recorder(sup)
    asyncio.run(asyncio.wait_for(
        sup._maybe_run_midrun_adjudication_episode(), scaled(30.0)))
    try:
        asyncio.run(asyncio.wait_for(sup._step_worker(), scaled(30.0)))
    except _Parked:
        pass
    return runner, snapshot


def test_a_failed_donor_covered_by_its_remedy_cure_does_not_park_the_run(
        tmp_path):
    """The REFUTED petition fails its task and inserts the one remedy cure;
    the failed donor is `validation-exhausted`, but a live cure covers it, so
    nothing parks while the cure is worked."""
    sup = _remedy_chain_supervisor(tmp_path)
    runner, snapshot = _run_chain_to_the_end(
        sup, _refute(FIRST_OBLIGATION,
                     "Write the migration. Done when: the migration runs."),
        verifier=_verifier_rejecting())

    tasks = _tasks(sup)
    assert tasks["001"]["status"] == "failed"
    assert tasks["001"]["failureKind"] == "validation-exhausted"
    assert [t for t in tasks if tasks[t].get("remedyFor")] == ["cure-01-01"]
    assert tasks["002"]["dependsOn"] == ["cure-01-01"]
    assert len(_events(sup, "petition.remedy_task_inserted")) == 1
    assert not _events(sup, "input.parked"), snapshot.get("inputQuestion")
    assert not _events(sup, "dead_end.detected")


def test_a_refuted_remedy_cure_that_is_itself_petitioned_gets_the_next_remedy_cure(
        tmp_path):
    """Reproducer for the B.2 defect, from the record a run of an engine before
    0.46 resumes with: the first petition is refuted, and its remedy cure used
    up its attempts and was petitioned in its turn. ONE prompt adjudication
    refutes that petition with another substance remedy. The engine inserts the
    next remedy cure through the one existing path and the run does not park.
    The cure's own petition names the original obligation inside its text, so
    gate 6 of `refuted_remedy_cure_findings` must not read the first cure's
    `remedyFor` as the next cure already existing."""
    sup = _remedy_chain_supervisor(tmp_path)
    cure_obligation = f"Task cure-01-01: {FIRST_OBLIGATION}"
    attach_runner(sup, ScriptedRunner({"review": [_refute(
        FIRST_OBLIGATION,
        "Write the migration. Done when: the migration runs.")]}))
    asyncio.run(asyncio.wait_for(
        sup._maybe_run_midrun_adjudication_episode(), scaled(30.0)))
    doc = sup.run.read_tasks()
    [cure] = [t for t in doc["tasks"] if t.get("remedyFor")]
    assert petitions.task_petition_obligation(cure) == cure_obligation
    cure.update(status="petitioned", validationAttempts=3,
                validationNotes="criterion 2 still does not hold")
    sup.run.write_tasks(doc)
    sup.run.petitions_file.write_text(petitions.format_petition_section(
        cure_obligation, "self-referential",
        "criterion 2 still does not hold", task_id="cure-01-01"))

    runner, snapshot = _run_chain_to_the_end(sup, _refute(
        cure_obligation,
        "Run it against fixtures. Done when: the fixture run is green."))

    tasks = _tasks(sup)
    cures = {tid: t for tid, t in tasks.items() if t.get("remedyFor")}
    assert sorted(cures) == ["cure-01-01", "cure-01-01-2"], (
        sorted(tasks), snapshot.get("inputQuestion"))
    assert cures["cure-01-01-2"]["remedyFor"] == cure_obligation
    assert cures["cure-01-01-2"]["successCriteria"] == (
        "the fixture run is green")
    assert len(_events(sup, "petition.remedy_task_inserted")) == 2
    assert not _events(sup, "input.parked"), snapshot.get("inputQuestion")
    assert len([p for phase, p in zip(runner.phases_seen, runner.prompts)
                if phase == "review" and cure_obligation in p]) == 1


@pytest.mark.parametrize("how, adjudication, parked_as", [
    ("unmatched", {"obligation": "Task 099: some other thing",
                   "remedy": "Do it. Done when: it is done."},
     "petition_hold"),
    ("no-remedy", {"obligation": FIRST_OBLIGATION}, "dead_end"),
])
def test_unmatched_and_no_remedy_refutations_insert_no_cure(
        tmp_path, how, adjudication, parked_as):
    """B.2 keeps today's outcomes for the two shapes that earn no remedy
    cure: an obligation matching no filed petition leaves the hold unchanged
    (park `petition_hold`), and an absent remedy fails the task with no
    cure, so the uncovered donor is the dead end that parks the run. (PRD
    v0.43 A.7 replaces this test's third shape, a `form` remedy that failed
    the task and left a debt row: a `form` remedy is now re-verified, see
    tests/component/engine/test_form_reverify.py.)"""
    sup = _remedy_chain_supervisor(tmp_path)

    def judge(sup, prompt=""):
        return _ok("adjudicating\n" + json.dumps({
            "verdict": "adjudicated", "petition_adjudications": [
                {"adjudication": "REFUTED", **adjudication}]}))

    _, snapshot = _run_chain_to_the_end(sup, judge)

    tasks = _tasks(sup)
    assert not [t for t in tasks.values() if t.get("remedyFor")], how
    assert snapshot["inputQuestion"]["kind"] == parked_as, snapshot
    assert tasks["001"]["status"] == (
        "petitioned" if how == "unmatched" else "failed")
    assert not _events(sup, "petition.remedy_task_inserted")
    from ralphd.engine.state import read_debt_entries
    assert read_debt_entries(sup.run.root) == []
