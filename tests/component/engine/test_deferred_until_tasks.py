"""#335 (PRD D): a worker's `verdict: "deferred"` may carry `untilTasks` --
the assigned task waits behind those tasks -- with or without `proposed_tasks`
in the same report.

* D.1: one `tasks.json` write applies the proposed tasks, adds the ids to the
  task's `dependsOn`, moves it to `pending` and records `deferredReason`.
* D.2: the deferral spends nothing -- progress budget, tier, verify count,
  strikes, stagnation count are the same before and after.
* D.3: the lint refuses an unknown id, a self-reference, a cycle, a dead task
  and an empty list, each through the existing contract ladder.
* D.4: `defer_behind_tasks_cap` (default 3) refuses a task's next deferral;
  the refusal is recorded, reaches the worker's next prompt, and the task is
  back on ordinary progress accounting.
* D.5: `task.deferred_until_tasks` (task, ids, round) and, on release,
  `task.deferral_released` with `releasedBy`; a vigilant stub run goes red,
  defers behind two fix tasks, they validate, the re-run completes.

Fake hats only: every worker reply is scripted, nothing sleeps.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from ralphd.engine import contracts, plan_ingestion, transitions
from ralphd.engine.config import JobConfig
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import RunDir, atomic_write_json
from tests.conftest import make_supervisor, scripted_supervisor
from tests.event_wait import scaled

M = "001"
F1 = "002"
F2 = "003"
REASON = "the measurement is red; fixing it is its own work"


def _ok(text: str) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = text
    r.duration_s = 5.0
    r.usage = {"input": 10, "output": 5, "totalTokens": 15}
    return r


def _reply(payload: dict) -> IterationResult:
    return _ok("measured.\n" + json.dumps(payload))


def _defer(*ids, proposed=None, **extra) -> dict:
    payload = {"verdict": "deferred", "reason": REASON,
               "untilTasks": list(ids), **extra}
    if proposed is not None:
        payload["proposed_tasks"] = proposed
    return payload


def _task(tid=M, status="pending", **over) -> dict:
    task = {"id": tid, "title": f"task {tid}", "status": status,
            "successCriteria": f"{tid} works"}
    task.update(over)
    return task


def _fix(tid, **over) -> dict:
    return {"id": tid, "title": f"fix {tid}",
            "successCriteria": f"{tid} fixed", **over}


def _events(root: Path) -> list[dict]:
    p = root / "events.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()]


def _of(root: Path, type_: str) -> list[dict]:
    return [e for e in _events(root) if e.get("type") == type_]


def _by_id(sup) -> dict:
    return {t["id"]: t for t in sup.run.read_tasks()["tasks"]}


def _sup(tmp_path: Path, tasks: list[dict], **cfg) -> LoopSupervisor:
    kw = {"iterations": 1, "max_approaches": 1, "vigilant": False,
          "on_complete": "exit", "contract_retry_max": 2,
          "status": {"state": "running"}}
    kw.update(cfg)
    sup = make_supervisor(tmp_path / "run", run_id="until-tasks",
                          tasks=tasks, **kw)
    sup._approach = 1
    return sup


class _Writes:
    """Counts `RunDir.write_tasks` calls so a test can say 'one write'."""

    def __init__(self, sup):
        self.count = 0
        original = sup.run.write_tasks

        def counted(doc, *a, **k):
            self.count += 1
            return original(doc, *a, **k)

        sup.run.write_tasks = counted  # type: ignore[method-assign]


# -- the contract -------------------------------------------------------------


def test_the_worker_schema_accepts_untiltasks_and_needs_no_until():
    assert contracts.validate_payload("worker", _defer(F1)) == []
    assert transitions.worker_deferred_report_errors(_defer(F1)) == []
    # a bare time deferral is still refused without `until` (0.40 shape)
    assert transitions.worker_deferred_report_errors(
        {"verdict": "deferred", "reason": "x"})


def test_untiltasks_must_be_a_non_empty_list_of_ids():
    for bad in ([], "002", [""], [3], None):
        errors = transitions.worker_deferred_report_errors(
            {"verdict": "deferred", "reason": "x", "untilTasks": bad})
        assert errors and "untilTasks" in errors[0], bad


# -- D.1: one write -----------------------------------------------------------


def test_untiltasks_with_proposed_tasks_is_one_write_with_edges_and_rows(
        tmp_path):
    sup = _sup(tmp_path, [_task(status="in-progress")])
    writes = _Writes(sup)
    payload = _defer(F1, F2, proposed=[_fix(F1), _fix(F2)])

    assert sup._apply_worker_deferred_report(payload, M) == []

    assert writes.count == 1
    tasks = _by_id(sup)
    assert set(tasks) == {M, F1, F2}
    assert tasks[F1]["status"] == tasks[F2]["status"] == "pending"
    assert tasks[F1]["origin"] == "worker" and tasks[F1]["splitFrom"] == M
    m = tasks[M]
    assert m["status"] == "pending"
    assert m["dependsOn"] == [F1, F2]
    assert m["deferredReason"] == REASON
    assert m["deferredBehind"] == [F1, F2]
    assert sup.run.read_status()["workerSplitProposals"] == {"1": 2}


def test_untiltasks_without_proposed_tasks_names_existing_tasks_in_one_write(
        tmp_path):
    sup = _sup(tmp_path, [_task(status="in-progress", dependsOn=["000"]),
                          _task("000", "completed"), _task(F1)])
    writes = _Writes(sup)

    assert sup._apply_worker_deferred_report(_defer(F1), M) == []

    assert writes.count == 1
    m = _by_id(sup)[M]
    assert m["status"] == "pending"
    assert m["dependsOn"] == ["000", F1]          # the old edge is kept
    assert m["deferredReason"] == REASON


def test_the_deferral_and_release_events(tmp_path):
    sup = _sup(tmp_path, [_task(status="in-progress")])
    sup._apply_worker_deferred_report(
        _defer(F1, proposed=[_fix(F1)]), M)
    (ev,) = _of(sup.run.root, "task.deferred_until_tasks")
    assert ev["task"] == M and ev["ids"] == [F1] and ev["round"] == 1

    assert sup._apply_deferred_behind_releases() == []     # F1 still pending
    assert _of(sup.run.root, "task.deferral_released") == []

    doc = sup.run.read_tasks()
    next(t for t in doc["tasks"] if t["id"] == F1)["status"] = "completed"
    sup.run.write_tasks(doc)
    assert sup._apply_deferred_behind_releases() == [M]
    (rel,) = _of(sup.run.root, "task.deferral_released")
    assert rel["taskId"] == M and rel["releasedBy"] == "tasks"
    m = _by_id(sup)[M]
    assert "deferredBehind" not in m and "deferredReason" not in m
    assert m["deferralRounds"] == 1               # the cap counter survives
    assert m["dependsOn"] == [F1]
    # nothing left to release: no second event, no write
    writes = _Writes(sup)
    assert sup._apply_deferred_behind_releases() == []
    assert writes.count == 0


# -- D.3: the lint, one test per refusal, through the contract ladder ---------


def _refused_through_the_ladder(tmp_path, tasks, payload, needle):
    sup = _sup(tmp_path, tasks)
    sup.runner = type("R", (), {
        "calls": 0, "interrupt": lambda self: False,
        "run": None})()
    texts = []

    async def run(prompt, transcript, **kw):
        sup.runner.calls += 1
        texts.append(prompt)
        return _reply(payload)

    sup.runner.run = run
    before = json.dumps(sup.run.read_tasks(), sort_keys=True)

    asyncio.run(sup._step_worker())

    # the SAME worker was re-asked: first dispatch plus `contract_retry_max`
    assert sup.runner.calls == sup.cfg.contract_retry_max + 1
    violations = _of(sup.run.root, "contract.violation")
    assert violations and all(needle in json.dumps(v["errors"])
                              for v in violations)
    assert _of(sup.run.root, "task.deferred_until_tasks") == []
    tasks_now = _by_id(sup)
    # nothing deferred: no edge, no proposed row, no deferral record
    assert all("deferredBehind" not in t for t in tasks_now.values())
    assert set(tasks_now) == {t["id"] for t in tasks}
    after = json.loads(before)
    for t in after["tasks"]:
        if t["id"] == M:
            assert tasks_now[M].get("dependsOn") == t.get("dependsOn")
    return sup


def test_lint_refuses_an_unknown_id(tmp_path):
    _refused_through_the_ladder(
        tmp_path, [_task(status="in-progress")], _defer("nope"),
        "unknown task 'nope'")


def test_lint_refuses_a_self_reference(tmp_path):
    _refused_through_the_ladder(
        tmp_path, [_task(status="in-progress")], _defer(M),
        "cannot wait on itself")


def test_lint_refuses_a_cycle(tmp_path):
    # 002 already depends on 001: deferring 001 behind 002 closes a cycle
    _refused_through_the_ladder(
        tmp_path, [_task(status="in-progress"), _task(F1, dependsOn=[M])],
        _defer(F1), "cycle")


def test_lint_refuses_a_cycle_through_a_task_proposed_in_the_same_report(
        tmp_path):
    _refused_through_the_ladder(
        tmp_path, [_task(status="in-progress")],
        _defer(F1, proposed=[_fix(F1, dependsOn=[M])]), "cycle")


@pytest.mark.parametrize("dead", ["failed", "skipped"])
def test_lint_refuses_a_dead_task(tmp_path, dead):
    _refused_through_the_ladder(
        tmp_path, [_task(status="in-progress"), _task(F1, dead)],
        _defer(F1), "is dead")


def test_lint_refuses_a_task_blocked_behind_a_dead_one(tmp_path):
    _refused_through_the_ladder(
        tmp_path, [_task(status="in-progress"), _task("009", "failed"),
                   _task(F1, dependsOn=["009"])],
        _defer(F1), "is dead")


def test_lint_refuses_an_empty_list(tmp_path):
    _refused_through_the_ladder(
        tmp_path, [_task(status="in-progress")], _defer(), "untilTasks")


def test_lint_unit_accepts_ids_proposed_in_the_same_report():
    assert plan_ingestion.lint_until_tasks(
        [F1], assigned_task_id=M, tasks=[_task()],
        proposed_tasks=[_fix(F1)]) == []


# -- D.2: nothing is spent ----------------------------------------------------


_supervisor = scripted_supervisor(run_id="until-tasks-run", iterations=12,
                                  max_approaches=1, vigilant=False,
                                  on_complete="exit",
                                  infra_outage_budget_s=1000.0,
                                  # v0.41 C: `pause` keeps the 0.40
                                  # stagnation handling these pins describe
                                  # (covering node for `resolve`:
                                  # tests/component/engine/
                                  # test_dead_end_triggers.py)
                                  dead_end="pause")


def _bounded(coro, timeout: float = 30.0):
    async def run():
        return await asyncio.wait_for(coro, scaled(timeout))
    return asyncio.run(run())


def _run_resumed(root: Path, handlers: dict, tasks: list[dict],
                 status: dict | None = None, **cfg):
    RunDir(root=root).update_status(state="starting", **(status or {}))
    sup = _supervisor(root, handlers, **cfg)
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": tasks})
    sup.iterations_used = 1
    return sup, _bounded(sup._run_job_core())


def _assigned(sup) -> str:
    (t,) = [t for t in sup.run.read_tasks()["tasks"]
            if t["status"] == "in-progress"]
    return t["id"]


def _counters(sup, tid=M) -> dict:
    t = _by_id(sup)[tid]
    return {"progressBudget": sup.run.read_status().get("progressBudget"),
            "effectiveTier": t.get("effectiveTier"),
            "validationAttempts": t.get("validationAttempts", 0),
            "repollStrikes": sup._repoll_consecutive_count}


def test_deferring_behind_tasks_spends_no_budget_tier_verify_strike_or_stagnation(
        tmp_path):
    seeded = {"taskId": M, "used": 2, "budget": 3}
    snaps: dict = {}

    def measuring(sup, prompt):
        tid = _assigned(sup)
        if tid == M and "before" not in snaps:
            snaps["before"] = _counters(sup)
            return _reply(_defer(F1, F2, proposed=[_fix(F1), _fix(F2)]))
        if tid == M:
            snaps["rerun"] = _counters(sup)
        else:
            snaps.setdefault("after", _counters(sup))
        return _reply({"verdict": "complete", "task_id": tid})

    sup, state = _run_resumed(
        tmp_path / "run",
        {"worker": [measuring],
         "review": [lambda s, p: _ok(json.dumps({"verdict": "verified"}))]},
        [_task(status="in-progress", effectiveTier="normal",
               validationAttempts=1)],
        status={"progressBudget": seeded})

    assert snaps["after"] == snaps["before"], snaps
    assert snaps["rerun"] == snaps["before"], snaps
    assert snaps["before"]["progressBudget"] == seeded
    # nobody verified anything on the way, and the stagnation guard (three
    # iterations without progress) never fired and no approach was archived
    assert sup.runner.calls.get("verify", 0) == 0     # type: ignore[attr-defined]
    assert not (tmp_path / "run" / "approaches" / "01").exists()
    assert not _of(tmp_path / "run", "stagnation")
    assert state == "succeeded", sup.run.read_status()


def _silent(tid=None) -> IterationResult:
    """A no-progress iteration: no tool calls, no tree change, no claim."""
    return _reply({"verdict": "no_verdict"})


def test_a_deferral_leaves_the_stagnation_count_where_it_stood(tmp_path):
    """D.2, the stagnation count itself: two no-progress iterations raise it
    to 2; the deferral must neither reset it (the next silent iteration,
    on another task, is then the third and the guard fires) nor raise it
    (the guard would fire at the deferral and the fix would never run)."""
    root = tmp_path / "run"
    order: list[str] = []

    def worker(sup, prompt):
        tid = _assigned(sup)
        order.append(tid)
        if tid == M and order.count(M) == 3:
            return _reply(_defer(F1))
        return _silent()

    sup, _state = _run_resumed(
        root,
        {"worker": [worker],
         "review": [lambda s, p: _ok(json.dumps({"verdict": "verified"}))]},
        [_task(status="in-progress"), _task(F1)])

    assert order[:4] == [M, M, M, F1], order
    assert _of(root, "task.deferred_until_tasks")
    guard = [e for e in _events(root) if "3 iterations with no task progress"
             in str(e.get("message", ""))]
    assert guard, "the guard never fired: the deferral reset the count"
    # the guard fired right after F1's one silent iteration, not before it
    # and not later: exactly four worker iterations ran
    assert sup.runner.calls.get("worker") == 4  # type: ignore[attr-defined]


# -- D.4: the cap ---------------------------------------------------------------


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class _Scripted:
    def __init__(self, step):
        self.step = step
        self.calls = 0
        self.prompts: list[str] = []

    def interrupt(self) -> bool:
        return False

    async def run(self, prompt, transcript, **kw):
        self.prompts.append(prompt)
        text = self.step(self, prompt)
        self.calls += 1
        return _ok(text)


def _worker_sup(tmp_path: Path, name: str, tasks: list[dict],
                **cfg) -> LoopSupervisor:
    root = tmp_path / name / "run"
    ws = tmp_path / name / "workspace"
    root.mkdir(parents=True)
    ws.mkdir(parents=True)
    _git(ws, "init", "-q")
    _git(ws, "config", "user.email", "t@example.com")
    _git(ws, "config", "user.name", "t")
    (ws / "seed.txt").write_text("seed")
    _git(ws, "add", "-A")
    _git(ws, "commit", "-q", "-m", "seed")
    run = RunDir(root=root)
    run.update_status(state="running")
    atomic_write_json(run.tasks_file, {"version": 1, "tasks": tasks})
    kw = {"max_approaches": 3, "vigilant": False, "on_complete": "exit",
          "contract_retry_max": 2, "infra_retry_backoff_s": [0.0],
          "infra_retry_backoff_max_s": 0.0, "infra_outage_budget_s": 1000.0,
          "iterations": 1, **cfg}
    sup = LoopSupervisor(JobConfig(run_id=f"cap-{name}", **kw), run, ws)
    sup._approach = 1
    sup._ensure_criteria_baseline()
    return sup


def test_a_spent_budget_refuses_a_deferral_without_proposed_tasks(tmp_path):
    """The forced split gate stays in force: a deferral behind tasks is no
    way around it, and once its ladder runs out the deferral is not applied
    either."""
    sup = _worker_sup(tmp_path, "spent-bare",
                      [_task(status="in-progress"), _task("100")])
    sup.run.update_status(progressBudget={"taskId": M, "used": 3,
                                          "budget": 3})
    worker = _Scripted(lambda w, p: json.dumps(_defer("100")))
    sup.runner = worker  # type: ignore[assignment]
    writes = _Writes(sup)

    asyncio.run(sup._step_worker())

    m = _by_id(sup)[M]
    assert m["status"] == "in-progress"
    assert "deferredBehind" not in m and "dependsOn" not in m
    assert _of(sup.run.root, "task.deferred_until_tasks") == []
    assert writes.count == 0
    # the re-asks carried the gate's refusal of the deferral
    assert any("untilTasks" in p and "owes a split" in p
               for p in worker.prompts[1:]), worker.prompts[1:]


def test_a_spent_budget_takes_the_split_and_never_double_applies_it(tmp_path):
    """Deferral plus proposed_tasks on a spent budget: the gate refuses the
    deferral (nothing written), the worker answers with the split, and the
    split is applied once -- as today -- with no deferral and no id
    collision."""
    def step(w, prompt):
        proposed = [_fix(F1), _fix(F2)]
        if w.calls == 0:
            return json.dumps(_defer(F1, F2, proposed=proposed))
        return json.dumps({"verdict": "no_verdict",
                           "proposed_tasks": proposed})

    sup = _worker_sup(tmp_path, "spent-split", [_task(status="in-progress")])
    sup.run.update_status(progressBudget={"taskId": M, "used": 3,
                                          "budget": 3})
    worker = _Scripted(step)
    sup.runner = worker  # type: ignore[assignment]

    asyncio.run(sup._step_worker())

    tasks = _by_id(sup)
    assert tasks[M]["status"] == "superseded"
    assert "deferredBehind" not in tasks[M]
    assert {F1, F2} <= set(tasks)
    assert [t["id"] for t in sup.run.read_tasks()["tasks"]].count(F1) == 1
    assert _of(sup.run.root, "task.deferred_until_tasks") == []
    assert worker.calls == 2
    assert "owes a split" in worker.prompts[1]
    assert not [e for e in _events(sup.run.root)
                if "already exist" in json.dumps(e)]


def test_a_spent_budget_writes_nothing_for_a_refused_deferral_with_proposals(
        tmp_path):
    sup = _worker_sup(tmp_path, "spent-proposed", [_task(status="in-progress")])
    sup.run.update_status(progressBudget={"taskId": M, "used": 3,
                                          "budget": 3})
    sup.runner = _Scripted(  # type: ignore[assignment]
        lambda w, p: json.dumps(_defer(F1, proposed=[_fix(F1)])))
    writes = _Writes(sup)

    asyncio.run(sup._step_worker())

    assert writes.count == 0
    assert set(_by_id(sup)) == {M}
    assert _by_id(sup)[M]["status"] == "in-progress"


def test_the_cap_refuses_the_fourth_deferral_and_records_it(tmp_path):
    assert JobConfig(run_id="x").defer_behind_tasks_cap == 3
    fixes = [_task(f"10{i}", "completed") for i in range(4)]
    sup = _worker_sup(tmp_path, "cap", [
        _task(status="in-progress", deferralRounds=3,
              dependsOn=["100", "101", "102"]), *fixes])
    worker = _Scripted(lambda w, p: json.dumps(_defer("103")))
    sup.runner = worker  # type: ignore[assignment]

    asyncio.run(sup._step_worker())

    # refused on the ladder (the same worker is re-asked), nothing changes
    assert worker.calls == sup.cfg.contract_retry_max + 1
    m = _by_id(sup)[M]
    assert m["deferralRounds"] == 3 and "deferredBehind" not in m
    assert m["dependsOn"] == ["100", "101", "102"]
    assert m["status"] == "in-progress"
    assert _of(sup.run.root, "task.deferred_until_tasks") == []
    (refused,) = _of(sup.run.root, "task.deferral_refused")[:1]
    assert refused["taskId"] == M and refused["cap"] == 3
    # recorded for the worker's next prompt, once (not once per re-ask)
    recorded = sup.run.read_status()["lastRefusedWorkerSplit"]
    assert recorded["taskId"] == M
    assert len(recorded["errors"]) == 1
    assert "defer_behind_tasks_cap" in recorded["errors"][0]


def test_three_deferrals_are_accepted_and_the_fourth_refusal_reaches_the_prompt(
        tmp_path):
    """Whole path on one task: three accepted rounds (the event's `round`
    counts up), then the fourth is refused and its text is in the NEXT
    prompt the worker is handed."""
    ids = ["101", "102", "103", "104"]
    done = [_task(i, "completed") for i in ids]
    sup = _worker_sup(tmp_path, "rounds", [_task(status="in-progress"), *done],
                      iterations=40)
    rounds = iter(ids)

    def step(w, prompt):
        if "last proposed task split was refused" in prompt:
            w.saw_refusal = True
            return json.dumps({"verdict": "complete", "task_id": M})
        return json.dumps(_defer(next(rounds, ids[-1])))

    worker = _Scripted(step)
    worker.saw_refusal = False
    sup.runner = worker  # type: ignore[assignment]

    asyncio.run(sup._step_worker())

    events = _of(sup.run.root, "task.deferred_until_tasks")
    assert [e["round"] for e in events] == [1, 2, 3]
    assert _of(sup.run.root, "task.deferral_released")
    assert worker.saw_refusal, "the refusal never reached the worker's prompt"
    assert _by_id(sup)[M]["status"] == "completed"


_AFTER = ["silent", "progress", "progress", "progress", "split"]


def _accounting_after(tmp_path, name, defers_first: bool) -> list[dict]:
    """Drive task M through `_step_worker` and return what the engine had
    recorded at each dispatch of the script `_AFTER`: the persisted
    `progressBudget` record and whether the prompt owed a forced split.

    With `defers_first`, M first defers behind four (completed) tasks in
    four iterations: three are accepted (each released at once), the fourth
    is refused by the cap through the contract ladder for real -- every
    re-ask answers with the deferral again -- and only then does `_AFTER`
    begin. Without it, M never defers and `_AFTER` begins at once."""
    targets = ["101", "102", "103", "104"]
    sup = _worker_sup(
        tmp_path, name,
        [_task(status="in-progress"), *[_task(i, "completed") for i in targets]],
        iterations=(len(targets) if defers_first else 0) + len(_AFTER))
    snaps: list[dict] = []
    script = iter(_AFTER)
    deferrals = iter(targets)
    state = {"deferring": defers_first, "last": targets[-1]}

    def step(w, prompt):
        if state["deferring"]:
            if "last proposed task split was refused" in prompt:
                # the cap's refusal reached this next prompt: from here on
                # M is an ordinary task
                state["deferring"] = False
            else:
                # a fresh dispatch defers behind the next target; a re-ask
                # inside the refused iteration insists on the last one
                return json.dumps(_defer(next(deferrals, state["last"])))
        kind = next(script)
        snaps.append({"progressBudget": sup.run.read_status().get(
                          "progressBudget"),
                      "forcedSplit": "This task's progress budget is spent"
                      in prompt,
                      "kind": kind})
        if kind == "silent":
            return json.dumps({"verdict": "no_verdict"})
        if kind == "progress":
            f = f"evidence-{len(snaps)}.txt"
            (sup.workspace / f).write_text(f)
            return json.dumps({"verdict": "no_verdict", "progress": {
                "summary": "wrote evidence",
                "evidence": [{"kind": "file", "ref": f}]}})
        return json.dumps({"verdict": "no_verdict",
                           "proposed_tasks": [_fix("201")]})

    sup.runner = _Scripted(step)  # type: ignore[assignment]
    asyncio.run(sup._step_worker())
    if defers_first:
        events = _of(sup.run.root, "task.deferred_until_tasks")
        assert [e["round"] for e in events] == [1, 2, 3]
        assert _of(sup.run.root, "task.deferral_refused")
        assert _by_id(sup)[M]["deferralRounds"] == 3
    return snaps


def test_after_a_real_refusal_the_task_spends_progress_budget_like_any_other(
        tmp_path):
    """D.4: once the cap has refused a deferral, the task is on ordinary
    progress accounting. Its next iterations -- a no-progress one, then
    three corroborated progress claims -- leave exactly the progress-budget
    record a never-deferring task's do, and the forced split falls due at
    the same dispatch."""
    control = _accounting_after(tmp_path, "control", defers_first=False)
    capped = _accounting_after(tmp_path, "capped", defers_first=True)

    assert [s["kind"] for s in control] == _AFTER
    assert capped == control
    budgets = [s["progressBudget"] for s in control]
    # the no-progress iteration spent nothing; each corroborated claim one
    assert budgets[0] is None and budgets[1] is None
    assert [b["used"] for b in budgets[2:]] == [1, 2, 3]
    assert [s["forcedSplit"] for s in control] == [False] * 4 + [True]


# -- D.5: the stub run ----------------------------------------------------------


def test_a_measuring_task_goes_red_defers_behind_two_fixes_and_the_rerun_completes(
        tmp_path):
    """D.5 under vigilant verification: the measuring task defers behind two
    fix tasks proposed in the same report; each fix is completed AND
    validated before the measuring task is released and re-run, and the
    re-run itself validates."""
    root = tmp_path / "run"
    order: list[str] = []

    def worker(sup, prompt):
        tid = _assigned(sup)
        order.append(tid)
        if tid == M and order.count(M) == 1:
            # the measurement is red: defer behind two fix tasks, proposed
            # in the same report
            return _reply(_defer(F1, F2, proposed=[_fix(F1), _fix(F2)]))
        if tid == M:
            # the re-run happens only once both fixes are validated
            fixes = _by_id(sup)
            order.append(f"fixes:{fixes[F1]['status']},{fixes[F2]['status']}")
        return _reply({"verdict": "complete", "task_id": tid})

    def verify(sup, prompt):
        (t,) = [t for t in sup.run.read_tasks()["tasks"]
                if t["status"] == "awaiting-validation"]
        order.append(f"verify:{t['id']}")
        return _ok(json.dumps({"task_id": t["id"], "verdict": "verified"}))

    sup, state = _run_resumed(
        root,
        {"worker": [worker], "verify": [verify],
         "review": [lambda s, p: _ok(json.dumps({"verdict": "verified"}))]},
        [_task(status="in-progress")], vigilant=True)

    assert order == [M, F1, f"verify:{F1}", F2, f"verify:{F2}",
                     M, "fixes:validated,validated", f"verify:{M}"], order
    tasks = _by_id(sup)
    assert {t["status"] for t in tasks.values()} == {"validated"}
    assert tasks[M]["dependsOn"] == [F1, F2]
    assert "deferredBehind" not in tasks[M]
    (deferred,) = _of(root, "task.deferred_until_tasks")
    assert (deferred["task"], deferred["ids"], deferred["round"]) == (
        M, [F1, F2], 1)
    (released,) = _of(root, "task.deferral_released")
    assert released["taskId"] == M and released["releasedBy"] == "tasks"
    assert released["ids"] == [F1, F2]
    assert state == "succeeded", sup.run.read_status()


def test_a_time_only_deferral_is_unchanged_and_carries_no_task_fields(tmp_path):
    sup = _sup(tmp_path, [_task(status="in-progress")],
               job_timeout_s=10**10)
    assert sup._apply_worker_deferred_report(
        {"verdict": "deferred", "until": "2099-01-01T00:00:00Z",
         "reason": "wait"}, M) == []
    m = _by_id(sup)[M]
    assert m["deferredUntil"] == "2099-01-01T00:00:00Z"
    assert not {"deferredBehind", "deferralRounds", "dependsOn"} & set(m)
    assert _of(sup.run.root, "task.deferred_until_tasks") == []


def test_untiltasks_takes_a_time_string_until_as_its_time_bound(tmp_path):
    """The 0.41.0 text refused this ("not both"); the time string is now the
    deferral's time bound, an independent release condition beside the tasks.
    Covered end to end by tests/component/engine/
    test_deferred_tasks_time_bound.py."""
    sup = _sup(tmp_path, [_task(status="in-progress"), _task(F1)],
               job_timeout_s=10**10)
    assert sup._apply_worker_deferred_report(
        _defer(F1, until="2099-01-01T00:00:00Z"), M) == []
    m = _by_id(sup)[M]
    assert m["deferredBehind"] == [F1]
    assert m["deferredUntil"] == "2099-01-01T00:00:00Z"


def test_worker_md_teaches_untiltasks_and_its_cap():
    text = " ".join((Path(__file__).resolve().parents[3] / "src" / "ralphd"
                     / "prompts" / "worker.md").read_text().split())
    assert "untilTasks" in text and "`proposed_tasks`" in text
    assert "defer_behind_tasks_cap" in text
    assert "spends no progress budget" in text
