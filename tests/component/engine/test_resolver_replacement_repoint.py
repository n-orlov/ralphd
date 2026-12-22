"""v0.43 A.6 re-pointing: a replacement takes over its predecessor's dependents.

A resolver plan edit that inserts exactly one task superseding exactly one
`failed` or `petitioned` task, or a single steer `task-insert` of that shape,
is normalised before it is checked: every task whose `dependsOn` names the
superseded task points at the inserted one. The refusals (a claimed dependent,
a cycle, a later-phase edge) refuse the whole edit and leave `tasks.json`
byte-identical; a multi-successor resolver insert is never re-pointed, and the
lint names the dependents it leaves on the superseded task.

Every node drives `_run_resolver`, the steer tool broker or the live steer
iteration with fake hats: nothing sleeps.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from ralphd.engine import hat_tools, scheduler, state
from ralphd.engine.state import atomic_write_json
from tests.component.engine.test_resolver_actions import (
    _dispatch, _edit, _events, _insert, _repoint, _reply, _skip, _supervisor,
    _task, _tasks)
from tests.conftest import ScriptedRunner, attach_runner
from tests.covers import covers

pytestmark = covers("SPEC §4.6", reference=True)

REPOINTED = "task.dependents_repointed"


def _plan(donor_status: str, dependent_status: str = "pending",
          extra: list[dict] | None = None) -> list[dict]:
    """A dead donor 001, a dependent 002 that waits on it, a bystander 000."""
    donor = _task("001", donor_status)
    if donor_status == "failed":
        donor.update(failureKind="validation_exhausted", validationAttempts=3)
    return [_task("000", "validated"), donor,
            _task("002", dependent_status, title="dependent",
                  dependsOn=["001", "000"]), *(extra or [])]


def _drive(sup, *edits):
    attach_runner(sup, ScriptedRunner({"resolver": [_reply(e) for e in edits]}))
    return _dispatch(sup)


# -- the resolver: a single replacement is normalised ------------------------

@pytest.mark.parametrize("status,ops", [
    ("failed", lambda: [_insert()]),
    ("failed", lambda: [_insert(), _skip()]),
    ("petitioned", lambda: [_insert()]),
])
def test_a_single_resolver_replacement_takes_over_the_dependents(
        tmp_path, status, ops):
    sup = _supervisor(tmp_path, tasks=_plan(status))

    assert _drive(sup, _edit(*ops())) == "edited"

    by_id = _tasks(sup)
    assert by_id["002"]["dependsOn"] == ["000", "003"]
    assert by_id["002"]["status"] == "pending"
    assert by_id["003"]["supersedes"] == ["001"]
    [event] = _events(sup, REPOINTED)
    assert (event["successor"], event["superseded"], event["taskIds"]) == (
        "003", "001", ["002"])
    assert event["source"] == "resolver-replacement"
    # the edit is normalised once: the broker's per-insert path adds nothing
    updates = [e for e in _events(sup, "steer.tool_call")
               if e["op"] == "task-update"]
    assert len(updates) == 1
    [one] = [e for e in _events(sup, "task.dependency_repointed")]
    assert one["taskId"] == "002" and one["added"] == ["003"]


def test_an_edit_that_already_repoints_its_dependents_is_unchanged(tmp_path):
    sup = _supervisor(tmp_path, tasks=_plan("failed"))

    assert _drive(sup, _edit(_insert(), _repoint("002", ("003", "000")),
                             _skip())) == "edited"

    assert _tasks(sup)["002"]["dependsOn"] == ["003", "000"]
    assert _events(sup, REPOINTED) == []


def test_the_normalised_edit_is_what_the_amendment_backing_check_sees(
        tmp_path, monkeypatch):
    from ralphd.engine import resolver as resolver_mod
    seen: list[list[dict]] = []
    original = resolver_mod.amendment_backing

    def backing(edit, covering, tasks):
        seen.append(json.loads(json.dumps(edit["operations"])))
        return original(edit, covering, tasks)

    monkeypatch.setattr(resolver_mod, "amendment_backing", backing)
    sup = _supervisor(tmp_path, tasks=_plan("failed"))

    assert _drive(sup, _edit(_insert(), _skip())) == "edited"

    assert seen, "the amendment-backing check ran"
    for ops in seen:
        updates = [op for op in ops if op["op"] == "task-update"]
        assert [(u["taskId"], u["changes"]["dependsOn"]) for u in updates] == [
            ("002", ["000", "003"])]


REFUSED = {
    "claimed_in_progress": (
        lambda: _plan("failed", "in-progress"), [_insert()],
        "dependsOn refused: task '002' is 'in-progress'"),
    "claimed_validation_failed": (
        lambda: _plan("failed", "validation-failed"), [_insert()],
        "dependsOn refused: task '002' is 'validation-failed'"),
    "cycle": (
        lambda: _plan("failed"), [_insert(deps=("002",))],
        "task 002 is on a dependsOn cycle"),
    # the replacement itself waits on the task it supersedes: re-pointed like
    # any dependent, it would depend on itself.
    "self_cycle": (
        lambda: _plan("failed"), [_insert(deps=("001",))],
        "task 003 depends on itself"),
}


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_a_refused_repoint_refuses_the_whole_edit_and_changes_nothing(
        tmp_path, name):
    make, ops, needle = REFUSED[name]
    sup = _supervisor(tmp_path, tasks=make(), contract_retry_max=1)
    before = sup.run.tasks_file.read_bytes()
    prints = {t["id"]: t.get("criteriaFingerprint")
              for t in sup.run.read_tasks()["tasks"]}

    assert _drive(sup, _edit(*ops)) is None

    assert sup.run.tasks_file.read_bytes() == before
    assert {t["id"]: t.get("criteriaFingerprint")
            for t in sup.run.read_tasks()["tasks"]} == prints
    errors = "; ".join(e for v in _events(sup, "contract.violation")
                       for e in v["errors"])
    assert needle in errors, errors
    assert _events(sup, REPOINTED) == []


def test_a_repoint_onto_a_later_phase_refuses_the_whole_edit(tmp_path):
    """The donor's phase has passed its gate, so the replacement lands in the
    earliest open phase, later than the dependent's own phase."""
    sup = _supervisor(tmp_path, tasks=_plan("failed"), contract_retry_max=1)
    doc = sup.run.read_tasks()
    for task in doc["tasks"]:
        task["phase"] = "one"
    doc["phases"] = [
        {"id": "one", "title": "one", "reviewFocus": "", "gate": "passed",
         "rounds": 0, "startHead": None, "records": []},
        {"id": "two", "title": "two", "reviewFocus": "", "gate": "closed",
         "rounds": 0, "startHead": None, "records": []}]
    atomic_write_json(sup.run.tasks_file, doc)
    before = sup.run.tasks_file.read_bytes()

    assert _drive(sup, _edit(_insert())) is None

    assert sup.run.tasks_file.read_bytes() == before
    errors = "; ".join(e for v in _events(sup, "contract.violation")
                       for e in v["errors"])
    assert "task 002" in errors and "later phase 'two'" in errors, errors


def _phased(sup, dependent_phase: str, donor_phase: str = "one") -> None:
    """Phase `one` (gate passed) holds the bystander and the donor; the
    inserted replacement therefore lands in the earliest open phase `two`."""
    doc = sup.run.read_tasks()
    for task in doc["tasks"]:
        task["phase"] = dependent_phase if task["id"] == "002" else donor_phase
    doc["phases"] = [
        {"id": "one", "title": "one", "reviewFocus": "", "gate": "passed",
         "rounds": 0, "startHead": None, "records": []},
        {"id": "two", "title": "two", "reviewFocus": "", "gate": "closed",
         "rounds": 0, "startHead": None, "records": []}]
    atomic_write_json(sup.run.tasks_file, doc)


def _phase(tid: str, phase: str) -> dict:
    return {"op": "task-update", "taskId": tid, "changes": {"phase": phase}}


def _refused_for_the_later_phase(sup, *ops) -> None:
    before = sup.run.tasks_file.read_bytes()
    prints = {t["id"]: t.get("criteriaFingerprint")
              for t in sup.run.read_tasks()["tasks"]}

    assert _drive(sup, _edit(*ops)) is None

    assert sup.run.tasks_file.read_bytes() == before
    assert {t["id"]: t.get("criteriaFingerprint")
            for t in sup.run.read_tasks()["tasks"]} == prints
    errors = "; ".join(e for v in _events(sup, "contract.violation")
                       for e in v["errors"])
    assert ("task 002" in errors and "replacement 003" in errors
            and "later phase 'two'" in errors), errors
    assert _events(sup, REPOINTED) == []


# Each batch ends with the dependent (002) in phase one and the replacement
# (003) in phase two, however the phase move is spelled: the implicit re-point
# the engine appends, the resolver's own re-point, a phase change inside that
# update, or one in a separate update before or after it.
LATER_PHASE_AFTER_A_MOVE = {
    "implicit_with_a_separate_phase_update": (
        lambda: [_phase("002", "one")]),
    "implicit_with_an_earlier_phase_update": (
        lambda: [_phase("002", "one"), _skip()]),
    "explicit_repoint_with_the_phase_in_the_same_update": (
        lambda: [{"op": "task-update", "taskId": "002", "changes": {
            "dependsOn": ["003", "000"], "phase": "one"}}]),
    "explicit_repoint_then_a_separate_phase_update": (
        lambda: [_repoint("002", ("003", "000")), _phase("002", "one")]),
    "a_separate_phase_update_then_the_explicit_repoint": (
        lambda: [_phase("002", "one"), _repoint("002", ("003", "000"))]),
    "donor_edge_kept_in_the_same_update_as_the_phase": (
        lambda: [{"op": "task-update", "taskId": "002", "changes": {
            "dependsOn": ["001", "000"], "phase": "one"}}]),
}


@pytest.mark.parametrize("donor_status", ["failed", "petitioned"])
@pytest.mark.parametrize("name", sorted(LATER_PHASE_AFTER_A_MOVE))
def test_a_phase_move_in_the_batch_cannot_hide_a_later_phase_replacement_edge(
        tmp_path, donor_status, name):
    """The dependent starts in phase two beside the replacement (a legal
    edge) and the same batch moves it to phase one: the check reads the
    final phases, so the edge it would persist is refused, whole batch."""
    sup = _supervisor(tmp_path, tasks=_plan(donor_status),
                      contract_retry_max=1)
    _phased(sup, dependent_phase="two")

    _refused_for_the_later_phase(
        sup, _insert(), *LATER_PHASE_AFTER_A_MOVE[name]())


@pytest.mark.parametrize("donor_status", ["failed", "petitioned"])
@pytest.mark.parametrize("separate", [False, True])
def test_a_phase_move_in_the_batch_that_clears_the_edge_is_accepted(
        tmp_path, donor_status, separate):
    """The dependent starts in phase one (the replacement lands in two) and
    the batch moves it to two: the final phases are legal, so the re-point
    stands whether the move shares its update or not."""
    sup = _supervisor(tmp_path, tasks=_plan(donor_status),
                      contract_retry_max=1)
    _phased(sup, dependent_phase="one")
    moves = ([_phase("002", "two")] if separate else
             [{"op": "task-update", "taskId": "002", "changes": {
                 "dependsOn": ["003", "000"], "phase": "two"}}])

    assert _drive(sup, _edit(_insert(), *moves)) == "edited"

    task = _tasks(sup)["002"]
    assert task["phase"] == "two" and "003" in task["dependsOn"]
    assert "001" not in task["dependsOn"]
    # the engine's own re-point (and its event) exists only when the
    # resolver left the dependent on the donor
    assert len(_events(sup, REPOINTED)) == (1 if separate else 0)


# -- a multi-successor insert is never re-pointed ----------------------------

def test_a_multi_successor_insert_over_a_skipped_donor_names_the_dependents(
        tmp_path):
    sup = _supervisor(tmp_path, tasks=_plan("failed"), contract_retry_max=0)
    before = sup.run.tasks_file.read_bytes()

    assert _drive(sup, _edit(_insert(), _insert("004"), _skip())) is None

    assert sup.run.tasks_file.read_bytes() == before
    errors = "; ".join(e for v in _events(sup, "contract.violation")
                       for e in v["errors"])
    assert "task 002 still depends on skipped task 001" in errors, errors
    assert _events(sup, REPOINTED) == []


def test_a_multi_successor_insert_over_an_unskipped_donor_keeps_its_own_repoints(
        tmp_path):
    sup = _supervisor(tmp_path, tasks=_plan("failed"))

    assert _drive(sup, _edit(_insert(), _insert("004"),
                             _repoint("002", ("004", "000")))) == "edited"

    by_id = _tasks(sup)
    assert by_id["002"]["dependsOn"] == ["004", "000"]
    assert by_id["001"]["status"] == "failed"
    assert _events(sup, REPOINTED) == []


@pytest.mark.parametrize("status", ["failed", "petitioned"])
def test_a_multi_successor_insert_over_an_unskipped_donor_names_the_dependents(
        tmp_path, status):
    """No single successor takes over 001's dependents, so the lint names
    every one the edit leaves on it (002; not 003, which the edit itself
    re-points onto 005) and the whole edit is refused."""
    extra = [_task("003", "pending", title="second dependent",
                   dependsOn=["001"])]
    sup = _supervisor(tmp_path, tasks=_plan(status, extra=extra),
                      contract_retry_max=0)
    before = sup.run.tasks_file.read_bytes()

    assert _drive(sup, _edit(_insert("004"), _insert("005"),
                             _repoint("003", ("005",)))) is None

    assert sup.run.tasks_file.read_bytes() == before
    errors = "; ".join(e for v in _events(sup, "contract.violation")
                       for e in v["errors"])
    assert (f"task(s) 002 still depend on {status} task 001, which 2 tasks "
            "inserted in this edit supersede (004, 005)") in errors, errors
    assert "003" not in errors.split("still depend on")[0], errors
    assert _events(sup, REPOINTED) == []


@pytest.mark.parametrize("status", ["failed", "petitioned"])
def test_an_explicit_update_that_still_names_the_donor_is_repointed(
        tmp_path, status):
    """A dependsOn update that adds an unrelated edge but keeps 001 does not
    already re-point 002: the donor edge is swapped inside that update, the
    added edge stays, and the re-point is announced."""
    extra = [_task("003", "validated", title="unrelated")]
    sup = _supervisor(tmp_path, tasks=_plan(status, extra=extra))

    assert _drive(sup, _edit(_insert("004"),
                             _repoint("002", ("001", "000", "003")))) == "edited"

    by_id = _tasks(sup)
    assert by_id["002"]["dependsOn"] == ["000", "003", "004"]
    assert by_id["001"]["status"] == status
    [event] = _events(sup, REPOINTED)
    assert (event["successor"], event["superseded"], event["taskIds"]) == (
        "004", "001", ["002"])
    [one] = _events(sup, "task.dependency_repointed")
    assert one["removed"] == ["001"] and "004" in one["added"]


@pytest.mark.parametrize("status", ["failed", "petitioned"])
def test_an_update_dropping_the_donor_for_no_successor_refuses_the_edit(
        tmp_path, status):
    """An update that drops 001 but names no task superseding it is not a
    re-point: 002 would run before the replacement 004 validates, so the lint
    refuses the whole edit (as it does for a skipped donor) and the plan,
    fingerprints included, is left as it was."""
    extra = [_task("003", "validated", title="unrelated")]
    sup = _supervisor(tmp_path, tasks=_plan(status, extra=extra),
                      contract_retry_max=1)
    before = sup.run.tasks_file.read_bytes()

    assert _drive(sup, _edit(_insert("004"),
                             _repoint("002", ("000", "003")))) is None

    assert sup.run.tasks_file.read_bytes() == before
    errors = "; ".join(e for v in _events(sup, "contract.violation")
                       for e in v["errors"])
    assert (f"task 002 depended on {status} task 001 and no longer names a "
            "task that supersedes it (004)") in errors, errors
    assert _events(sup, REPOINTED) == []
    chosen = scheduler.select_next_task(sup.run.read_tasks()["tasks"])
    assert chosen is None or chosen["id"] != "002", chosen


@pytest.mark.parametrize("status", ["failed", "petitioned"])
def test_an_update_moving_the_dependent_onto_the_replacement_stands(
        tmp_path, status):
    """Dropping 001 for the replacement itself is an explicit re-point: it is
    applied as written and the scheduler runs the replacement first."""
    extra = [_task("003", "validated", title="unrelated")]
    sup = _supervisor(tmp_path, tasks=_plan(status, extra=extra))

    assert _drive(sup, _edit(_insert("004"),
                             _repoint("002", ("000", "003", "004")))) == "edited"

    assert _tasks(sup)["002"]["dependsOn"] == ["000", "003", "004"]
    chosen = scheduler.select_next_task(sup.run.read_tasks()["tasks"])
    assert chosen is not None and chosen["id"] == "004", chosen


# -- the steer hat's task-insert ---------------------------------------------

def _broker(sup) -> hat_tools.SteerToolBroker:
    return hat_tools.SteerToolBroker(
        sup.run, carry_cure_criteria=sup._carry_cure_criteria,
        repoint_replacement=True)


def _steer_task(tid="003", **over) -> dict:
    task = {"id": tid, "title": f"replacement {tid}",
            "successCriteria": f"task {tid} delivers what 001 owed",
            "supersedes": ["001"]}
    task.update(over)
    return task


@pytest.mark.parametrize("status", ["failed", "petitioned"])
def test_a_steer_task_insert_takes_over_the_dependents(tmp_path, status):
    sup = _supervisor(tmp_path, tasks=_plan(status))

    record = _broker(sup).execute("task-insert", {"task": _steer_task()})

    assert record["ok"] is True, record
    assert _tasks(sup)["002"]["dependsOn"] == ["000", "003"]
    [event] = _events(sup, REPOINTED)
    assert (event["successor"], event["superseded"], event["taskIds"],
            event["source"]) == ("003", "001", ["002"], "steer-replacement")


STEER_REFUSED = {
    "claimed": (lambda: _plan("failed", "in-progress"), {},
                "dependsOn refused: task '002' is 'in-progress'"),
    "claimed_validation_failed": (
        lambda: _plan("failed", "validation-failed"), {},
        "dependsOn refused: task '002' is 'validation-failed'"),
    "cycle": (lambda: _plan("failed"), {"dependsOn": ["002"]},
              "(a dependsOn cycle)"),
    "self_cycle": (lambda: _plan("failed"), {"dependsOn": ["001"]},
                   "make task 003 depend on itself (a dependsOn cycle)"),
    "self_cycle_petitioned": (
        lambda: _plan("petitioned"), {"dependsOn": ["001"]},
        "make task 003 depend on itself (a dependsOn cycle)"),
}


@pytest.mark.parametrize("name", sorted(STEER_REFUSED))
def test_a_refused_steer_repoint_inserts_nothing(tmp_path, name):
    make, over, needle = STEER_REFUSED[name]
    sup = _supervisor(tmp_path, tasks=make())
    before = sup.run.tasks_file.read_bytes()

    record = _broker(sup).execute("task-insert", {"task": _steer_task(**over)})

    assert record["ok"] is False and needle in record["error"], record
    assert sup.run.tasks_file.read_bytes() == before
    assert _events(sup, REPOINTED) == []


def test_a_steer_repoint_onto_a_later_phase_inserts_nothing(tmp_path):
    sup = _supervisor(tmp_path, tasks=_plan("failed"))
    doc = sup.run.read_tasks()
    for task in doc["tasks"]:
        task["phase"] = "one"
    doc["phases"] = [
        {"id": p, "title": p, "reviewFocus": "", "gate": "closed",
         "rounds": 0, "startHead": None, "records": []} for p in ("one", "two")]
    atomic_write_json(sup.run.tasks_file, doc)
    before = sup.run.tasks_file.read_bytes()

    record = _broker(sup).execute(
        "task-insert", {"task": _steer_task(phase="two")})

    assert record["ok"] is False and "later phase 'two'" in record["error"]
    assert sup.run.tasks_file.read_bytes() == before


def test_a_steer_insert_superseding_two_tasks_repoints_nothing(tmp_path):
    sup = _supervisor(tmp_path, tasks=_plan("failed", extra=[
        _task("003", "failed")]))

    record = _broker(sup).execute(
        "task-insert", {"task": _steer_task("004", supersedes=["001", "003"])})

    assert record["ok"] is True
    assert _tasks(sup)["002"]["dependsOn"] == ["001", "000"]
    assert _events(sup, REPOINTED) == []


def test_a_resolver_batch_is_not_normalised_again_by_the_broker(tmp_path):
    """The resolver's staged broker is built without `repoint_replacement`."""
    sup = _supervisor(tmp_path, tasks=_plan("failed"))
    plain = hat_tools.SteerToolBroker(sup.run)

    assert plain.repoint_replacement is False
    assert plain.execute("task-insert", {"task": _steer_task()})["ok"] is True
    assert _tasks(sup)["002"]["dependsOn"] == ["001", "000"]


@pytest.mark.asyncio
async def test_a_real_steer_iteration_repoints_the_dependents(tmp_path):
    """Through the live path: `_step_generic_hat("steer", ...)` builds the
    broker the hat's spooled calls are served from."""
    from ralphd.engine import transitions
    from tests.component.engine.test_steer_hat_tools_live import (
        _ThreadedAgent, _hat_that_calls_tools)
    sup = _supervisor(tmp_path, tasks=_plan("failed"))
    sup.run.update_status(state="starting")
    answers: list[dict] = []
    agent = _ThreadedAgent(_hat_that_calls_tools(
        [("task-insert", {"task": _steer_task()})], answers))
    agent.sup = sup                            # type: ignore[attr-defined]
    sup.runner = agent                         # type: ignore[assignment]
    sup.run.add_steering("replace the failed task", "opReplace")
    sup.iterations_used = 1

    await sup._step_generic_hat(
        "steer", transitions.successors("steer", vigilant=False))

    assert [a["ok"] for a in answers] == [True], answers
    assert _tasks(sup)["002"]["dependsOn"] == ["000", "003"]
    assert [e["taskIds"] for e in _events(sup, REPOINTED)] == [["002"]]


# -- the scheduler waits for the replacement ---------------------------------

def test_the_scheduler_selects_the_dependent_only_after_the_replacement_validates(
        tmp_path):
    sup = _supervisor(tmp_path, tasks=_plan("failed"))
    assert _drive(sup, _edit(_insert(), _skip())) == "edited"

    def pick() -> str | None:
        chosen = scheduler.select_next_task(sup.run.read_tasks()["tasks"])
        return chosen["id"] if chosen else None

    assert pick() == "003"                      # the replacement first
    for stage in ("in-progress", "awaiting-validation", "validation-failed"):
        doc = sup.run.read_tasks()
        next(t for t in doc["tasks"] if t["id"] == "003")["status"] = stage
        sup.run.write_tasks(doc)
        assert pick() != "002", stage
    doc = sup.run.read_tasks()
    next(t for t in doc["tasks"] if t["id"] == "003")["status"] = "validated"
    sup.run.write_tasks(doc)
    assert pick() == "002"


def test_the_helper_names_only_failed_or_petitioned_donors():
    data = {"tasks": [_task("001", "pending"), _task("002", "failed"),
                      _task("003", "petitioned"), _task("004", "skipped")]}

    def donor(*ids):
        return state.replacement_donor_id(data, {"supersedes": list(ids)})

    assert [donor("001"), donor("002"), donor("003"), donor("004"),
            donor("002", "003"), donor()] == [
        None, "002", "003", None, None, None]
