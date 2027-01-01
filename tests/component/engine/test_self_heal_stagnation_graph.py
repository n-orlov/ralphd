"""v0.36 requirement F.1 / F.2, as v0.46 leaves them: what a stalled approach
records, and dependency-graph faults.

F.1  A stalled approach parks (`test_stagnation_parks.py`), whether or not it
     progressed before; the stagnation event says which.

F.2  A `dependsOn` cycle or an edge to an id that is not in the plan
     replans the SAME approach, uncharged (as `empty_plan` does), with the
     offending edges named in the planning prompt. A second graph fault on
     the same approach parks the run (the `no_selectable` dead end, v0.46).
     0.35 parked both as `paused` /
     `unschedulable_dependency_cycle` / `unresolvable_dependency_edge`.

Every node drives the real engine with fake hats (a per-phase script) and
reads the outcome off status.json / events.jsonl; none sleeps.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from ralphd.engine import transitions
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import atomic_write_json
from tests.conftest import make_supervisor, scripted_supervisor
from tests.event_wait import scaled

STAGNATION_LOG = "3 iterations with no task progress"
PARKED_STATES = {"paused", "awaiting_input"}
RETIRED_REASONS = ("stagnation", "unschedulable_dependency_cycle",
                   "unresolvable_dependency_edge")


# -- scaffolding ------------------------------------------------------------

def _ok(text: str) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = text
    r.duration_s = 5.0
    r.usage = {"input": 10, "output": 5, "totalTokens": 15}
    return r


def _events(root: Path) -> list[dict]:
    p = root / "events.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()]


def _states_seen(root: Path) -> list[str]:
    return [ev.get("state") for ev in _events(root) if ev.get("type") == "state"]


def _assert_never_parked(root: Path) -> None:
    states = set(_states_seen(root))
    assert not states & PARKED_STATES, states
    status = json.loads((root / "status.json").read_text())
    assert status.get("pauseReason") is None, status
    reasons = [ev.get("reason") for ev in _events(root)
               if ev.get("type") == "operator_escalation"]
    assert not [r for r in reasons if r in RETIRED_REASONS], reasons


def _task(tid: str = "001", **over) -> dict:
    task = {"id": tid, "title": f"task {tid}", "status": "pending",
            "successCriteria": f"task {tid} works"}
    task.update(over)
    return task


def _propose(sup, tasks: list[dict]) -> IterationResult:
    keep = ("id", "title", "successCriteria", "dependsOn")
    atomic_write_json(sup.run.root / "plan-proposal.json", {
        "version": 1,
        "tasks": [{k: v for k, v in t.items() if k in keep} for t in tasks]})
    return _ok("planned\n" + json.dumps(
        {"proposal_path": "plan-proposal.json", "summary": "planned"}))


_supervisor = scripted_supervisor(
    run_id="v036-self-heal", iterations=40, vigilant=False,
    on_complete="exit", infra_outage_budget_s=1000.0,
    dead_end="pause")


# ===========================================================================
# F.1  A stalled approach.
# ===========================================================================


def _init_git(workspace: Path) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    for args in (("init", "-q"), ("config", "user.email", "t@example.com"),
                 ("config", "user.name", "t")):
        subprocess.run(["git", *args], cwd=workspace, check=True,
                       capture_output=True)
    (workspace / "seed.txt").write_text("seed")
    subprocess.run(["git", "add", "-A"], cwd=workspace, check=True,
                   capture_output=True)
    subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=workspace,
                   check=True, capture_output=True)


def test_a_progressed_approach_that_stalls_parks_like_a_silent_one(tmp_path):
    """An approach that gained a workspace commit before it stalled: the
    stagnation event records that it progressed, and the commits stay."""
    workspace = tmp_path / "ws"
    _init_git(workspace)
    calls = {"n": 0}

    def worker(sup, prompt=""):
        calls["n"] += 1
        if calls["n"] == 1:
            (workspace / "work.txt").write_text("real work")
            subprocess.run(["git", "add", "-A"], cwd=workspace, check=True,
                           capture_output=True)
            subprocess.run(["git", "commit", "-q", "-m", "work"], cwd=workspace,
                           check=True, capture_output=True)
        return _ok(f"iteration {calls['n']}: nothing further to report")

    sup = make_supervisor(
        tmp_path / "run", run_id="v036-progressed", workspace=workspace,
        iterations=30, max_approaches=3, vigilant=False, on_complete="exit",
        tasks=[_task()], status={"state": "running"}, replan_at_parks=False,
        runner_factory=lambda s: None)
    sup.runner = type("R", (), {
        "interrupt": lambda self: False,
        "run": lambda self, prompt, transcript, **kw: _coro(worker(sup, prompt)),
    })()
    sup._approach = 1

    async def parked():
        raise _Parked

    sup._park_until_resumed = parked
    with pytest.raises(_Parked):
        asyncio.run(sup._step_worker())

    root = sup.run.root
    question = sup.run.read_status()["inputQuestion"]
    assert question["deadEndKind"] == "stagnation"
    assert not (root / "approaches" / "01").exists()
    stagnation = [ev for ev in _events(root) if ev.get("type") == "log"
                  and STAGNATION_LOG in (ev.get("message") or "")]
    assert [ev["approachProgressed"] for ev in stagnation] == [True]
    assert (workspace / "work.txt").read_text() == "real work"


async def _coro(value):
    return value


def test_the_stagnation_pause_edges_are_gone_from_the_transition_table():
    for vigilant in (True, False):
        by_guard = {e.guard: e.target for e in
                    transitions.successors("worker", vigilant)}
        assert by_guard["stagnation_exhausted"] == "replan"
        for retired in ("stagnation_last_approach",
                        "unschedulable_dependency_cycle",
                        "unresolvable_dependency_edge"):
            assert retired not in by_guard
        assert by_guard["unschedulable_task_graph"] in {"replan", "finishing"}


# ===========================================================================
# F.2  A graph fault replans the same approach, uncharged; a second one on
#      that approach parks the run.
# ===========================================================================

GRAPH_CASES = {
    # kind: (broken dependsOn on 001, expected edge text)
    "cycle": (["001"], "001 -> 001"),
    "edge": (["ghost"], "001 -> ghost"),
}


class _GraphScript:
    """Fake planning and worker hats for a graph-fault run. Planning always
    proposes a valid two-task plan (001, 002 depending on 001). The first
    worker iteration finishes 001 and then re-breaks the graph (a writer
    the planner's lint cannot see: a post-ingestion edit), so the same
    approach faults a SECOND time."""

    def __init__(self, broken: list[str], *, rebreak: bool) -> None:
        self.broken = broken
        self.rebreak = rebreak
        self.planning_prompts: list[str] = []

    def plan(self, sup, prompt=""):
        self.planning_prompts.append(prompt)
        return _propose(sup, [_task("001"), _task("002", dependsOn=["001"])])

    def work(self, sup, prompt=""):
        doc = sup.run.read_tasks()
        by_id = {t["id"]: t for t in doc["tasks"]}
        by_id["001"]["status"] = "completed"
        if self.rebreak:
            by_id["002"]["dependsOn"] = (
                ["002"] if self.broken == ["001"] else ["ghost"])
        sup.run.write_tasks(doc)
        return _ok("finished 001")


def _graph_run(tmp_path, kind: str, *, rebreak: bool):
    broken, _edge = GRAPH_CASES[kind]
    script = _GraphScript(broken, rebreak=rebreak)
    root = tmp_path / "run"
    sup = _supervisor(
        root, {"planning": [script.plan], "worker": [script.work]},
        max_approaches=3, tasks=[
            _task("001", dependsOn=broken),
            _task("002", dependsOn=["001"])],
        status={"state": "running"})
    sup.iterations_used = 1            # a resumed run: skip the first planning
    sup._approach = 1
    return sup, script, root


@pytest.mark.parametrize("kind", sorted(GRAPH_CASES))
def test_a_first_graph_fault_replans_the_same_approach_and_names_the_edges(
        tmp_path, kind):
    sup, script, root = _graph_run(tmp_path, kind, rebreak=False)
    edge_text = GRAPH_CASES[kind][1]

    outcome = asyncio.run(sup._step_worker())

    assert outcome == ("advance", "replan", "unschedulable_task_graph")
    assert sup._approach == 1
    assert sup._pause.is_set() is True
    status = sup.run.read_status()
    assert status.get("health") == "degraded"
    assert status.get("graphFaultApproaches") == [1]
    assert not (root / "approaches" / "01").exists()   # same approach: no archive
    assert "worker" not in (sup.runner.calls)       # nothing was dispatched
    _assert_never_parked(root)

    # replan keeps the approach number and goes back to planning
    assert sup._step_replan() == (
        "advance", "planning", "graph_fault_excluded_from_charge")
    assert sup._approach == 1
    # the planning prompt names the offending edge, once
    asyncio.run(sup._step_planning(skip_planning=False))
    assert len(script.planning_prompts) == 1
    prompt = script.planning_prompts[0]
    assert "cannot be scheduled" in prompt
    assert edge_text in prompt
    assert "002" in prompt                           # the blocked dependent
    assert sup._pending_graph_fault_note is None     # consumed
    # and the new plan is clean
    doc = sup.run.read_tasks()
    assert [t["id"] for t in doc["tasks"]] == ["001", "002"]
    assert all(t["status"] == "pending" for t in doc["tasks"])


class _Parked(BaseException):
    """No `Exception`: the engine would turn one into a failed run."""


def _run_to_the_park(sup) -> dict:
    """Run the job until it parks; the status at the park."""
    async def parked():
        raise _Parked

    sup._park_until_resumed = parked
    with pytest.raises(_Parked):
        asyncio.run(asyncio.wait_for(sup._run_job_core(), scaled(120)))
    return sup.run.read_status()


@pytest.mark.parametrize("kind", sorted(GRAPH_CASES))
def test_a_second_graph_fault_on_the_same_approach_parks(tmp_path, kind):
    sup, script, root = _graph_run(tmp_path, kind, rebreak=True)
    edge_text = GRAPH_CASES[kind][1]

    status = _run_to_the_park(sup)

    assert status["state"] == "awaiting_input"
    assert "ending" not in status
    assert status.get("verdict") is None
    assert status["approach"] == 1                   # never charged an approach
    assert status["graphFaultApproaches"] == [1]
    assert status["inputQuestion"]["deadEndKind"] == "no_selectable"
    assert sup.runner.calls["planning"] == 1         # exactly one replan
    assert len(script.planning_prompts) == 1
    assert edge_text in script.planning_prompts[0]
    assert not (root / "approaches" / "01").exists()
    faults = [ev for ev in _events(root) if ev.get("type") == "graph_fault"]
    assert [ev["repeated"] for ev in faults] == [False, True]
    assert all(ev["approach"] == 1 for ev in faults)


def test_a_graph_fault_message_never_points_at_the_retired_unpause_route(tmp_path):
    sup, script, root = _graph_run(tmp_path, "cycle", rebreak=False)
    asyncio.run(sup._step_worker())
    note = sup._pending_graph_fault_note
    assert note and "001 -> 001" in note
    assert "unpause" not in note and "ralphctl resume" not in note


def test_the_failed_graph_fault_run_resumes_at_the_worker_after_a_repair(tmp_path):
    """`failed` with `ending: unschedulable_task_graph`, as an engine before
    v0.46 left a second graph fault, is resumable through the existing resume
    point: a fresh engine over the run dir re-enters the approach (planning
    skipped) and the stale `ending` is cleared when the new episode starts."""
    sup, script, root = _graph_run(tmp_path, "cycle", rebreak=True)
    _run_to_the_park(sup)
    sup.run.update_status(state="failed", ending="unschedulable_task_graph",
                          verdict=None, inputQuestion=None, pauseReason=None,
                          deadEnd=None)

    # the operator repairs the graph, then resumes with a fresh process
    doc = sup.run.read_tasks()
    for t in doc["tasks"]:
        t["dependsOn"] = [] if t["id"] == "002" else t.get("dependsOn", [])
        t["status"] = "pending"
    sup.run.write_tasks(doc)
    fresh = _supervisor(
        root, {"planning": [script.plan], "worker": [script.work]},
        max_approaches=3, status=None)
    approach, skip_planning, step = fresh._resume_point()
    assert approach == 1
    assert skip_planning is True
    assert step == "planning"
