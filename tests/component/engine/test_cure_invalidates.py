"""Task 032 (PRD requirement E.3, #167, steer 001): `insert_cure_tasks`
reads a finding's own optional `invalidates` -- zero or more in-checkout
paths the finding's cure invalidates (`engine/findings.py`'s
`FINDING_SCHEMA`) -- one path at a time, in `invalidates` order:

* an ordinary path with no existing task already tracking it gets one
  brand-new re-take task appended, `dependsOn` the cure task, whose
  `successCriteria` states the path is re-taken at the tree the cure
  leaves (never a bare repeat of the finding's own prose);
* a path that IS the plan's own final lane-evidence record -- a task
  whose `successCriteria` names the path and that itself `dependsOn`s
  the check-run verification step(s) it records -- instead re-opens
  that record task and its verification task(s) (`status` back to
  `"pending"`) and chains cure -> verification -> record by adding the
  cure task to each verification task's own `dependsOn` (the record
  task already depends on its verification task, so the chain is
  complete once that one edge is added). No new task is appended for
  that path.

#209 defect 3 narrows both branches without touching that invariant, and
its own group of nodes sits between the second and the third below: a task
the ENGINE authored (`origin: "review-cure"`) is never recognised as the
record or as a verification step, so a later pass stops re-opening an
earlier pass's LANDED cure task; and one path re-uses this approach's
existing re-take row rather than growing a second one with the same title.
Its RESIDUAL narrows the same walk once more, in the group after that: a
dependency the PLAN declares to be a pure ordering edge
(`tasks[].orderingOnly`) is not an evidence step, so the re-open leaves it
alone -- while an absent declaration still means "every edge produces
evidence", the reading every plan written without the field gets.

Five groups of nodes:

* the per-path insertion itself, direct against `insert_cure_tasks`
  (`_make_run`, the same harness `tests/test_cure_pass.py`'s own
  collision-avoidance section already uses);
* the lane re-open chain, same harness, a fixture pair shaped like a
  "verify every lane" task depended on by a "record every lane" task;
* the cure-origin exclusion and the per-path re-take reuse, same harness
  (#209 defect 3);
* the planner-declared ordering edge, same harness (#209 defect 3's
  residual): the narrowing, the absent-field default, a re-pointed edge
  defaulting back to evidence-producing, and the one behaviour the narrowing
  gives up (a declared edge at `failed` is not resurrected);
* the emitted event's payload -- driving a real `LoopSupervisor.
  _step_review()` pass over a finding carrying `invalidates` of both
  shapes at once, and reading `approach.cure_pass`'s own `taskIds`
  back off `events.jsonl`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from ralphd.engine import findings
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import (
    PRE_CURE_HEAD_RECORDED_EVENT,
    RunDir,
    apply_worker_dependency_repoints,
    atomic_write_json,
    insert_cure_tasks,
    invalidates_reopen_walk,
    records_pending_reconciliation,
    task_blocked_by,
)

from tests.conftest import supervisor_factory
from tests.event_wait import scaled


def _bounded(coro, timeout: float = 30.0):
    """Task 073's guard (`tests/test_loop_driving_await_guard.py`, steer
    001 \u00a72): a loop-driving await (`_step_review` here) is never run
    bare -- `_step_paused`'s `await self._gate()` and a repeating scripted
    step are both forever-traps -- so every drive in this module goes
    through one bounded wrapper, the same shape task 072 gave
    `tests/test_peer_verdict_gate.py`.
    """
    return asyncio.run(asyncio.wait_for(coro, scaled(timeout)))


def _blocking_curable_finding(clause: str, evidence: str, **overrides) -> dict:
    payload = {"severity": "blocking", "curable": True, "clause": clause,
               "evidence": evidence}
    payload.update(overrides)
    return payload


def _make_run(root: Path, existing_tasks: list) -> RunDir:
    root.mkdir(parents=True, exist_ok=True)
    run = RunDir(root=root)
    atomic_write_json(run.tasks_file, {"version": 1, "tasks": existing_tasks})
    return run


def _task(tid: str, *, status: str = "pending", depends: list | None = None,
          criteria: str = "n/a") -> dict:
    return {"id": tid, "title": tid, "successCriteria": criteria,
            "status": status, "origin": "planner",
            "dependsOn": list(depends or []), "tier": "normal"}


def _set_status(run: RunDir, tid: str, status: str) -> None:
    """Move one task's `status` on disk, the way a real completion write
    already has by the time requirement B.4's reconciliation hook runs."""
    data = run.read_tasks()
    for t in data["tasks"]:
        if t["id"] == tid:
            t["status"] = status
            break
    else:                                        # pragma: no cover - fixture
        raise AssertionError(f"no task {tid} in the fixture")
    run.write_tasks(data)


# ---------------------------------------------------------------------------
# Per-path insertion: an ordinary invalidated path with no existing task.
# ---------------------------------------------------------------------------


def test_a_plain_invalidated_path_gets_one_new_retake_task(tmp_path):
    root = tmp_path / "run"
    run = _make_run(root, [])

    finding = _blocking_curable_finding(
        "requirement E.3 (#167)", "the record went stale",
        invalidates=["docs/testing.md"])
    inserted = insert_cure_tasks(run, 1, [finding])

    # the cure task, plus exactly one re-take task for the one path.
    assert len(inserted) == 2
    cure_id, retake_id = inserted

    data = run.read_tasks()
    tasks = {t["id"]: t for t in data["tasks"]}
    assert set(tasks) == {cure_id, retake_id}

    retake_task = tasks[retake_id]
    assert retake_task["status"] == "pending"
    assert retake_task["dependsOn"] == [cure_id]
    assert "docs/testing.md" in retake_task["successCriteria"]
    assert "re-taken" in retake_task["successCriteria"]
    assert retake_task["origin"] == "review-cure"


def test_multiple_paths_on_one_finding_each_get_their_own_retake_task(tmp_path):
    root = tmp_path / "run"
    run = _make_run(root, [])

    finding = _blocking_curable_finding(
        "requirement E.3 (#167)", "two records went stale",
        invalidates=["docs/testing.md", "docs/architecture.md"])
    inserted = insert_cure_tasks(run, 1, [finding])

    assert len(inserted) == 3
    cure_id = inserted[0]
    retake_ids = inserted[1:]
    assert len(set(retake_ids)) == 2

    data = run.read_tasks()
    tasks = {t["id"]: t for t in data["tasks"]}
    named_paths = {tasks[rid]["successCriteria"].split(" is ")[0]
                  for rid in retake_ids}
    assert named_paths == {"docs/testing.md", "docs/architecture.md"}
    for rid in retake_ids:
        assert tasks[rid]["dependsOn"] == [cure_id]


def test_a_finding_with_no_invalidates_leaves_the_prior_behaviour_unchanged(tmp_path):
    root = tmp_path / "run"
    run = _make_run(root, [])

    finding = _blocking_curable_finding("requirement E (#113)", "no paths named")
    inserted = insert_cure_tasks(run, 1, [finding])

    assert inserted == ["cure-01-01"]


# ---------------------------------------------------------------------------
# The lane re-open chain: a path that IS the plan's own final
# lane-evidence record.
# ---------------------------------------------------------------------------

RECORD_PATH = "artifacts/reports/v0.20-lanes.md"


def _lane_fixture_tasks(record_status: str = "completed",
                        verify_status: str = "validated") -> list:
    return [
        _task("057", status=verify_status, criteria="verify every lane"),
        _task("058", status=record_status, depends=["057"],
              criteria=f"One commit adds {RECORD_PATH} naming the shipped sha."),
    ]


def test_a_finding_against_the_final_lane_evidence_record_reopens_the_chain(tmp_path):
    root = tmp_path / "run"
    run = _make_run(root, _lane_fixture_tasks())

    finding = _blocking_curable_finding(
        "the shipped sha's lanes moved", "a later commit landed after the record",
        invalidates=[RECORD_PATH])
    inserted = insert_cure_tasks(run, 1, [finding])

    # the cure task, plus the reopened verification (057) and record (058)
    # ids -- no brand-new task appended for this path.
    assert len(inserted) == 3
    cure_id = inserted[0]
    assert set(inserted[1:]) == {"057", "058"}

    data = run.read_tasks()
    tasks = {t["id"]: t for t in data["tasks"]}
    assert len(tasks) == 3  # 057, 058, and the one new cure task -- no retake task

    verify = tasks["057"]
    record = tasks["058"]
    assert verify["status"] == "pending"
    assert record["status"] == "pending"
    # chained cure -> verification -> record: the cure task joins 057's own
    # dependsOn; 058 already depended on 057, untouched.
    assert cure_id in verify["dependsOn"]
    assert record["dependsOn"] == ["057"]


def test_the_chain_reopens_regardless_of_the_tasks_prior_terminal_status(tmp_path):
    """The re-open itself is still unconditional -- every pass, from any
    prior terminal status, on the finding's `invalidates` prediction alone.
    But since v0.23 requirement B.4 (task 008) that re-open is PROVISIONAL,
    not final: once every cure task that named this record's baseline
    reaches `completed`/`validated`, `state.records_pending_reconciliation`
    plus `LoopSupervisor._reconcile_pre_cure_heads` may walk it straight
    back to the very status asserted here through the declared un-reopen
    edge, if the cure's real diff never touched the record's cited path.
    This test only pins the re-open moment itself; it does not exercise
    that later walk-back (see this same module's `test_a_cure_diff_that_
    misses_the_cited_path_un_reopens_the_record` and its neighbours).
    """
    root = tmp_path / "run"
    run = _make_run(root, _lane_fixture_tasks(record_status="validated",
                                              verify_status="validated"))

    finding = _blocking_curable_finding(
        "the shipped sha's lanes moved", "a later commit landed after the record",
        invalidates=[RECORD_PATH])
    insert_cure_tasks(run, 1, [finding])

    data = run.read_tasks()
    tasks = {t["id"]: t for t in data["tasks"]}
    assert tasks["057"]["status"] == "pending"
    assert tasks["058"]["status"] == "pending"


def test_an_unrelated_path_alongside_the_record_path_still_gets_its_own_task(tmp_path):
    root = tmp_path / "run"
    run = _make_run(root, _lane_fixture_tasks())

    finding = _blocking_curable_finding(
        "two things went stale", "the lanes moved and the suite budget too",
        invalidates=[RECORD_PATH, "artifacts/reports/v0.20-suite-budget.md"])
    inserted = insert_cure_tasks(run, 1, [finding])

    cure_id = inserted[0]
    assert set(inserted[1:]) & {"057", "058"} == {"057", "058"}
    remaining = [i for i in inserted[1:] if i not in ("057", "058")]
    assert len(remaining) == 1
    retake_id = remaining[0]

    data = run.read_tasks()
    tasks = {t["id"]: t for t in data["tasks"]}
    assert "artifacts/reports/v0.20-suite-budget.md" in tasks[retake_id]["successCriteria"]
    assert tasks[retake_id]["dependsOn"] == [cure_id]


# ---------------------------------------------------------------------------
# Task 005 (PRD requirement B.1, #221): the pure predicate extracted from
# the walk above, called directly over a tasks list -- no `RunDir`, no
# write.
# ---------------------------------------------------------------------------


def test_the_reopen_walk_predicate_pins_the_would_reopen_ids_without_mutating(tmp_path):
    tasks = _lane_fixture_tasks()
    before = json.loads(json.dumps(tasks))

    walk = invalidates_reopen_walk(
        tasks, [RECORD_PATH, "docs/testing.md", "", 7, None])

    assert len(walk) == 5
    record_task, verification_tasks = walk[0]
    assert record_task["id"] == "058"
    assert [t["id"] for t in verification_tasks] == ["057"]
    # a path with no lane-evidence chain, an empty string, and two
    # non-string entries all come back `None` -- the re-take branch's
    # territory, never this predicate's.
    assert walk[1:] == [None, None, None, None]

    # pure: the tasks list handed in is exactly as it went in.
    assert tasks == before


def test_the_reopen_walk_predicate_returns_empty_for_a_non_list_invalidates(tmp_path):
    tasks = _lane_fixture_tasks()
    assert invalidates_reopen_walk(tasks, None) == []
    assert invalidates_reopen_walk(tasks, "not-a-list") == []
    assert invalidates_reopen_walk(tasks, []) == []


# ---------------------------------------------------------------------------
# #209 defect 3: the engine's own cure output is never lane evidence, and
# one path never grows a second re-take task.
# ---------------------------------------------------------------------------

CURE_PATH = "src/ralphd/log_merge.py"


def _cure_task(tid: str, *, status: str = "validated", depends=None,
               title: str | None = None, criteria: str = "cure the finding") -> dict:
    """A row the ENGINE authored on an earlier cure pass over this same
    approach (`state.cure_task_from_finding`/`_retake_task_from_path`'s own
    shape): the distinguishing fact is `origin: "review-cure"`."""
    return {"id": tid, "title": title if title is not None else tid,
            "successCriteria": criteria, "status": status,
            "origin": "review-cure", "dependsOn": list(depends or []),
            "tier": "normal"}


def test_the_engines_own_cure_task_is_never_a_verification_step(tmp_path):
    """The measured deck-phase4/selfdev-v022 shape: pass 1 adds a `cure ->
    record` edge onto a genuine planner record, and on pass 2 that edge made
    the pass-1 CURE TASK look like a verification step to re-open --
    `deck-phase4` reset `cure-03-01`/`cure-03-02` from `validated` to
    `pending` and re-worked them; `selfdev-v022` left `cure-01-01` `pending`
    behind three LATER cure tasks. All three phases of the filter are pinned
    here because they are one decision with three consequences -- the third
    added by the unit-3 review, which found the CANDIDATE half of the filter
    discriminated by no fixture at all: for an ordinary re-take row the
    verification half already decides the outcome by itself, so the candidate
    half needs the one shape where it does not.
    """
    # Phase 1: the record's dependsOn names a planner verification step AND
    # pass 1's own cure task. Only the planner pair is re-opened.
    run = _make_run(tmp_path / "run", [
        _task("057", status="validated", criteria="verify every lane"),
        _task("058", status="validated", depends=["057", "cure-01-01"],
              criteria=f"One commit adds {RECORD_PATH} naming the shipped sha."),
        _cure_task("cure-01-01"),
    ])
    finding = _blocking_curable_finding(
        "the lanes moved again", "a second cure landed after the record",
        invalidates=[RECORD_PATH])
    inserted = insert_cure_tasks(run, 1, [finding])

    tasks = {t["id"]: t for t in run.read_tasks()["tasks"]}
    assert tasks["057"]["status"] == "pending"
    assert tasks["058"]["status"] == "pending"
    # the landed cure task keeps its terminal status, its own dependsOn, and
    # is absent from the ids the pass reports as put back into motion.
    assert tasks["cure-01-01"]["status"] == "validated"
    assert tasks["cure-01-01"]["dependsOn"] == []
    assert "cure-01-01" not in inserted
    assert set(inserted[1:]) == {"057", "058"}

    # Phase 2: the behaviour this gives up, stated rather than implied -- a
    # record whose ONLY verification step is an engine-authored row is no
    # longer re-opened, so the path falls back to a re-take task and is
    # still re-recorded at the new cure's tree.
    run2 = _make_run(tmp_path / "run2", [
        _task("058", status="validated", depends=["cure-01-01"],
              criteria=f"One commit adds {RECORD_PATH} naming the shipped sha."),
        _cure_task("cure-01-01"),
    ])
    inserted2 = insert_cure_tasks(run2, 1, [finding])
    tasks2 = {t["id"]: t for t in run2.read_tasks()["tasks"]}
    assert tasks2["058"]["status"] == "validated"  # not re-opened
    assert tasks2["cure-01-01"]["status"] == "validated"
    retakes = [t for t in tasks2.values() if t["title"] == f"Re-take {RECORD_PATH}"]
    assert len(retakes) == 1
    assert retakes[0]["id"] in inserted2
    assert retakes[0]["dependsOn"] == [inserted2[0]]

    # Phase 3: the shape only the CANDIDATE half of the filter reaches -- an
    # engine-authored re-take row whose own `dependsOn` was re-pointed onto
    # PLANNER work, which an operator `steer task-update` writes today (and a
    # worker's accepted `proposed_task_updates` will). Its verification list
    # is non-empty and legitimate, so the verification half of the filter
    # does not skip it; without the candidate half the engine's own row is
    # matched AS the record, `060` is dragged out of `validated`, and the row
    # never receives this pass's cure edge at all.
    run3 = _make_run(tmp_path / "run3", [
        _task("060", status="validated", criteria="verify every lane"),
        {**_cure_task("retake-01-01-01", status="validated",
                      title=f"Re-take {RECORD_PATH}", depends=["060"]),
         "successCriteria": (f"{RECORD_PATH} is re-taken (re-recorded) at "
                             "the tree cure task cure-01-01 leaves.")},
    ])
    inserted3 = insert_cure_tasks(run3, 1, [finding])
    tasks3 = {t["id"]: t for t in run3.read_tasks()["tasks"]}
    assert tasks3["060"]["status"] == "validated"     # never dragged back
    assert tasks3["060"]["dependsOn"] == []           # and never chained onto
    assert "060" not in inserted3
    # the re-take row is re-used instead, exactly as any other pass would.
    assert tasks3["retake-01-01-01"]["status"] == "pending"
    assert tasks3["retake-01-01-01"]["dependsOn"] == ["060", inserted3[0]]
    assert inserted3 == [inserted3[0], "retake-01-01-01"]


def test_a_later_cure_pass_reuses_the_retake_task_and_never_reopens_the_cure(tmp_path):
    """Route 1 of the same misclassification, plus Change 2's reuse. A
    re-take task's own `successCriteria` names its path verbatim and it
    `dependsOn`s its cure task, so from pass 2 on it satisfied "criteria
    names the path AND a non-empty dependsOn" and was matched as the plan's
    own lane-evidence record -- which re-opened its cure task and wrote a
    cure-to-cure edge (`selfdev-v022`: `cure-01-01.dependsOn ==
    ['cure-01-02']`). Now the re-take is invisible to that recognition and
    the path re-uses that ONE row at the new cure's tree instead.
    """
    run = _make_run(tmp_path / "run", [])
    finding = _blocking_curable_finding(
        "requirement E.3 (#167)", "the merge went stale",
        invalidates=[CURE_PATH])
    first = insert_cure_tasks(run, 1, [finding])
    assert len(first) == 2
    first_cure, retake_id = first

    # the worker landed both: the re-take is validated when pass 2 arrives.
    # Written through `run.write_tasks` (not `atomic_write_json` against the
    # view copy `_make_run` seeds) because `read_tasks` reads only the
    # protected, authoritative copy the first call above just created.
    data = run.read_tasks()
    for t in data["tasks"]:
        t["status"] = "validated"
        # and `LoopSupervisor._check_criteria_edits` -- which runs on EVERY
        # worker pass -- has stamped each row's criteria baseline by now, so
        # the re-take row pass 2 re-uses carries pass 1's fingerprint. This
        # is what makes the assertion at the end of this node non-vacuous
        # (#209, unit 8): without the engine moving that baseline forward in
        # the same write as the restatement, the next `_check_criteria_edits`
        # RESTORES pass 1's sentence and accuses a worker of tampering.
        t["criteriaFingerprint"] = hashlib.sha256(
            t["successCriteria"].encode("utf-8")).hexdigest()
        t["criteriaOfRecord"] = t["successCriteria"]
    run.write_tasks(data)

    second = insert_cure_tasks(run, 1, [finding])
    assert len(second) == 2
    second_cure = second[0]
    assert second[1] == retake_id  # the SAME row, named once

    tasks = {t["id"]: t for t in run.read_tasks()["tasks"]}
    assert len([t for t in tasks.values()
                if t["title"] == f"Re-take {CURE_PATH}"]) == 1
    assert tasks[retake_id]["status"] == "pending"      # stale at the new tree
    assert tasks[retake_id]["dependsOn"] == [first_cure, second_cure]
    # and its criterion is restated over THIS pass's cure task rather than
    # left naming pass 1's (unit-3 review): a verify hat scoring the
    # re-record must be told the tree it is owed, not one a pass out of date.
    assert tasks[retake_id]["successCriteria"] == (
        f"{CURE_PATH} is re-taken (re-recorded) at the tree cure task "
        f"{second_cure} leaves.")
    # and the criteria baseline moved forward in the SAME write as the
    # restatement (fix #132's rule, applied to this second engine writer):
    # otherwise the next `_check_criteria_edits` reverts the restatement,
    # blames a worker for the engine's own write, and sets the sticky
    # `criteriaEditedAfterValidationFailure` marker that
    # `findings.flagged_criteria_findings` turns into a blocking finding on
    # every later review pass -- no `verified` verdict possible thereafter.
    assert tasks[retake_id]["criteriaFingerprint"] == hashlib.sha256(
        tasks[retake_id]["successCriteria"].encode("utf-8")).hexdigest()
    assert (tasks[retake_id]["criteriaOfRecord"]
            == tasks[retake_id]["successCriteria"])
    # pass 1's landed cure task is left exactly where the worker left it.
    assert tasks[first_cure]["status"] == "validated"
    assert tasks[first_cure]["dependsOn"] == []


def test_two_findings_naming_the_same_path_share_one_retake_task(tmp_path):
    """Change 2 within ONE call: the per-(finding, path) re-take append was
    the one non-idempotent cost left inside a single `insert_cure_tasks`
    call. Contrast `test_multiple_paths_on_one_finding_each_get_their_own_
    retake_task` above, which keeps the one-task-per-DISTINCT-path property.
    """
    run = _make_run(tmp_path / "run", [])
    findings = [
        _blocking_curable_finding("requirement A", "first",
                                  invalidates=["docs/testing.md"]),
        _blocking_curable_finding("requirement B", "second",
                                  invalidates=["docs/testing.md"]),
    ]
    inserted = insert_cure_tasks(run, 1, findings)

    tasks = {t["id"]: t for t in run.read_tasks()["tasks"]}
    retakes = [t for t in tasks.values()
               if t["title"] == "Re-take docs/testing.md"]
    assert len(retakes) == 1
    # one re-take, depending on BOTH cure tasks in finding order, and named
    # exactly once in the returned ids.
    assert retakes[0]["dependsOn"] == ["cure-01-01", "cure-01-02"]
    assert inserted.count(retakes[0]["id"]) == 1
    assert inserted == ["cure-01-01", retakes[0]["id"], "cure-01-02"]


def test_a_retake_blocked_by_a_dead_cure_dependency_is_not_reused(tmp_path):
    """The deadlock guard on Change 2's reuse: a re-take whose own
    `dependsOn` names a `failed`/`skipped` task can never be selected again
    (`scheduler.select_next_task`), so reusing it would turn today's
    duplicate row into #206's "no selectable tasks" shape. A fresh re-take
    is appended instead -- exactly the pre-change behaviour -- and the dead
    edge is never inherited.
    """
    run = _make_run(tmp_path / "run", [
        _cure_task("cure-01-09", status="failed"),
        _cure_task("retake-01-09-01", status="validated",
                   title=f"Re-take {CURE_PATH}", depends=["cure-01-09"],
                   criteria=f"{CURE_PATH} is re-taken (re-recorded)."),
    ])
    finding = _blocking_curable_finding(
        "requirement E.3 (#167)", "stale again", invalidates=[CURE_PATH])
    inserted = insert_cure_tasks(run, 1, [finding])

    tasks = {t["id"]: t for t in run.read_tasks()["tasks"]}
    assert tasks["retake-01-09-01"]["status"] == "validated"      # untouched
    assert tasks["retake-01-09-01"]["dependsOn"] == ["cure-01-09"]
    fresh = [t for t in tasks.values()
             if t["title"] == f"Re-take {CURE_PATH}"
             and t["id"] != "retake-01-09-01"]
    assert len(fresh) == 1
    assert fresh[0]["dependsOn"] == [inserted[0]]
    assert fresh[0]["id"] in inserted


# ---------------------------------------------------------------------------
# #209 defect 3's residual: a dependency the PLAN declares to be a pure
# ordering edge is not evidence, so the re-open leaves it alone.
# ---------------------------------------------------------------------------


def test_a_dependency_declared_ordering_only_is_not_dragged_back(tmp_path):
    """The `selfdev-v022` shape the earlier nodes above could not reach: a
    requirement-G finding named a test module, the record `013`'s criteria
    cited that module, and `012` -- `validated`, its work landed at
    `751abe5e` with a green nightly per `013`'s own notes -- was re-opened
    and re-worked purely for sitting in `013.dependsOn`. The engine cannot
    tell that ordering edge from an evidence-producing one by reading
    criteria text, so the plan declares it (`tasks[].orderingOnly`, read
    through `plan_ingestion.ordering_only_dependencies`).

    Four phases, one decision:

    * a declared ordering edge keeps its terminal status and is absent from
      the returned ids, and -- the requirement E.3 half, which is why this
      belongs in the same node -- the cure edge lands on the RECORD itself
      when no verification step was re-opened to carry it, so the re-record
      still cannot be picked ahead of the cure;
    * the same fixture with the field ABSENT re-opens both tasks, chaining
      cure -> verification -> record exactly as every plan written without
      the field already does. That backward compatibility is the field's
      load-bearing safety property, so it is pinned here and not merely
      implied by the older nodes above;
    * a declaration is intersected with the row's LIVE `dependsOn`, so an
      edge some other writer re-pointed (here the real one, `state.apply_
      worker_dependency_repoints` from a worker's `proposed_task_updates`)
      defaults to evidence-producing, and the leftover declaration for an id
      that is no longer a dependency is inert;
    * the ONE behaviour this narrowing gives up, pinned explicitly rather
      than left to the source docstring (unit-7 review, the same way #209
      defect 3's own carve-out is pinned in `test_the_engines_own_cure_task_
      is_never_a_verification_step`): a declared ordering edge sitting at
      `failed` is NOT resurrected to `pending` by the re-open, so the
      re-opened record is blocked on it -- which is the input the doomed-plan
      net (`LoopSupervisor._doomed_plan_fault`, task 007/#99) reads to route
      the approach to review, not a starved plan.
    """
    record_criteria = f"One commit adds {RECORD_PATH} naming the shipped sha."
    finding = _blocking_curable_finding(
        "the shipped sha's lanes moved", "a later commit landed after the record",
        invalidates=[RECORD_PATH])

    # Phase 1: declared ordering-only.
    run = _make_run(tmp_path / "run", [
        _task("012", status="validated", criteria="the earlier deliverable"),
        {**_task("013", status="validated", depends=["012"],
                 criteria=record_criteria),
         "orderingOnly": ["012"]},
    ])
    inserted = insert_cure_tasks(run, 1, [finding])

    tasks = {t["id"]: t for t in run.read_tasks()["tasks"]}
    cure_id = inserted[0]
    assert tasks["012"]["status"] == "validated"      # never dragged back
    assert tasks["012"]["dependsOn"] == []            # and never chained onto
    assert "012" not in inserted
    assert inserted == [cure_id, "013"]
    # the record is still re-opened, every pass, and carries the cure edge
    # itself now that no verification step was re-opened to carry it.
    assert tasks["013"]["status"] == "pending"
    assert tasks["013"]["dependsOn"] == ["012", cure_id]

    # Phase 2: the identical fixture with no declaration -- today's behaviour,
    # unchanged, because an absent field means "every edge produces evidence".
    run2 = _make_run(tmp_path / "run2", [
        _task("012", status="validated", criteria="the earlier deliverable"),
        _task("013", status="validated", depends=["012"], criteria=record_criteria),
    ])
    inserted2 = insert_cure_tasks(run2, 1, [finding])
    tasks2 = {t["id"]: t for t in run2.read_tasks()["tasks"]}
    assert tasks2["012"]["status"] == "pending"
    assert tasks2["013"]["status"] == "pending"
    assert tasks2["012"]["dependsOn"] == [inserted2[0]]   # cure -> verification
    assert tasks2["013"]["dependsOn"] == ["012"]          # -> record, untouched
    assert set(inserted2[1:]) == {"012", "013"}

    # Phase 3: a re-pointed edge nobody declared is evidence-producing.
    run3 = _make_run(tmp_path / "run3", [
        _task("012", status="validated", criteria="the earlier deliverable"),
        _task("014", status="validated", criteria="the replacement deliverable"),
        {**_task("013", status="validated", depends=["012"],
                 criteria=record_criteria),
         "orderingOnly": ["012"]},
    ])
    assert apply_worker_dependency_repoints(run3, [
        {"task_id": "013", "dependsOn": ["014"],
         "reason": "014 carries the work 012 was standing in for"},
    ]) == ["013"]
    inserted3 = insert_cure_tasks(run3, 1, [finding])
    tasks3 = {t["id"]: t for t in run3.read_tasks()["tasks"]}
    assert tasks3["014"]["status"] == "pending"           # the new edge IS evidence
    assert tasks3["014"]["dependsOn"] == [inserted3[0]]
    assert tasks3["013"]["status"] == "pending"
    assert tasks3["013"]["dependsOn"] == ["014"]          # no edge on the record
    assert set(inserted3[1:]) == {"013", "014"}
    # the stale declaration for the dropped id is inert, never re-applied
    assert tasks3["013"]["orderingOnly"] == ["012"]

    # Phase 4: the give-up. A declared ordering edge at `failed` is left
    # `failed` -- an evidence re-open must not write `pending` over a terminal
    # failure for an edge the plan says is a real ordering requirement -- so
    # the re-opened record is blocked on it rather than schedulable, and THAT
    # map is what routes the approach to review (`_doomed_plan_fault`).
    run4 = _make_run(tmp_path / "run4", [
        _task("012", status="failed", criteria="the earlier deliverable"),
        {**_task("013", status="validated", depends=["012"],
                 criteria=record_criteria),
         "orderingOnly": ["012"]},
    ])
    inserted4 = insert_cure_tasks(run4, 1, [finding])
    doc4 = run4.read_tasks()
    tasks4 = {t["id"]: t for t in doc4["tasks"]}
    assert tasks4["012"]["status"] == "failed"            # not resurrected
    assert inserted4 == [inserted4[0], "013"]             # and never named
    assert tasks4["013"]["status"] == "pending"
    assert tasks4["013"]["dependsOn"] == ["012", inserted4[0]]
    assert task_blocked_by(doc4["tasks"]) == {"013": ["012"]}


# ---------------------------------------------------------------------------
# The emitted event's payload: a real cure pass through `_step_review()`.
# ---------------------------------------------------------------------------

_supervisor = supervisor_factory(run_id="task032-cure-invalidates", cfg_defaults=False,
                                 status={"state": "running"},
                                 prd="# task 032 fixture PRD\n\nDo the thing.\n",
                                 max_approaches=3)


def _result(text: str) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = text
    r.duration_s = 5.0
    r.usage = {"input": 10, "output": 5, "totalTokens": 15}
    return r


def _events(root: Path, type_: str) -> list[dict]:
    log = root / "events.jsonl"
    lines = log.read_text().splitlines() if log.exists() else []
    return [ev for ev in (json.loads(x) for x in lines) if ev.get("type") == type_]


def test_the_emitted_event_lists_every_id_the_pass_inserted_or_reopened(tmp_path):
    root = tmp_path / "run"
    # Task 017 (PRD requirement A.3, #224): this fixture's own lane record
    # is already `validated` -- exactly trigger condition 2's own shape.
    # Disabled here so this pre-existing `approach.cure_pass` payload test
    # keeps driving the REAL cure pass it is testing, the same isolation
    # `tests/test_repeated_rejection_signature.py` already applies for
    # condition 3's own mechanism.
    sup = _supervisor(root, operator_input_needed_pause=False)
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file,
                      {"version": 1, "tasks": _lane_fixture_tasks()})

    finding = _blocking_curable_finding(
        "requirement E.3 (#167)", "the lanes moved and a doc went stale",
        invalidates=[RECORD_PATH, "docs/testing.md"],
        cured_when="the lane result and doc are both refreshed")
    findings.write_findings_json(sup.run.findings_json_file, [finding])

    async def _review_rejects(prompt, transcript, **kw):
        return _result(json.dumps({
            "verdict": "rejected",
            "reason": "one blocking finding, curable, invalidating two paths",
        }))

    sup.runner.run = _review_rejects  # type: ignore[method-assign]

    outcome = _bounded(sup._step_review())
    assert outcome == ("advance", "cure", "rejected_curable_pass_available")

    events = _events(root, "approach.cure_pass")
    assert len(events) == 1
    task_ids = events[0]["taskIds"]

    data = sup.run.read_tasks()
    tasks = {t["id"]: t for t in data["tasks"]}
    cure_ids = [tid for tid in task_ids if tid.startswith("cure-")]
    assert len(cure_ids) == 1
    cure_id = cure_ids[0]

    # the reopened verification/record pair, and the brand-new retake task
    # for the unrelated path, are all named in the event's own payload.
    assert "057" in task_ids
    assert "058" in task_ids
    retake_ids = [tid for tid in task_ids
                 if tid not in (cure_id, "057", "058")]
    assert len(retake_ids) == 1
    assert "docs/testing.md" in tasks[retake_ids[0]]["successCriteria"]

    assert tasks["057"]["status"] == "pending"
    assert tasks["058"]["status"] == "pending"
    assert cure_id in tasks["057"]["dependsOn"]
    assert tasks["058"]["dependsOn"] == ["057"]


# ---------------------------------------------------------------------------
# Requirement B.2 (task 006, #221): at the point of re-open, the workspace
# HEAD the cure pass started at is persisted per re-opened RECORD task (never
# per verification/retake task) into `status.json`'s `preCureHeads` map, in
# the exact `{"<taskId>": "<sha>"|null}` shape `approachStartHeads` already
# uses, and the same sha is emitted on `PRE_CURE_HEAD_RECORDED_EVENT`. Nothing
# reads the map back yet -- requirement B.4 (task 008) is the consumer.
# ---------------------------------------------------------------------------


def test_the_reopen_persists_and_emits_the_pre_cure_head(tmp_path):
    root = tmp_path / "run"
    run = _make_run(root, _lane_fixture_tasks())

    finding = _blocking_curable_finding(
        "the shipped sha's lanes moved", "a later commit landed after the record",
        invalidates=[RECORD_PATH])
    inserted = insert_cure_tasks(run, 1, [finding], pre_cure_head="deadbeef01")
    cure_id = inserted[0]

    # persisted, keyed by the re-opened RECORD task's own id (058) -- never
    # the verification task (057), which is not this requirement's subject.
    status = run.read_status()
    assert status.get("preCureHeads") == {"058": "deadbeef01"}

    events = _events(root, PRE_CURE_HEAD_RECORDED_EVENT)
    assert len(events) == 1
    assert events[0]["taskId"] == "058"
    assert events[0]["sha"] == "deadbeef01"
    assert events[0]["cureTaskId"] == cure_id
    # the fixture assertion the requirement names: the event's own sha
    # matches the persisted map entry for the same task id.
    assert events[0]["sha"] == status["preCureHeads"][events[0]["taskId"]]


def test_a_second_reopen_of_the_same_record_overwrites_rather_than_accumulates(tmp_path):
    root = tmp_path / "run"
    run = _make_run(root, _lane_fixture_tasks())

    finding = _blocking_curable_finding(
        "the shipped sha's lanes moved", "a later commit landed after the record",
        invalidates=[RECORD_PATH])
    insert_cure_tasks(run, 1, [finding], pre_cure_head="deadbeef01")
    insert_cure_tasks(run, 2, [finding], pre_cure_head="deadbeef02")

    status = run.read_status()
    # one live baseline per record at a time -- the newer pass's own sha.
    assert status.get("preCureHeads") == {"058": "deadbeef02"}
    events = _events(root, PRE_CURE_HEAD_RECORDED_EVENT)
    assert [e["sha"] for e in events] == ["deadbeef01", "deadbeef02"]


def test_no_pre_cure_head_given_persists_null_same_as_approach_start_heads(tmp_path):
    root = tmp_path / "run"
    run = _make_run(root, _lane_fixture_tasks())

    finding = _blocking_curable_finding(
        "the shipped sha's lanes moved", "a later commit landed after the record",
        invalidates=[RECORD_PATH])
    insert_cure_tasks(run, 1, [finding])   # no pre_cure_head kwarg at all

    status = run.read_status()
    assert status.get("preCureHeads") == {"058": None}


# ---------------------------------------------------------------------------
# The literal probe: re-open a record through a real `LoopSupervisor`
# cure pass, then restart the supervisor in a GENUINELY FRESH OS PROCESS
# (`tests/_pre_cure_head_fresh_process_episode.py`, no python object, module
# cache or event loop shared with this test's own process) over the SAME
# run root/workspace, and read the persisted sha back off `status.json`
# unchanged -- the same fresh-process shape
# `tests/test_approach_start_head_persistence.py` already proves for
# `approachStartHeads`.
# ---------------------------------------------------------------------------


def test_a_fresh_os_process_reads_the_persisted_pre_cure_head_back_unchanged(tmp_path):
    import subprocess
    import sys

    workspace = tmp_path / "workspace"
    root = tmp_path / "run"
    workspace.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"],
                   cwd=workspace, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=workspace, check=True)
    (workspace / "seed.txt").write_text("seed")
    subprocess.run(["git", "add", "-A"], cwd=workspace, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=workspace, check=True)
    seed_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=workspace,
                              check=True, capture_output=True,
                              text=True).stdout.strip()

    helper = Path(__file__).parent.parent.parent / "_pre_cure_head_fresh_process_episode.py"
    assert helper.exists()

    episode1 = subprocess.run(
        [sys.executable, str(helper), "1", str(root), str(workspace), seed_sha],
        capture_output=True, text=True, timeout=60)
    assert episode1.returncode == 0, (
        f"episode 1 (its own fresh OS process) failed:\n"
        f"stdout:\n{episode1.stdout}\nstderr:\n{episode1.stderr}")

    episode2 = subprocess.run(
        [sys.executable, str(helper), "2", str(root), str(workspace), seed_sha],
        capture_output=True, text=True, timeout=60)
    assert episode2.returncode == 0, (
        f"episode 2 (a SECOND, independently spawned fresh OS process, no "
        f"python state shared with episode 1's process or this test's own) "
        f"failed:\nstdout:\n{episode2.stdout}\nstderr:\n{episode2.stderr}")

    status = json.loads((root / "status.json").read_text())
    assert status.get("preCureHeads") == {"058": seed_sha}


# ---------------------------------------------------------------------------
# Requirement B.4 (task 008, #221): `state.records_pending_reconciliation`,
# the pure-read half of the completion-path hook -- which re-opened records
# a given cure task's own reopen(s) are still eligible to be reconciled
# against, right now.
# ---------------------------------------------------------------------------


def test_records_pending_reconciliation_returns_the_reopened_record(tmp_path):
    root = tmp_path / "run"
    run = _make_run(root, _lane_fixture_tasks())

    finding = _blocking_curable_finding(
        "the shipped sha's lanes moved", "a later commit landed after the record",
        invalidates=[RECORD_PATH])
    inserted = insert_cure_tasks(run, 1, [finding], pre_cure_head="deadbeef01")
    cure_id = inserted[0]

    # the real call site (`_apply_reported_task_status`, and the verify
    # loop's own write) reaches this predicate only AFTER the cure task's own
    # terminal status is already on disk -- the fixture says so too, because
    # a cure task still open owns a diff the tree does not hold yet.
    _set_status(run, cure_id, "completed")

    candidates = records_pending_reconciliation(run, cure_id)
    assert len(candidates) == 1
    assert candidates[0]["recordId"] == "058"
    assert candidates[0]["sha"] == "deadbeef01"
    assert RECORD_PATH in candidates[0]["successCriteria"]
    assert candidates[0]["cureTaskIds"] == [cure_id]


def test_records_pending_reconciliation_is_empty_while_the_cure_itself_is_open(tmp_path):
    root = tmp_path / "run"
    run = _make_run(root, _lane_fixture_tasks())

    finding = _blocking_curable_finding(
        "the shipped sha's lanes moved", "a later commit landed after the record",
        invalidates=[RECORD_PATH])
    cure_id = insert_cure_tasks(run, 1, [finding], pre_cure_head="deadbeef01")[0]

    # nothing has landed yet: the cure task is `pending`, so its own diff is
    # not in the tree and the record it re-opened is not reconcilable.
    assert records_pending_reconciliation(run, cure_id) == []


def test_records_pending_reconciliation_waits_for_a_sibling_cure_on_the_same_record(tmp_path):
    root = tmp_path / "run"
    run = _make_run(root, _lane_fixture_tasks())

    # ONE cure pass, two blocking curable findings, both invalidating the
    # SAME record path -- two cure tasks, one shared pre-cure baseline
    # (`pre_cure_head` is read once per pass), so the record's re-open is
    # owned by both of them at once.
    findings_two = [
        _blocking_curable_finding("lanes moved", "a later commit landed",
                                  invalidates=[RECORD_PATH]),
        _blocking_curable_finding("the record cites a stale sha",
                                  "the same record, a second finding",
                                  invalidates=[RECORD_PATH]),
    ]
    inserted = insert_cure_tasks(run, 1, findings_two,
                                pre_cure_head="deadbeef01")
    cure_ids = [tid for tid in inserted if tid.startswith("cure-")]
    assert len(cure_ids) == 2
    first, second = cure_ids
    # one baseline, both reopens named it, so neither event is stale.
    assert run.read_status().get("preCureHeads") == {"058": "deadbeef01"}
    shas = [e["sha"] for e in _events(root, PRE_CURE_HEAD_RECORDED_EVENT)]
    assert shas == ["deadbeef01", "deadbeef01"]

    # the first owner lands: the record is still owned by the second, whose
    # diff is not in the tree yet, so NOTHING is reconcilable for either id.
    _set_status(run, first, "completed")
    assert records_pending_reconciliation(run, first) == []
    assert records_pending_reconciliation(run, second) == []

    # the last owner lands: now both owners are terminal, the record is
    # eligible exactly once, and it names BOTH owners.
    _set_status(run, second, "validated")
    candidates = records_pending_reconciliation(run, second)
    assert len(candidates) == 1
    assert candidates[0]["recordId"] == "058"
    assert candidates[0]["cureTaskIds"] == [first, second]
    # asked about the earlier owner it is the same one entry -- whichever
    # owner's completion arrives last drives the identical decision.
    assert records_pending_reconciliation(run, first) == candidates


def test_records_pending_reconciliation_stays_empty_when_a_sibling_cure_dies(tmp_path):
    root = tmp_path / "run"
    run = _make_run(root, _lane_fixture_tasks())

    findings_two = [
        _blocking_curable_finding("lanes moved", "a later commit landed",
                                  invalidates=[RECORD_PATH]),
        _blocking_curable_finding("the record cites a stale sha",
                                  "the same record, a second finding",
                                  invalidates=[RECORD_PATH]),
    ]
    inserted = insert_cure_tasks(run, 1, findings_two,
                                pre_cure_head="deadbeef01")
    first, second = [tid for tid in inserted if tid.startswith("cure-")]

    _set_status(run, first, "completed")
    _set_status(run, second, "failed")     # this cure never lands at all
    # nothing proved the record's cited evidence survived the pass, so the
    # record is left open for a real re-take -- the same conservative
    # direction an uncomputable diff takes (PRD B rule 4).
    assert records_pending_reconciliation(run, first) == []
    assert records_pending_reconciliation(run, second) == []


def test_records_pending_reconciliation_is_empty_for_an_unrelated_cure_task(tmp_path):
    root = tmp_path / "run"
    run = _make_run(root, _lane_fixture_tasks())

    finding = _blocking_curable_finding(
        "the shipped sha's lanes moved", "a later commit landed after the record",
        invalidates=[RECORD_PATH])
    insert_cure_tasks(run, 1, [finding], pre_cure_head="deadbeef01")

    assert records_pending_reconciliation(run, "cure-99-99") == []


def test_records_pending_reconciliation_skips_a_stale_pre_cure_head(tmp_path):
    root = tmp_path / "run"
    run = _make_run(root, _lane_fixture_tasks())

    finding = _blocking_curable_finding(
        "the shipped sha's lanes moved", "a later commit landed after the record",
        invalidates=[RECORD_PATH])
    inserted1 = insert_cure_tasks(run, 1, [finding], pre_cure_head="deadbeef01")
    cure_id1 = inserted1[0]
    # a LATER cure pass re-opens the SAME record with a newer sha -- B.2's
    # own overwrite-not-accumulate rule means `preCureHeads["058"]` now
    # reads "deadbeef02", not the value `cure_id1`'s own event named.
    insert_cure_tasks(run, 2, [finding], pre_cure_head="deadbeef02")

    # the first cure has genuinely landed -- the ONLY thing holding its
    # record back is that its own baseline is no longer the live one.
    _set_status(run, cure_id1, "completed")
    assert records_pending_reconciliation(run, cure_id1) == []


def test_records_pending_reconciliation_skips_a_record_no_longer_pending(tmp_path):
    root = tmp_path / "run"
    run = _make_run(root, _lane_fixture_tasks())

    finding = _blocking_curable_finding(
        "the shipped sha's lanes moved", "a later commit landed after the record",
        invalidates=[RECORD_PATH])
    inserted = insert_cure_tasks(run, 1, [finding], pre_cure_head="deadbeef01")
    cure_id = inserted[0]

    _set_status(run, cure_id, "completed")
    # e.g. an operator ruling landed first, while the cure was in flight
    _set_status(run, "058", "completed")

    assert records_pending_reconciliation(run, cure_id) == []


# ---------------------------------------------------------------------------
# Requirement B.4 (task 008, #221): the completion-path hook itself --
# `LoopSupervisor._reconcile_pre_cure_heads`, driven from a REAL `_step_
# review()` cure pass against a REAL git workspace, then a real completion
# write (`_apply_reported_task_status`) for the cure task that reopened it.
# ---------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _init_git_workspace(workspace: Path) -> str:
    workspace.mkdir(parents=True, exist_ok=True)
    _git(workspace, "init", "-q")
    _git(workspace, "config", "user.email", "t@example.com")
    _git(workspace, "config", "user.name", "t")
    (workspace / "seed.txt").write_text("seed")
    _git(workspace, "add", "-A")
    _git(workspace, "commit", "-q", "-m", "seed")
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=workspace,
                          check=True, capture_output=True,
                          text=True).stdout.strip()


def _commit_file(workspace: Path, relpath: str, content: str, message: str) -> str:
    path = workspace / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    _git(workspace, "add", "-A")
    _git(workspace, "commit", "-q", "-m", message)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=workspace,
                          check=True, capture_output=True,
                          text=True).stdout.strip()


def _cure_pass_over_a_real_workspace(root: Path, workspace: Path,
                                     record_status: str = "completed",
                                     record_path: str = RECORD_PATH):
    """A supervisor with tasks 057/058 already re-opened `pending` by a
    real `_step_review()` cure pass over a finding naming `record_path`,
    against `workspace` (a real git repo) -- returns `(sup, cure_id,
    seed_sha)`. `record_status` (cure-01-05, requirement B.3/B.4, F05) is
    the record's OWN status before this reopen -- default `"completed"`
    unchanged from every call site predating this task; a caller wanting
    `failed`/`skipped`/`superseded` passes it explicitly. `record_path`
    (cure-01-06, PRD B rulings 3/4 and B.4, task 008, F06) defaults to the
    module's own ASCII `RECORD_PATH`, unchanged for every pre-existing call
    site; a caller probing the Unicode-path defect passes a path git itself
    would display-quote. The two are independent -- a caller may vary
    either, or both, without affecting the other's default.
    """
    seed_sha = _init_git_workspace(workspace)
    # Task 017 (PRD requirement A.3, #224): this module's own fixture
    # tasks (`_lane_fixture_tasks`) reopen an already-`validated`
    # verify/record pair -- exactly trigger condition 2's own shape.
    # Disabled here so this pre-existing reconciliation-mechanics
    # module keeps driving the REAL cure pass it is testing, the
    # same isolation `tests/test_repeated_rejection_signature.py`
    # already applies for condition 3's own mechanism.
    sup = _supervisor(root, workspace=workspace,
                      operator_input_needed_pause=False)
    sup._approach = 1
    tasks = _lane_fixture_tasks(record_status=record_status)
    tasks[1]["successCriteria"] = (
        f"One commit adds {record_path} naming the shipped sha.")
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": tasks})
    finding = _blocking_curable_finding(
        "the shipped sha's lanes moved", "a later commit landed after the record",
        invalidates=[record_path],
        cured_when="the record is refreshed against the moved lanes")
    findings.write_findings_json(sup.run.findings_json_file, [finding])

    async def _review_rejects(prompt, transcript, **kw):
        return _result(json.dumps({
            "verdict": "rejected",
            "reason": "one blocking finding, curable, invalidating the record",
        }))

    sup.runner.run = _review_rejects  # type: ignore[method-assign]
    outcome = _bounded(sup._step_review())
    assert outcome == ("advance", "cure", "rejected_curable_pass_available")

    data = sup.run.read_tasks()
    cure_ids = [t["id"] for t in data["tasks"] if t["id"].startswith("cure-")]
    assert len(cure_ids) == 1
    cure_id = cure_ids[0]
    tasks = {t["id"]: t for t in data["tasks"]}
    assert tasks["057"]["status"] == "pending"
    assert tasks["058"]["status"] == "pending"
    assert sup.run.read_status().get("preCureHeads") == {"058": seed_sha}
    return sup, cure_id, seed_sha


def test_a_cure_diff_that_misses_the_cited_path_un_reopens_the_record(tmp_path):
    """Cure-01-05 (PRD requirement B.3/B.4, F05, #221) rewrites this node IN
    PLACE (zero fast-tier headroom -- one collected item, same as before
    this task) to loop over ALL SIX prior terminal statuses a record could
    genuinely have held before the reopen -- `completed` (this test's own
    original subject), `validated`, `failed`, `skipped`, `superseded` and
    (task 001, F04) `petitioned` -- instead of adding five siblings.
    `validated` is in the list for this NON-VIGILANT run deliberately: it
    is F05's own probe, and the reason the un-reopen edge is declared for
    both variants rather than split across the vigilant delta. A record's
    status is data on disk, so the flag in force at reconciliation time is
    no evidence about what it held at reopen time; before this task the
    restore asked a non-vigilant table for `pending -> validated`, was
    refused, and left the record `pending` with no `task.un_reopened`
    event and no notification, while a `failed`/`skipped`/`superseded`
    record was silently PROMOTED to `completed`. Each iteration also
    asserts the persisted provenance the production hook reads instead of
    guessing -- `preCureStatuses` and the reopen event's own `priorStatus`
    -- and the notification's own text, which now names the status each
    record was restored TO; the tail of the node covers the one shape that
    carries no persisted prior status at all, where the hook leaves the
    record `pending` rather than inventing one.
    """
    for record_status in ("completed", "validated", "failed", "skipped",
                          "superseded", "petitioned"):
        root = tmp_path / f"run-{record_status}"
        workspace = tmp_path / f"workspace-{record_status}"
        sup, cure_id, seed_sha = _cure_pass_over_a_real_workspace(
            root, workspace, record_status=record_status)

        # the cure lands, but its commit touches an UNRELATED file --
        # never `RECORD_PATH` itself.
        new_head = _commit_file(workspace, "src/unrelated.py", "pass\n",
                                "the cure, touching nothing 058 cites")
        assert new_head != seed_sha

        # the persisted baseline names this record's own ACTUAL prior
        # status -- never inferred -- both in `status.json` and on the
        # reopen's own event, the two places the reconciliation reads it
        # back from (`records_pending_reconciliation`'s `priorStatus`).
        assert sup.run.read_status().get("preCureStatuses") == {
            "058": record_status}
        assert [ev["priorStatus"] for ev
                in _events(root, PRE_CURE_HEAD_RECORDED_EVENT)] == [
                    record_status]

        # Cure-01-05-2 (F05's own worker-reported gap, requirement B.3/
        # B.4): the un-reopen edge out of `pending` is no longer available
        # through this ordinary report channel at all -- only the engine's
        # own `source="cure-reconciliation"` restore may take it -- so this
        # fixture now advances the cure task to `in-progress` first, the
        # same status a real harness assignment would have already put it
        # in before a worker's own completion report lands.
        _set_status(sup.run, cure_id, "in-progress")

        restored = []
        sup.notifier = restored.append
        errors = sup._apply_reported_task_status(
            {"task_id": cure_id, "task_status": "completed"})
        assert errors == []

        data = sup.run.read_tasks()
        tasks = {t["id"]: t for t in data["tasks"]}
        # 058 (the record) is walked back to its GENUINE PRE-REOPEN
        # terminal status -- never coerced to `completed` when the real
        # answer is `failed`/`skipped`/`superseded`.
        assert tasks["058"]["status"] == record_status
        # 057 (a verification step, not a record) is deliberately left
        # alone -- requirement B does not re-route the verification-step
        # re-open, only the record's (PRD B rule 1: "the two direct writes
        # ... stay as they are").
        assert tasks["057"]["status"] == "pending"

        reopened = _events(root, "task.un_reopened")
        assert len(reopened) == 1
        assert reopened[0]["taskId"] == "058"
        assert reopened[0]["previous"] == "pending"
        assert reopened[0]["status"] == record_status
        assert reopened[0]["source"] == "cure-reconciliation"

        assert len(restored) == 1
        assert "058" in restored[0]
        # the notification names the status it was restored TO -- a message
        # that said only "its pre-reopen terminal status" would read the
        # same way for a promotion as for a genuine restore.
        assert f"restored to {record_status}" in restored[0]

    # ... and with no persisted prior status to read at all (the one shape
    # a pre-cure-01-05 event stream leaves behind), the hook has no variant
    # guess left to fall back on and leaves the record alone: requirement B
    # rule 4's own direction, never a `completed`/`validated` invented from
    # `cfg.vigilant`.
    root = tmp_path / "run-no-prior-status"
    workspace = tmp_path / "workspace-no-prior-status"
    sup, cure_id, seed_sha = _cure_pass_over_a_real_workspace(
        root, workspace, record_status="completed")
    _commit_file(workspace, "src/unrelated.py", "pass\n",
                 "the cure, touching nothing 058 cites")
    sup.run.update_status(preCureStatuses={})
    log = root / "events.jsonl"
    stripped = []
    for line in log.read_text().splitlines():
        ev = json.loads(line)
        ev.pop("priorStatus", None)
        stripped.append(json.dumps(ev))
    log.write_text("\n".join(stripped) + "\n")

    # Cure-01-05-2 (requirement B.3/B.4, F05): same reason as above.
    _set_status(sup.run, cure_id, "in-progress")

    restored = []
    sup.notifier = restored.append
    assert sup._apply_reported_task_status(
        {"task_id": cure_id, "task_status": "completed"}) == []
    tasks = {t["id"]: t for t in sup.run.read_tasks()["tasks"]}
    assert tasks["058"]["status"] == "pending"
    assert _events(root, "task.un_reopened") == []
    assert restored == []


def test_a_cure_diff_that_touches_the_cited_path_leaves_the_record_pending(tmp_path):
    """Cure-01-06 (PRD B rulings 3/4 and B.4, task 008, F06) rewrites this
    node IN PLACE (zero fast-tier headroom -- one collected item, same as
    before this task) to loop over an ASCII cited path (this test's own
    original subject) and a Unicode one git's own `--name-only`
    display-quotes (`\"docs/r\\303\\251sultats.md\"` for
    `docs/r\u00e9sultats.md`) instead of adding a sibling test. Before this
    task `_workspace_diff_paths` read that quoted rendering, which never
    appears as a substring of the record's own unquoted `successCriteria`
    text, so a cure that actually committed the cited Unicode path still
    looked "untouched" here and un-reopened the record over evidence that
    had in fact moved; the fix reads `-z`, NUL-delimited output instead, so
    the reported path matches the criteria's own text again and both
    iterations land on the same `pending` outcome.
    """
    for label, record_path in (("ascii", RECORD_PATH),
                               ("unicode", "docs/r\u00e9sultats.md")):
        root = tmp_path / f"run-{label}"
        workspace = tmp_path / f"workspace-{label}"
        sup, cure_id, seed_sha = _cure_pass_over_a_real_workspace(
            root, workspace, record_path=record_path)

        # the cure's own commit DOES touch the record's cited path this time.
        new_head = _commit_file(workspace, record_path, "lanes: all green\n",
                                "the cure, landing exactly on 058's cited path")
        assert new_head != seed_sha

        # Cure-01-05-2 (requirement B.3/B.4, F05): same reason as above --
        # the un-reopen edge is no longer reportable out of `pending`.
        _set_status(sup.run, cure_id, "in-progress")

        restored = []
        sup.notifier = restored.append
        errors = sup._apply_reported_task_status(
            {"task_id": cure_id, "task_status": "completed"})
        assert errors == []

        data = sup.run.read_tasks()
        tasks = {t["id"]: t for t in data["tasks"]}
        assert tasks["058"]["status"] == "pending"

        assert _events(root, "task.un_reopened") == []
        assert restored == []


def test_a_diff_that_cannot_be_computed_leaves_the_record_pending(tmp_path):
    root = tmp_path / "run"
    workspace = tmp_path / "workspace"
    sup, cure_id, seed_sha = _cure_pass_over_a_real_workspace(root, workspace)

    _commit_file(workspace, "src/unrelated.py", "pass\n",
                "the cure, touching nothing 058 cites")
    # sabotage the workspace's own git metadata -- "a diff that cannot be
    # computed at all" must never be silently read as an empty one (PRD B
    # rule 4: "when in doubt, leave the record open").
    shutil.rmtree(workspace / ".git")

    # Cure-01-05-2 (requirement B.3/B.4, F05): same reason as above -- the
    # un-reopen edge is no longer reportable out of `pending`.
    _set_status(sup.run, cure_id, "in-progress")

    restored = []
    sup.notifier = restored.append
    errors = sup._apply_reported_task_status(
        {"task_id": cure_id, "task_status": "completed"})
    assert errors == []

    data = sup.run.read_tasks()
    tasks = {t["id"]: t for t in data["tasks"]}
    assert tasks["058"]["status"] == "pending"
    assert _events(root, "task.un_reopened") == []
    assert restored == []


# ---------------------------------------------------------------------------
# Cure-01-01 (PRD requirement B.2/B.5, DoD 2, #280): a `sweep: True` task
# re-opened by a cure pass is NEVER restored by this reconciliation, no
# matter what paths the cure's own diff touches -- unlike an ordinary
# record, whose criteria name a path a cure might genuinely leave
# untouched, a sweep's own criteria name an observable (a tier/CI-lane
# run), so this reconciliation's own diff-vs-criteria check could never
# tell a cure that re-ran the sweep from one that only touched a test.
# ---------------------------------------------------------------------------


def _sweep_cure_pass_over_a_real_workspace(root: Path, workspace: Path, *,
                                           invalidates_own_path: bool,
                                           sweep_status: str = "validated"):
    """Like `_cure_pass_over_a_real_workspace`, but the plan carries a
    `sweep: True` task instead of an ordinary record. `invalidates_own_
    path=False` re-opens it ONLY through B.2's own sweep step (an empty
    `invalidates`); `invalidates_own_path=True` gives it the lane-record
    shape (criteria naming `RECORD_PATH`, depending on a verification
    task) and a finding whose `invalidates` names that same path, so it is
    re-opened through the `invalidates` walk instead -- the SAME two
    triggers `tests/test_cure_sweep_reopen.py` groups (i) and (iii) pin at
    the `insert_cure_tasks` level, driven here through a REAL cure pass and
    a REAL git diff instead. Returns `(sup, cure_id, seed_sha, sweep_id)`.
    """
    seed_sha = _init_git_workspace(workspace)
    sup = _supervisor(root, workspace=workspace,
                      operator_input_needed_pause=False)
    sup._approach = 1
    if invalidates_own_path:
        tasks = [
            _task("057", status="validated", criteria="verify every lane"),
            _task("058", status=sweep_status, depends=["057"],
                  criteria=f"One commit adds {RECORD_PATH} naming the shipped sha."),
        ]
        tasks[1]["sweep"] = True
        sweep_id = "058"
        invalidates_paths = [RECORD_PATH]
    else:
        tasks = [_task("sweep-task", status=sweep_status,
                       criteria="run the final tiers")]
        tasks[0]["sweep"] = True
        sweep_id = "sweep-task"
        invalidates_paths = []
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": tasks})
    finding = _blocking_curable_finding(
        "a materiality finding", "evidence absent from the sweep's own tree",
        invalidates=invalidates_paths,
        cured_when="the sweep's final tree carries the fix")
    findings.write_findings_json(sup.run.findings_json_file, [finding])

    async def _review_rejects(prompt, transcript, **kw):
        return _result(json.dumps({
            "verdict": "rejected",
            "reason": "one blocking finding, curable",
        }))

    sup.runner.run = _review_rejects  # type: ignore[method-assign]
    outcome = _bounded(sup._step_review())
    assert outcome == ("advance", "cure", "rejected_curable_pass_available")

    data = sup.run.read_tasks()
    cure_ids = [t["id"] for t in data["tasks"] if t["id"].startswith("cure-")]
    assert len(cure_ids) == 1
    cure_id = cure_ids[0]
    by_id = {t["id"]: t for t in data["tasks"]}
    assert by_id[sweep_id]["status"] == "pending"
    return sup, cure_id, seed_sha, sweep_id


def test_a_sweep_reopened_with_empty_invalidates_stays_pending_after_a_test_only_cure(tmp_path):
    """The finding's own named example (B.2's own sweep step, triggered by
    an empty `invalidates`): a cure commit touching ONLY a test file never
    appears in a sweep's own `successCriteria` ("run the final tiers"
    names no file at all), so the diff-vs-criteria check that restores an
    ordinary record can never read this as "touched" -- and must not
    restore the sweep anyway, by the rule itself, not by that accident.
    """
    root = tmp_path / "run"
    workspace = tmp_path / "workspace"
    sup, cure_id, seed_sha, sweep_id = _sweep_cure_pass_over_a_real_workspace(
        root, workspace, invalidates_own_path=False)

    new_head = _commit_file(workspace, "tests/test_y.py", "def test_x(): pass\n",
                            "the cure, touching only a test file")
    assert new_head != seed_sha

    _set_status(sup.run, cure_id, "in-progress")
    restored = []
    sup.notifier = restored.append
    errors = sup._apply_reported_task_status(
        {"task_id": cure_id, "task_status": "completed"})
    assert errors == []

    data = sup.run.read_tasks()
    tasks = {t["id"]: t for t in data["tasks"]}
    assert tasks[sweep_id]["status"] == "pending"
    assert _events(root, "task.un_reopened") == []
    assert restored == []


def test_a_sweep_reopened_through_invalidates_naming_its_own_path_stays_pending(tmp_path):
    """The finding's second named shape: the sweep IS the plan's own
    lane-evidence record and the `invalidates` walk re-opened it directly
    -- still never restored, even though an ORDINARY record in this exact
    shape (see `test_a_cure_diff_that_misses_the_cited_path_un_reopens_
    the_record` above) would be.
    """
    root = tmp_path / "run"
    workspace = tmp_path / "workspace"
    sup, cure_id, seed_sha, sweep_id = _sweep_cure_pass_over_a_real_workspace(
        root, workspace, invalidates_own_path=True)

    new_head = _commit_file(workspace, "tests/test_y.py", "def test_x(): pass\n",
                            "the cure, touching only a test file")
    assert new_head != seed_sha

    _set_status(sup.run, cure_id, "in-progress")
    restored = []
    sup.notifier = restored.append
    errors = sup._apply_reported_task_status(
        {"task_id": cure_id, "task_status": "completed"})
    assert errors == []

    data = sup.run.read_tasks()
    tasks = {t["id"]: t for t in data["tasks"]}
    assert tasks[sweep_id]["status"] == "pending"
    assert _events(root, "task.un_reopened") == []
    assert restored == []


def test_a_sweep_still_stays_pending_even_when_the_cure_lands_no_commit_at_all(tmp_path):
    """A case the finding did not list: an entirely EMPTY diff (the cure
    task lands no commit of its own; `base_sha == head_sha`) is the one
    shape that WOULD restore an ordinary record outright -- `git diff
    --name-only X X` answers `[]`, which touches none of the record's
    cited paths by definition. A sweep must stay `pending` even here,
    which is the literal meaning of this task's own successCriteria
    phrase "whatever paths the cure diff touches" (including the empty
    set) -- the sweep's own re-run is the deliverable the engine owes, not
    merely "a diff that happens to graze a file named in its criteria".
    """
    root = tmp_path / "run"
    workspace = tmp_path / "workspace"
    sup, cure_id, seed_sha, sweep_id = _sweep_cure_pass_over_a_real_workspace(
        root, workspace, invalidates_own_path=False)

    # the cure task lands no commit of its own -- HEAD never moves.
    assert sup._workspace_head_sha() == seed_sha

    _set_status(sup.run, cure_id, "in-progress")
    restored = []
    sup.notifier = restored.append
    errors = sup._apply_reported_task_status(
        {"task_id": cure_id, "task_status": "completed"})
    assert errors == []

    data = sup.run.read_tasks()
    tasks = {t["id"]: t for t in data["tasks"]}
    assert tasks[sweep_id]["status"] == "pending"
    assert _events(root, "task.un_reopened") == []
    assert restored == []


def test_records_pending_reconciliation_excludes_a_sweep_task_outright(tmp_path):
    """A case the finding did not list: the pure read half, direct against
    `records_pending_reconciliation`, with the identical fixture shape
    `test_records_pending_reconciliation_returns_the_reopened_record`
    above uses for an ORDINARY record (which that sibling test asserts
    non-empty) -- the only difference is `sweep: True` on the record task.
    Proves the exclusion is unconditional on anything about the diff or
    the ownership bookkeeping (both of which are identical to the ordinary
    case here, and both of which this function checks AFTER the sweep
    filter) -- it is excluded before any of that is even consulted.
    """
    root = tmp_path / "run"
    tasks = _lane_fixture_tasks()
    tasks[1]["sweep"] = True
    run = _make_run(root, tasks)

    finding = _blocking_curable_finding(
        "the shipped sha's lanes moved", "a later commit landed after the record",
        invalidates=[RECORD_PATH])
    inserted = insert_cure_tasks(run, 1, [finding], pre_cure_head="deadbeef01")
    cure_id = inserted[0]

    _set_status(run, cure_id, "completed")

    assert records_pending_reconciliation(run, cure_id) == []



# ---------------------------------------------------------------------------
# Requirement B.4 (task 008, #221), the overlapping-owner case: ONE cure
# pass whose two blocking curable findings both invalidate the SAME record
# path inserts TWO cure tasks against one shared pre-cure baseline. The
# record's re-open is owned by both, so whichever owner lands LAST is the one
# that decides it, over a diff spanning every owner's commits -- an earlier
# owner whose own commit missed the cited path can never restore a record a
# later owner is about to change that path in.
# ---------------------------------------------------------------------------


def _two_cure_pass_over_a_real_workspace(root: Path, workspace: Path):
    """Like `_cure_pass_over_a_real_workspace`, but the review rejects over
    TWO blocking curable findings that both name `RECORD_PATH` -- returns
    `(sup, [first_cure_id, second_cure_id], seed_sha)`.
    """
    seed_sha = _init_git_workspace(workspace)
    # Task 017 (PRD requirement A.3, #224): this module's own fixture
    # tasks (`_lane_fixture_tasks`) reopen an already-`validated`
    # verify/record pair -- exactly trigger condition 2's own shape.
    # Disabled here so this pre-existing reconciliation-mechanics
    # module keeps driving the REAL cure pass it is testing, the
    # same isolation `tests/test_repeated_rejection_signature.py`
    # already applies for condition 3's own mechanism.
    sup = _supervisor(root, workspace=workspace,
                      operator_input_needed_pause=False)
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file,
                      {"version": 1, "tasks": _lane_fixture_tasks()})
    findings.write_findings_json(sup.run.findings_json_file, [
        _blocking_curable_finding(
            "the shipped sha's lanes moved",
            "a later commit landed after the record",
            invalidates=[RECORD_PATH],
            cured_when="the record is refreshed against the moved lanes"),
        _blocking_curable_finding(
            "the record cites a stale sha",
            "the same record, a second blocking finding",
            invalidates=[RECORD_PATH],
            cured_when="the record's cited sha is refreshed"),
    ])

    async def _review_rejects(prompt, transcript, **kw):
        return _result(json.dumps({
            "verdict": "rejected",
            "reason": "two blocking curable findings, both invalidating the record",
        }))

    sup.runner.run = _review_rejects  # type: ignore[method-assign]
    outcome = _bounded(sup._step_review())
    assert outcome == ("advance", "cure", "rejected_curable_pass_available")

    data = sup.run.read_tasks()
    cure_ids = [t["id"] for t in data["tasks"] if t["id"].startswith("cure-")]
    assert len(cure_ids) == 2, cure_ids
    tasks = {t["id"]: t for t in data["tasks"]}
    assert tasks["058"]["status"] == "pending"
    # one pass, one `_workspace_head_sha()` read, so one live baseline that
    # BOTH reopens named -- neither owner's event is stale.
    assert sup.run.read_status().get("preCureHeads") == {"058": seed_sha}
    reopen_events = _events(root, PRE_CURE_HEAD_RECORDED_EVENT)
    assert [ev["sha"] for ev in reopen_events] == [seed_sha, seed_sha]
    assert [ev["cureTaskId"] for ev in reopen_events] == cure_ids
    return sup, cure_ids, seed_sha


def test_a_later_owner_touching_the_cited_path_keeps_the_record_pending(tmp_path):
    root = tmp_path / "run"
    workspace = tmp_path / "workspace"
    sup, cure_ids, seed_sha = _two_cure_pass_over_a_real_workspace(root, workspace)
    first, second = cure_ids

    # the FIRST owner lands, touching nothing 058 cites.
    _commit_file(workspace, "src/unrelated.py", "pass\n",
                 "the first cure, touching nothing 058 cites")
    # Cure-01-05-2 (requirement B.3/B.4, F05): the un-reopen edge is no
    # longer reportable out of `pending` through this channel; advance
    # each owner to `in-progress` first, as a real harness assignment
    # already would have.
    _set_status(sup.run, first, "in-progress")
    restored = []
    sup.notifier = restored.append
    assert sup._apply_reported_task_status(
        {"task_id": first, "task_status": "completed"}) == []

    # 058 is NOT restored here: its re-open is still owned by `second`,
    # whose diff is not in the tree yet.
    tasks = {t["id"]: t for t in sup.run.read_tasks()["tasks"]}
    assert tasks["058"]["status"] == "pending"
    assert _events(root, "task.un_reopened") == []
    assert restored == []

    # the SECOND owner lands on exactly the record's cited path.
    _commit_file(workspace, RECORD_PATH, "lanes: all green\n",
                 "the second cure, landing on 058's cited path")
    _set_status(sup.run, second, "in-progress")
    assert sup._apply_reported_task_status(
        {"task_id": second, "task_status": "completed"}) == []

    tasks = {t["id"]: t for t in sup.run.read_tasks()["tasks"]}
    assert tasks["058"]["status"] == "pending"
    assert _events(root, "task.un_reopened") == []
    assert restored == []


def test_both_owners_missing_the_cited_path_un_reopens_once_on_the_last(tmp_path):
    root = tmp_path / "run"
    workspace = tmp_path / "workspace"
    sup, cure_ids, seed_sha = _two_cure_pass_over_a_real_workspace(root, workspace)
    first, second = cure_ids

    _commit_file(workspace, "src/unrelated.py", "pass\n",
                 "the first cure, touching nothing 058 cites")
    # Cure-01-05-2 (requirement B.3/B.4, F05): same reason as above.
    _set_status(sup.run, first, "in-progress")
    restored = []
    sup.notifier = restored.append
    assert sup._apply_reported_task_status(
        {"task_id": first, "task_status": "completed"}) == []
    tasks = {t["id"]: t for t in sup.run.read_tasks()["tasks"]}
    assert tasks["058"]["status"] == "pending"      # still owned by `second`

    _commit_file(workspace, "docs/unrelated.md", "prose\n",
                 "the second cure, also touching nothing 058 cites")
    _set_status(sup.run, second, "in-progress")
    assert sup._apply_reported_task_status(
        {"task_id": second, "task_status": "completed"}) == []

    tasks = {t["id"]: t for t in sup.run.read_tasks()["tasks"]}
    assert tasks["058"]["status"] == "completed"    # its pre-reopen status
    assert tasks["057"]["status"] == "pending"      # never B's subject

    reopened = _events(root, "task.un_reopened")
    assert len(reopened) == 1                      # once, on the LAST owner
    assert reopened[0]["taskId"] == "058"
    assert reopened[0]["status"] == "completed"
    assert reopened[0]["source"] == "cure-reconciliation"
    assert first in reopened[0]["reason"] and second in reopened[0]["reason"]

    assert len(restored) == 1
    assert "058" in restored[0]


def test_under_the_vigilant_variant_the_record_is_restored_to_its_actual_status(tmp_path):
    """Task 004 (F03): names the surviving cover the retiring commit
    `e01743ded92b9c22e87b5a3692bb31b70245958d` itself did not -- this node
    supersedes `test_under_the_vigilant_variant_the_record_is_restored_to_validated`,
    retired by that commit. Cure-01-05 (PRD requirement B.3/B.4, F05, #221)
    rewrites this node IN
    PLACE (zero fast-tier headroom -- one collected item, same as before
    this task) to loop over ALL SIX prior terminal statuses a record could
    genuinely have held before the reopen -- `validated` (this
    test's own original subject), plus `completed`, `failed`, `skipped`,
    `superseded` and (task 001, F04) `petitioned`, every one of them
    declared once in the BASE table and none of them in the vigilant
    delta, which carries no `pending` entry at all any more. `completed`
    is in the list for this VIGILANT run for the same reason `validated`
    is in the non-vigilant node's: the un-reopen's
    target is `candidate["priorStatus"]` -- persisted at reopen time
    (`state.insert_cure_tasks`'s `preCureStatuses` map) and read back
    through `state.records_pending_reconciliation`, asserted directly here
    too -- never a value inferred from `cfg.vigilant` after the fact, which
    would both PROMOTE a `failed`/`skipped`/`superseded` record to
    `validated` and ask for an edge the other variant's table refused.
    """
    for record_status in ("validated", "completed", "failed", "skipped",
                          "superseded", "petitioned"):
        root = tmp_path / f"run-{record_status}"
        workspace = tmp_path / f"workspace-{record_status}"
        seed_sha = _init_git_workspace(workspace)
        # Task 017 (PRD requirement A.3, #224): this module's own fixture
        # tasks (`_lane_fixture_tasks`) reopen an already-`validated`
        # verify/record pair -- exactly trigger condition 2's own shape.
        # Disabled here so this pre-existing reconciliation-mechanics
        # module keeps driving the REAL cure pass it is testing, the
        # same isolation `tests/test_repeated_rejection_signature.py`
        # already applies for condition 3's own mechanism.
        sup = _supervisor(root, workspace=workspace, vigilant=True,
                          operator_input_needed_pause=False)
        sup._approach = 1
        atomic_write_json(
            sup.run.tasks_file,
            {"version": 1,
             "tasks": _lane_fixture_tasks(record_status=record_status)})
        findings.write_findings_json(sup.run.findings_json_file, [
            _blocking_curable_finding(
                "the shipped sha's lanes moved",
                "a later commit landed after the record",
                invalidates=[RECORD_PATH],
                cured_when="the record is refreshed against the moved lanes")])

        async def _review_rejects(prompt, transcript, **kw):
            return _result(json.dumps({
                "verdict": "rejected",
                "reason": "one blocking finding, curable, invalidating the record",
            }))

        sup.runner.run = _review_rejects  # type: ignore[method-assign]
        assert _bounded(sup._step_review()) == (
            "advance", "cure", "rejected_curable_pass_available")
        cure_id = [t["id"] for t in sup.run.read_tasks()["tasks"]
                   if t["id"].startswith("cure-")][0]
        assert sup.run.read_status().get("preCureHeads") == {"058": seed_sha}
        assert sup.run.read_status().get("preCureStatuses") == {
            "058": record_status}

        _commit_file(workspace, "src/unrelated.py", "pass\n",
                     "the cure, touching nothing 058 cites")
        _set_status(sup.run, cure_id, "validated")
        candidates = records_pending_reconciliation(sup.run, cure_id)
        assert len(candidates) == 1
        assert candidates[0]["priorStatus"] == record_status
        # Cure-01-05-2 (requirement B.3/B.4, F05): reset to
        # `awaiting-validation`, never `pending` -- the un-reopen edge this
        # call is about to take (`pending -> validated`) is no longer
        # reportable through this channel at all, only through the
        # engine's own `source="cure-reconciliation"` restore;
        # `awaiting-validation -> validated` is the ordinary vigilant claim
        # edge (`in-progress -> validated` is not itself declared in the
        # vigilant delta), and re-driving it here still forces `target !=
        # current` so `_reconcile_pre_cure_heads` fires again.
        _set_status(sup.run, cure_id, "awaiting-validation")

        restored = []
        sup.notifier = restored.append
        assert sup._apply_reported_task_status(
            {"task_id": cure_id, "task_status": "validated"}) == []

        tasks = {t["id"]: t for t in sup.run.read_tasks()["tasks"]}
        assert tasks["058"]["status"] == record_status
        reopened = _events(root, "task.un_reopened")
        assert len(reopened) == 1
        assert reopened[0]["previous"] == "pending"
        assert reopened[0]["status"] == record_status
        assert reopened[0]["source"] == "cure-reconciliation"
        assert len(restored) == 1 and "058" in restored[0]
        assert f"restored to {record_status}" in restored[0]
