"""v0.41 C: each dead-end trigger reaches the resolver before its 0.40 fallback.

`validation_exhausted` dispatches it before the scheduler picks another task;
`no_selectable` before the graph-fault replan; `stagnation` once per episode
before the archive-and-replan. A productive plan edit resumes the same
approach; any other outcome (a spent budget, an exhausted contract ladder, an
edit that leaves the graph stuck) takes the path the kind had on 0.40.

Every node drives the real `_step_worker` with fake hats (a per-phase script)
and a stubbed park wait: nothing sleeps and nothing touches a real harness.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from ralphd.engine import resolver as resolver_mod
from ralphd.engine.runner import IterationResult
from tests.conftest import ScriptedRunner, attach_runner, make_supervisor
from tests.covers import covers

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


def _insert(tid, supersedes=(), deps=()) -> dict:
    return {"op": "task-insert", "task": {
        "id": tid, "title": f"replacement {tid}",
        "successCriteria": f"task {tid} delivers what it replaces",
        "dependsOn": list(deps), "supersedes": list(supersedes)}}


def _repoint(tid, deps) -> dict:
    return {"op": "task-update", "taskId": tid,
            "changes": {"dependsOn": list(deps)}}


def _skip(tid) -> dict:
    return {"op": "skip", "taskId": tid,
            "justification": f"replaced by the task that supersedes {tid}"}


def _edit(*ops) -> dict:
    return {"plan_edit": {"operations": list(ops),
                          "reason": "gets the plan moving"}}


def _reply(payload):
    return lambda sup, prompt: _ok(payload)


def _garbage(sup, prompt=""):
    return _ok("this is not a resolver report")


def _escalate(sup, prompt=""):
    return _ok({"escalate": {"question": "which way should the plan go?"}})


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


def _verify_rejecting_001(sup, prompt=""):
    doc = sup.run.read_tasks()
    tid = next(t["id"] for t in doc["tasks"]
               if t.get("status") == "awaiting-validation")
    if tid != "001":
        return _ok({"task_id": tid, "verdict": "verified"})
    return _ok({"task_id": tid, "verdict": "rejected",
                "reason": "criterion 2 is not met"})


# -- C.1: validation_exhausted -----------------------------------------------

def _exhaustion_plan() -> list[dict]:
    """001 is on its last attempt, 002 (the sweep) waits on it, 003 is an
    independent task a worker could pick next."""
    return [_task("001", "validation-failed", validationAttempts=2),
            _task("002", "pending", title="sweep", dependsOn=["001"]),
            _task("003", "pending")]


def _supersede_001() -> dict:
    return _edit(_insert("004", supersedes=["001"]), _repoint("002", ["004"]),
                 _skip("001"))


def _exhaustion_flow(tmp_path, **cfg):
    sup = _supervisor(tmp_path, _exhaustion_plan(), vigilant=True, **cfg)
    runner = attach_runner(sup, ScriptedRunner({
        "worker": [_completing_worker], "verify": [_verify_rejecting_001],
        "resolver": [_reply(_supersede_001())],
        "review": [_reply({"verdict": "verified"})]}))
    return sup, runner


def test_the_iteration_after_the_third_rejection_is_the_resolver(tmp_path):
    sup, runner = _exhaustion_flow(tmp_path)

    outcome = asyncio.run(sup._step_worker())

    # 001's last attempt, its rejection, then the resolver -- before any
    # worker on 003 (the independent task the scheduler would pick next)
    assert runner.phases_seen[:3] == ["worker", "verify", "resolver"], \
        runner.phases_seen
    assert runner.phases_seen.count("resolver") == 1
    assert "review" not in runner.phases_seen
    [detected] = _events(sup, "dead_end.detected")
    assert (detected["kind"], detected["taskIds"]) == (
        "validation_exhausted", ["001"])
    [resolved] = _events(sup, "dead_end.resolved")
    assert resolved["kind"] == "validation_exhausted"
    assert resolved["action"] == "plan_edit"
    # the edit resumed the same approach and the plan ran to its end
    assert outcome[1] == "review"
    assert sup._approach == 1
    by_id = _tasks(sup)
    assert by_id["001"]["status"] == "skipped"
    assert by_id["004"]["origin"] == "resolver"
    assert by_id["002"]["dependsOn"] == ["004"]
    assert by_id["002"]["status"] == by_id["004"]["status"] == "validated"
    assert "deadEnd" not in _status(sup)


def test_an_exhausting_rejection_ends_the_verify_batch_for_the_resolver(
        tmp_path):
    """003 is already waiting on its verifier when 001's last attempt is
    rejected in the same verify batch: the iteration right after that
    rejection is the resolver, not the verify of 003."""
    plan = _exhaustion_plan()
    plan[2] = _task("003", "awaiting-validation")
    sup = _supervisor(tmp_path, plan, vigilant=True)
    runner = attach_runner(sup, ScriptedRunner({
        "worker": [_completing_worker], "verify": [_verify_rejecting_001],
        "resolver": [_reply(_supersede_001())],
        "review": [_reply({"verdict": "verified"})]}))

    outcome = asyncio.run(sup._step_worker())

    assert runner.phases_seen[:3] == ["worker", "verify", "resolver"], \
        runner.phases_seen
    rejections = [(e["taskId"], e["attempt"])
                  for e in _events(sup, "task.verify_rejected")]
    assert rejections == [("001", 3)]
    assert runner.phases_seen.count("resolver") == 1
    # the resolver ran before 003's verify, so 003 was still waiting on it
    first_verified = runner.phases_seen.index("verify", 2)
    assert runner.phases_seen.index("resolver") < first_verified
    # 003 kept its status through the resolver and was verified afterwards
    assert outcome[1] == "review"
    by_id = _tasks(sup)
    assert by_id["003"]["status"] == "validated"
    assert by_id["001"]["status"] == "skipped"
    assert by_id["002"]["dependsOn"] == ["004"]


# -- unreachable ---------------------------------------------------------------

def test_under_resolve_an_unreachable_plan_dispatches_the_resolver_not_review(
        tmp_path):
    plan = [_task("001", "failed", failureKind="requirement-unmet"),
            _task("002", "pending", title="sweep", dependsOn=["001"])]
    sup = _supervisor(tmp_path, plan, dead_end="resolve")
    runner = attach_runner(sup, ScriptedRunner({
        "resolver": [_escalate], "worker": [_no_verdict],
        "review": [_reply({"verdict": "verified"})]}))
    snapshot = _park_recorder(sup)

    with pytest.raises(_Parked):
        asyncio.run(sup._step_worker())

    assert runner.phases_seen == ["resolver"], runner.phases_seen
    assert snapshot["state"] == "awaiting_input"
    assert snapshot["inputQuestion"]["deadEndKind"] == "unreachable"
    assert not _events(sup, "operator_escalation")


# -- C.2: no_selectable --------------------------------------------------------

def _cycle_plan() -> list[dict]:
    return [_task("001", dependsOn=["002"]), _task("002", dependsOn=["001"])]


def _cycle_flow(tmp_path, resolver, **cfg):
    sup = _supervisor(tmp_path, _cycle_plan(), **cfg)
    runner = attach_runner(sup, ScriptedRunner({
        "resolver": [resolver], "worker": [_completing_worker]}))
    return sup, runner


def test_a_plan_edit_that_makes_a_task_selectable_resumes_the_same_approach(
        tmp_path):
    sup, runner = _cycle_flow(tmp_path, _reply(_edit(_repoint("002", []))))

    outcome = asyncio.run(sup._step_worker())

    assert runner.phases_seen[0] == "resolver"
    assert runner.phases_seen.count("resolver") == 1
    assert outcome[1] == "review", "the worker loop ran the repaired plan"
    assert sup._approach == 1
    assert not _events(sup, "graph_fault")
    assert "graphFaultApproaches" not in _status(sup)
    [detected] = _events(sup, "dead_end.detected")
    assert detected["kind"] == "no_selectable"
    assert [t["status"] for t in _tasks(sup).values()] == ["completed"] * 2


def test_a_plan_edit_that_leaves_the_graph_stuck_falls_through_to_the_replan(
        tmp_path):
    stuck = _edit(_insert("003", deps=["001"]))
    sup, runner = _cycle_flow(tmp_path, _reply(stuck))

    outcome = asyncio.run(sup._step_worker())

    assert outcome == ("advance", "replan", "unschedulable_task_graph")
    assert runner.phases_seen == ["resolver"]
    [fault] = _events(sup, "graph_fault")
    assert fault["kind"] == "cycle" and fault["repeated"] is False
    assert _status(sup)["graphFaultApproaches"] == [1]


def test_an_edit_that_removes_the_fault_but_selects_nothing_falls_through(
        tmp_path):
    """Pointing 002 at the already-failed 003 breaks the cycle yet leaves
    the scheduler nothing to pick: the edit is applied, and the graph-fault
    replan follows at once -- no second resolver for the plan it left
    unreachable."""
    plan = _cycle_plan() + [_task("003", "failed",
                                  failureKind="requirement-unmet")]
    sup = _supervisor(tmp_path, plan)
    runner = attach_runner(sup, ScriptedRunner({
        "resolver": [_reply(_edit(_repoint("002", ["003"])))],
        "worker": [_completing_worker]}))
    _park_recorder(sup)  # a park (a second dead end) fails fast, never waits

    outcome = asyncio.run(sup._step_worker())

    assert outcome == ("advance", "replan", "unschedulable_task_graph")
    assert runner.phases_seen == ["resolver"]
    assert _tasks(sup)["002"]["dependsOn"] == ["003"]
    [resolved] = _events(sup, "dead_end.resolved")
    assert resolved["kind"] == "no_selectable"
    assert [e["kind"] for e in _events(sup, "dead_end.detected")] == [
        "no_selectable"]
    [fault] = _events(sup, "graph_fault")
    assert fault["kind"] == "cycle" and fault["repeated"] is False
    assert _status(sup)["graphFaultApproaches"] == [1]


def test_a_spent_budget_falls_through_to_the_replan_without_a_dispatch(
        tmp_path):
    sup, runner = _cycle_flow(tmp_path, _reply(_edit(_repoint("002", []))),
                              dead_end_resolutions=0)

    outcome = asyncio.run(sup._step_worker())

    assert outcome == ("advance", "replan", "unschedulable_task_graph")
    assert runner.phases_seen == [], "a spent budget dispatches no hat"
    [escalated] = _events(sup, "dead_end.escalated")
    assert (escalated["kind"], escalated["reason"]) == ("no_selectable",
                                                        "budget")
    assert _status(sup)["graphFaultApproaches"] == [1]


def test_an_exhausted_contract_ladder_falls_through_to_the_replan(tmp_path):
    sup, runner = _cycle_flow(tmp_path, _garbage)

    outcome = asyncio.run(sup._step_worker())

    assert outcome == ("advance", "replan", "unschedulable_task_graph")
    assert set(runner.phases_seen) == {"resolver"}
    [escalated] = _events(sup, "dead_end.escalated")
    assert escalated["reason"] == "contract"


def test_pause_keeps_the_graph_fault_replan_with_no_resolver(tmp_path):
    sup, runner = _cycle_flow(tmp_path, _reply(_edit(_repoint("002", []))),
                              dead_end="pause")

    outcome = asyncio.run(sup._step_worker())

    assert outcome == ("advance", "replan", "unschedulable_task_graph")
    assert runner.phases_seen == []
    assert not _events(sup, "dead_end.escalated")


# -- C.3: stagnation -----------------------------------------------------------

def _stagnation_plan() -> list[dict]:
    return [_task("001"), _task("002", dependsOn=["001"])]


def _replace_001() -> dict:
    return _edit(_insert("003", supersedes=["001"]), _repoint("002", ["003"]),
                 _skip("001"))


def _worker_that_finishes_003(sup, prompt=""):
    """No progress on anything but the resolver's replacement task."""
    doc = sup.run.read_tasks()
    claimed = [t["id"] for t in doc["tasks"] if t.get("status") == "in-progress"]
    if claimed and claimed[0] in ("003", "002"):
        return _completing_worker(sup, prompt)
    return _ok({"verdict": "no_verdict"})


def _drive(sup) -> tuple:
    """`_step_worker` the way the dispatch loop runs it: a worker-to-worker
    advance (the approach resumed after a resolver edit) re-enters it."""
    while True:
        outcome = asyncio.run(sup._step_worker())
        if outcome[:2] != ("advance", "worker"):
            return outcome


def _stagnation_flow(tmp_path, resolver, worker=_no_verdict, **cfg):
    sup = _supervisor(tmp_path, _stagnation_plan(), **cfg)
    runner = attach_runner(sup, ScriptedRunner({
        "resolver": [resolver], "worker": [worker]}))
    return sup, runner


def test_a_plan_edit_resumes_the_same_approach_and_starts_a_new_episode(
        tmp_path):
    sup, runner = _stagnation_flow(tmp_path, _reply(_replace_001()),
                                   worker=_worker_that_finishes_003)

    outcome = _drive(sup)

    assert outcome[1] == "review", "the repaired plan ran to its end"
    assert runner.phases_seen.count("resolver") == 1
    assert sup._approach == 1
    assert not (sup.run.root / "approaches" / "01").exists(), "not archived"
    assert sup._stagnation_episode == 1, "a new episode began"
    [detected] = _events(sup, "dead_end.detected")
    assert detected["kind"] == "stagnation"
    [resolved] = _events(sup, "dead_end.resolved")
    assert (resolved["kind"], resolved["action"]) == ("stagnation",
                                                      "plan_edit")
    assert "deadEnd" not in _status(sup)


def test_the_resolver_is_dispatched_once_in_an_episode(tmp_path):
    """The guard firing again inside the episode that already had its
    resolver takes the 0.40 archive-and-replan: no second dispatch."""
    sup, runner = _stagnation_flow(tmp_path, _garbage)
    ids = ["001", "002"]

    first = asyncio.run(sup._handle_dead_end("stagnation", ids))
    dispatched = runner.calls["resolver"]
    used = _status(sup)["deadEndResolutions"]["run"]
    second = asyncio.run(sup._handle_dead_end("stagnation", ids))

    assert (first, second) == ("fallback", "fallback")
    assert used == 1 and dispatched >= 1
    assert runner.calls["resolver"] == dispatched, "no second dispatch"
    assert _status(sup)["deadEndResolutions"]["run"] == 1
    # the guard still detected it both times
    assert len(_events(sup, "dead_end.detected")) == 2


def test_a_stagnation_with_nothing_to_offer_replans_as_on_040(tmp_path):
    sup, runner = _stagnation_flow(tmp_path, _garbage)

    outcome = _drive(sup)

    assert outcome == ("advance", "replan", "stagnation_exhausted")
    assert set(runner.phases_seen) - {"worker"} == {"resolver"}
    assert runner.phases_seen.index("resolver") > 0
    assert (sup.run.root / "approaches" / "01").is_dir()
    assert _events(sup, "dead_end.escalated")[0]["reason"] == "contract"


def test_a_second_episode_with_the_budget_spent_replans_as_on_040(tmp_path):
    # the edit does not help (the worker never finishes anything), so the
    # guard fires again in the new episode with the run's one dispatch spent
    sup, runner = _stagnation_flow(tmp_path, _reply(_replace_001()),
                                   dead_end_resolutions=1)

    outcome = _drive(sup)

    assert outcome == ("advance", "replan", "stagnation_exhausted")
    assert runner.phases_seen.count("resolver") == 1
    assert [e["kind"] for e in _events(sup, "dead_end.detected")] == [
        "stagnation", "stagnation"]
    assert len(_events(sup, "dead_end.resolved")) == 1
    [escalated] = _events(sup, "dead_end.escalated")
    assert (escalated["kind"], escalated["reason"]) == ("stagnation",
                                                        "budget")
    assert (sup.run.root / "approaches" / "01").is_dir()
    assert sup._stagnation_episode == 1


def test_an_escalation_parks_the_run_before_any_archive(tmp_path):
    sup, runner = _stagnation_flow(tmp_path, _escalate)
    snapshot = _park_recorder(sup)

    with pytest.raises(_Parked):
        asyncio.run(sup._step_worker())

    assert snapshot["state"] == "awaiting_input"
    assert snapshot["inputQuestion"]["deadEndKind"] == "stagnation"
    assert not (sup.run.root / "approaches" / "01").exists()


def test_pause_never_dispatches_the_resolver_at_stagnation(tmp_path):
    sup, runner = _stagnation_flow(tmp_path, _reply(_replace_001()),
                                   dead_end="pause")

    outcome = asyncio.run(sup._step_worker())

    assert outcome == ("advance", "replan", "stagnation_exhausted")
    assert "resolver" not in runner.phases_seen


# -- the limits this wave leaves alone ----------------------------------------

def test_the_validation_attempt_limit_is_unchanged():
    from ralphd.engine.loop import VALIDATION_ATTEMPT_LIMIT

    assert VALIDATION_ATTEMPT_LIMIT == 3


def test_the_guard_fires_on_the_fourth_worker_call_as_on_040(tmp_path):
    sup, runner = _stagnation_flow(tmp_path, _garbage, dead_end="pause")

    asyncio.run(sup._step_worker())

    assert runner.calls["worker"] == 4


# -- Decision 13: no git dependency ---------------------------------------------

def _git_workspace(path: Path) -> Path:
    path.mkdir(parents=True)
    for args in (["init", "-q"], ["config", "user.email", "t@example.invalid"],
                 ["config", "user.name", "t"],
                 ["commit", "-q", "--allow-empty", "-m", "seed"]):
        subprocess.run(["git", *args], cwd=path, check=True,
                       capture_output=True)
    return path


def _bare_workspace(path: Path) -> Path:
    path.mkdir(parents=True)
    assert not (path / ".git").exists()
    return path


def _scrub(value, replacements: list[tuple[str, str]]):
    if isinstance(value, str):
        for old, new in replacements:
            value = value.replace(old, new)
        return value
    if isinstance(value, list):
        return [_scrub(v, replacements) for v in value]
    if isinstance(value, dict):
        return {k: _scrub(v, replacements) for k, v in value.items()}
    return value


def _normalised(sup, workspace: Path) -> tuple[list, list]:
    """Events (type and payload, minus time and per-run identifiers) and the
    task table of a finished flow."""
    drop = {"ts", "tsEpoch", "t", "time", "timestamp", "seq", "id", "runId", "iteration",
            "iterationId", "durationS", "duration_s", "usage", "path"}
    replace = [(str(workspace), "<workspace>"), (str(sup.run.root), "<run>")]
    events = [_scrub({k: v for k, v in e.items() if k not in drop}, replace)
              for e in _events(sup)]
    tasks = json.loads(json.dumps(sup.run.read_tasks()["tasks"]))
    for t in tasks:
        t.pop("updatedAt", None)
    return events, tasks


def _run_exhaustion_flow(tmp_path, repository: str):
    make = _git_workspace if repository == "git" else _bare_workspace
    workspace = make(tmp_path / repository / "ws")
    sup, runner = _exhaustion_flow(tmp_path / repository, workspace=workspace)

    outcome = asyncio.run(sup._step_worker())

    assert runner.phases_seen[:3] == ["worker", "verify", "resolver"]
    assert outcome[1] == "review"
    [resolved] = _events(sup, "dead_end.resolved")
    assert resolved["action"] == "plan_edit"
    assert _tasks(sup)["001"]["status"] == "skipped"
    assert "deadEnd" not in _status(sup)
    # the resolver is shown the plan and its history, nothing from git
    resolver_prompt = runner.prompts[runner.phases_seen.index("resolver")]
    assert "## Dead end" in resolver_prompt
    return sup, workspace


def test_the_exhaustion_flow_runs_the_same_with_and_without_a_repository(
        tmp_path):
    with_git = _normalised(*_run_exhaustion_flow(tmp_path, "git"))
    without = _normalised(*_run_exhaustion_flow(tmp_path, "none"))

    assert [e["type"] for e in without[0]] == [e["type"] for e in with_git[0]]
    assert without[0] == with_git[0], "the same events"
    assert without[1] == with_git[1], "the same tasks.json"


# ---------------------------------------------------------------------------
# v0.42 B.2: a petitioned remedy cure, refuted with another substance remedy,
# gets the next remedy cure -- the run does not park.
# ---------------------------------------------------------------------------

REMEDY_TITLE = "make the impossible thing work"
FIRST_OBLIGATION = f"Task 001: {REMEDY_TITLE}"
PETITION_CONTRACT = """# PRD v0-test

## Petition protocol

A task whose criteria cannot be satisfied as written files a petition per
`docs/petition-format.md`; an exhausted task routes to `petitioned`.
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


def test_a_refuted_remedy_cure_that_is_itself_petitioned_gets_the_next_remedy_cure(
        tmp_path):
    """Reproducer for the B.2 defect. The refuted petition's remedy cure fails
    verify three times and is petitioned in its turn; ONE prompt adjudication
    refutes that petition with another substance remedy. The engine inserts the
    next remedy cure through the one existing path and the run does not park.
    On d46003192 two paths parked it, stacked. First, the failed donor 001
    (`validation-exhausted`, covered by the live cure) parked the run as a
    `dead_end` before the cure was ever verified. With only that trigger
    suppressed, the run parked `petition_hold` after the cure's three verify
    rejections, because gate 6 of `refuted_remedy_cure_findings` read the
    first cure's `remedyFor` (the original obligation, a substring of the
    cure's own petition obligation) as the next cure already existing,
    declined it, and left the petitioned-then-failed cure with nothing to do
    but park."""
    sup = _remedy_chain_supervisor(tmp_path)
    first_cure_obligation = f"Task cure-01-01: {FIRST_OBLIGATION}"
    refute_first = _refute(
        FIRST_OBLIGATION, "Write the migration. Done when: the migration runs.")
    refute_cure = _refute(
        first_cure_obligation,
        "Run it against fixtures. Done when: the fixture run is green.")

    def judge(sup, prompt=""):
        # one prompt adjudication of the cure's own petition, once it is open
        return (refute_cure if first_cure_obligation in prompt
                else refute_first)(sup, prompt)

    runner = attach_runner(sup, ScriptedRunner({
        "review": [judge],
        "worker": [_completing_worker],
        "verify": [_verifier_rejecting("cure-01-01")],
        "resolver": [_escalate]}))
    snapshot = _park_recorder(sup)
    try:
        asyncio.run(asyncio.wait_for(sup._step_worker(), 30.0))
    except _Parked:
        pass

    tasks = _tasks(sup)
    cures = {tid: t for tid, t in tasks.items() if t.get("remedyFor")}
    assert sorted(cures) == ["cure-01-01", "cure-01-01-2"], (
        sorted(tasks), snapshot.get("inputQuestion"))
    assert cures["cure-01-01-2"]["remedyFor"] == first_cure_obligation
    assert cures["cure-01-01-2"]["successCriteria"] == (
        "the fixture run is green")
    assert len(_events(sup, "petition.remedy_task_inserted")) == 2
    assert not _events(sup, "input.parked"), snapshot.get("inputQuestion")


def _run_chain_to_the_end(sup, judge, verifier=None):
    runner = attach_runner(sup, ScriptedRunner({
        "review": [judge], "worker": [_completing_worker],
        "verify": [verifier or _verifier_rejecting("cure-01-01")],
        "resolver": [_escalate]}))
    snapshot = _park_recorder(sup)
    try:
        asyncio.run(asyncio.wait_for(sup._step_worker(), 30.0))
    except _Parked:
        pass
    return runner, snapshot


def test_a_failed_donor_covered_by_its_remedy_cure_does_not_park_the_run(
        tmp_path):
    """The REFUTED petition fails its task and inserts the one remedy cure;
    the failed donor is `validation-exhausted`, but a live cure covers it, so
    the resolver is not dispatched and nothing parks while the cure is worked."""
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
    assert "resolver" not in runner.phases_seen
    assert not _events(sup, "dead_end.detected")


@pytest.mark.parametrize("how, adjudication, parked_as", [
    ("unmatched", {"obligation": "Task 099: some other thing",
                   "remedy": "Do it. Done when: it is done."},
     "petition_hold"),
    ("form", {"obligation": FIRST_OBLIGATION, "remedy_type": "form",
              "remedy": "Say it in the commit message."}, "dead_end"),
    ("no-remedy", {"obligation": FIRST_OBLIGATION}, "dead_end"),
])
def test_unmatched_form_and_no_remedy_refutations_insert_no_cure(
        tmp_path, how, adjudication, parked_as):
    """B.2 keeps today's outcomes for the three shapes that earn no remedy
    cure: an obligation matching no filed petition leaves the hold unchanged
    (park `petition_hold`), and a form or absent remedy fails the task with no
    cure, so the uncovered donor is the dead end that parks the run. A form
    remedy also leaves its debt row on the donor. Today it fails the task
    rather than validating it: SPEC.md says a REFUTED petition never
    validates a task, whatever its `remedy_type` (v0.38 "no status lies"),
    and only an operator `--status` ruling moves a petitioned task to
    `validated`."""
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
    debt = [(e["taskId"], e["suggested"], e["status"])
            for e in read_debt_entries(sup.run.root)]
    assert debt == ([("001", "Say it in the commit message.", "open")]
                    if how == "form" else []), debt


# ---------------------------------------------------------------------------
# v0.42 B.1: the engine skips a petitioned task a validated task supersedes
# ---------------------------------------------------------------------------


def _petition_plan(successor_status: str | None = "validated") -> list[dict]:
    tasks = [
        _task("001", "petitioned"),
        _task("002", "pending", dependsOn=["001"]),
        _task("004", "pending", dependsOn=["001", "003"]),
    ]
    if successor_status is not None:
        tasks.append(_task("003", successor_status, supersedes=["001"]))
    return tasks


def test_the_engine_skips_a_petition_a_validated_task_supersedes(tmp_path):
    """`petitioned -> skipped` is taken by the engine itself when a
    `validated` task names the petitioned one in `supersedes`: the skip
    records that task, its dependents are re-pointed at it (no duplicate
    edge) and nothing is left blocked on the petition."""
    from ralphd.engine import state
    sup = _supervisor(tmp_path, _petition_plan("validated"))

    applied = sup._apply_petition_supersessions()

    assert [(r["taskId"], r["successor"], r["redirected"])
            for r in applied] == [("001", "003", ["002", "004"])]
    tasks = _tasks(sup)
    assert tasks["001"]["status"] == "skipped"
    assert tasks["001"]["supersededBy"] == "003"
    assert tasks["002"]["dependsOn"] == ["003"]
    assert tasks["004"]["dependsOn"] == ["003"]
    assert "supersededBy" not in tasks["003"]
    assert state.task_blocked_by(list(tasks.values())) == {}
    event, = _events(sup, "task.petition_superseded")
    assert (event["taskId"], event["successor"], event["redirected"]) == (
        "001", "003", ["002", "004"])
    # idempotent: a second boundary changes and emits nothing
    assert sup._apply_petition_supersessions() == []
    assert len(_events(sup, "task.petition_superseded")) == 1


def test_the_step_boundary_applies_the_petition_supersession(tmp_path,
                                                             monkeypatch):
    """The skip rides the boundary every operator ruling rides
    (`_apply_operator_status_rulings`), so a plan whose successor just
    validated is unblocked before the scheduler picks."""
    from ralphd.engine import loop as loop_mod
    monkeypatch.setattr(loop_mod, "CONFIG_DIR", tmp_path / "config")
    sup = _supervisor(tmp_path, _petition_plan("validated"))

    sup._apply_operator_status_rulings()

    assert _tasks(sup)["001"]["status"] == "skipped"
    assert _tasks(sup)["002"]["dependsOn"] == ["003"]


@pytest.mark.parametrize("successor", [None, "pending", "in-progress",
                                       "failed", "awaiting-validation"])
def test_the_engine_skip_is_refused_without_a_validated_successor(
        tmp_path, successor):
    """No `validated` task naming the petitioned one: the engine skip is
    refused with its reason, nothing is written and the dependents stay held
    by the petition -- only the operator exits apply."""
    from ralphd.engine import state
    sup = _supervisor(tmp_path, _petition_plan(successor))
    before = json.dumps(sup.run.read_tasks(), sort_keys=True)

    record = state.apply_petition_supersession(sup.run, "001", False)

    assert record["applied"] is False
    assert "operator exits" in record["reason"]
    assert sup._apply_petition_supersessions() == []
    assert json.dumps(sup.run.read_tasks(), sort_keys=True) == before
    assert _tasks(sup)["001"]["status"] == "petitioned"
    assert not _events(sup, "task.petition_superseded")


def test_only_a_petitioned_task_takes_the_engine_skip(tmp_path):
    """A validated task naming a task that is not `petitioned` in
    `supersedes` moves nothing (a `failed` donor is the resolver's business),
    and a hat's own report of `petitioned -> skipped` stays illegal."""
    from ralphd.engine import state, transitions
    tasks = _petition_plan("validated")
    tasks[0]["status"] = "failed"
    sup = _supervisor(tmp_path, tasks)

    record = state.apply_petition_supersession(sup.run, "001", False)

    assert record["applied"] is False and "'failed'" in record["reason"]
    assert sup._apply_petition_supersessions() == []
    assert _tasks(sup)["001"]["status"] == "failed"
    for vigilant in (False, True):
        assert not transitions.is_legal_task_status_transition(
            "petitioned", "skipped", vigilant)
        assert transitions.is_legal_task_status_transition(
            "petitioned", "skipped", vigilant, engine_supersession=True)
        assert not transitions.is_legal_task_status_transition(
            "petitioned", "validated", vigilant, engine_supersession=True)
        assert not transitions.is_legal_task_status_transition(
            "petitioned", "pending", vigilant, engine_supersession=True)
