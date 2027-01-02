"""PRD v0.46 R2.5: no writer of the plan loses a petition, a ruling or an open
cure. A steer's edit, a forced split, a cure pass and a new plan are each refused
what would drop or change them, and the refusal says which petition it is about
and the `ralphctl amend` that settles it. Only a ruling, or the supervisor's
`answer --replan`, closes an open petition.

The steer's calls go through its tool broker, the split through the worker's
report check, the cures through `insert_cure_tasks`, and the new plan through a
whole run with scripted hats (`tests/parklib.py`).
"""

from __future__ import annotations

import json
import re

import pytest

from ralphd.engine import hat_tools, pre_review_gate, state, transitions
from ralphd.engine.plan_guard import CHANGE_REFUSED_EVENT, PlanGuard
from ralphd.engine.state import atomic_write_json
from tests.component.engine.test_answer_replan import FINDING, rejecting
from tests.component.engine.test_petition_filing import Died, _dies, left
from tests.covers import covers
from tests.parklib import LeftParked, ParkedRun, ok, task

pytestmark = covers("SPEC §4.3")

RULED = "The export opens offline. It holds every row of `data.csv`."
CURE = "cure-01-01"
PETITION = "ralphctl amend parked-run 001 \"<new criteria>\" --petition P1"
RULING = "ralphctl amend parked-run 002 \"<new criteria>\""
WAIVER = "ralphctl amend parked-run 003 --reopen \"<reason>\""


def petition(**over) -> dict:
    return {"id": "P1", "approach": 1, "task": "001", "type": "environmental",
            "obligation": "it opens offline", "evidence": "no viewer",
            "state": "open", "filedAt": "2026-01-01T00:00:00Z", **over}


def ruling(tid: str, file: str, **over) -> dict:
    return {"file": file, "task": tid, "approach": 1, "mode": "replace",
            "petitions": [], "previous": "failed", "status": "pending",
            "reason": "", "at": 1.0, **over}


def held_plan(**of_ruled) -> list[dict]:
    """A petition on 001, criteria of 002 that a ruling set, 003 that one
    waived, and the open cure of a blocking finding; 009 is nobody's."""
    return [
        task("001", "petitioned"),
        task("002", "pending", successCriteria=RULED, criteriaOfRecord=RULED,
             **of_ruled),
        task("003", "skipped", waivedBy="002-003.md"),
        task(CURE, "failed", origin="review-cure"),
        task("009")]


class Held(ParkedRun):
    def __init__(self, tmp_path, monkeypatch, capsys, tasks=None, script=None,
                 *, phases=None, **cfg):
        super().__init__(tmp_path, monkeypatch, capsys, tasks or held_plan(),
                         script, **cfg)
        doc = self.doc
        doc["petitions"] = [petition()]
        doc["rulings"] = [
            ruling("002", "001-002.md", oldCriteria="it works",
                   newCriteria=RULED),
            ruling("003", "002-003.md", mode="waive", status="skipped")]
        if phases:
            doc["phases"] = phases
        self.sup.run.write_tasks(doc)
        self.sup.run.update_status(approach=1, runId=self.id)
        state.record_cure_pass_lineage(
            self.root, approach=1, pre_cure_head=None,
            findings_by_cure_task_id={CURE: {"clause": "requirement A",
                                             "curedWhen": "A works"}})

    @property
    def doc(self) -> dict:
        return self.sup.run.read_tasks()

    def row(self, tid: str) -> dict | None:
        return next((t for t in self.doc["tasks"] if t["id"] == tid), None)

    def steer(self, tool: str, **args) -> dict:
        return hat_tools.SteerToolBroker(
            self.sup.run, carry_cure_criteria=self.sup._carry_cure_criteria,
            repoint_replacement=True).execute(tool, args)

    def finding_open(self) -> bool:
        return [f["clause"] for f in pre_review_gate.open_findings(
            self.doc["tasks"], state.read_cure_lineage(self.root)["passes"],
            approach=1, vigilant=False)] == ["requirement A"]


@pytest.fixture
def held(tmp_path, monkeypatch, capsys):
    def make(tasks=None, script=None, **kw) -> Held:
        return Held(tmp_path, monkeypatch, capsys, tasks, script, **kw)
    return make


# -- a steer's edit -----------------------------------------------------------

UPDATES = {"id": {"id": "777"}, "criteria": {"successCriteria": "it exists"},
           "status": {"status": "skipped", "notes": "not needed"}}
ALL_EDITS = ("delete", *UPDATES)
LOST = {
    "petition": ("001", ("open petition P1 (it opens offline)", PETITION),
                 ALL_EDITS),
    "ruling": ("002", ("the ruling 001-002.md", RULING), ALL_EDITS),
    "waiver": ("003", ("the ruling 002-003.md", WAIVER), ("delete", "id")),
    "cure": (CURE, ("open cure of a blocking finding (requirement A)",
                    f"ralphctl amend parked-run {CURE} --waive \"<reason>\""),
             ("delete", "id", "status"))}


@pytest.mark.parametrize("what,edit", [
    (what, edit) for what, (_, _, edits) in LOST.items() for edit in edits])
def test_a_steer_cannot_drop_or_change_what_is_held(held, what, edit):
    tid, said, _ = LOST[what]
    run = held(held_plan() if what != "ruling" or edit != "status" else [
        {**t, "status": "failed"} if t["id"] == "002" else t
        for t in held_plan()])
    before = run.sup.run.tasks_file.read_bytes()

    record = (run.steer("task-delete", taskId=tid) if edit == "delete" else
              run.steer("task-update", taskId=tid, changes={
                  "title": "a new title", **UPDATES[edit]}))

    assert record["ok"] is False
    for part in said:
        assert part in record["error"]
    assert run.sup.run.tasks_file.read_bytes() == before


def test_the_command_of_a_refusal_settles_the_petition(held):
    """It is the real command, with the petition's id; then the edit is free."""
    run = held()
    refused = run.steer("task-update", taskId="001",
                        changes={"successCriteria": "it exists"})
    command = re.search(r"`(ralphctl amend [^`]*)`", refused["error"]).group(1)
    run.run_printed(command, new_criteria="It opens online.")
    run.sup._apply_operator_status_rulings()

    assert [p["state"] for p in run.doc["petitions"]] == ["replaced"]
    assert run.row("001")["status"] == "pending"
    again = run.steer("task-update", taskId="001",
                      changes={"successCriteria": "it exists"})
    assert again["ok"] is False and "the criteria of task 001 were set" in again[
        "error"]                                    # by that ruling, now


def test_what_a_steer_may_still_change(held):
    run = held()
    for tid in ("001", "002", CURE):
        assert run.steer("task-update", taskId=tid, changes={
            "title": "better", "notes": "see 009", "dependsOn": ["009"],
            "priority": 3})["ok"], tid
        assert run.row(tid)["dependsOn"] == ["009"]
    for tid in ("001", "002", CURE):
        run.steer("task-update", taskId=tid, changes={"dependsOn": []})
    assert run.steer("task-delete", taskId="009")["ok"]


def test_a_petition_or_ruling_of_an_earlier_approach_holds_nothing(held):
    run = held()
    run.sup.run.update_status(approach=2)
    for tid in ("001", "002", "003", CURE):
        assert run.steer("task-delete", taskId=tid)["ok"], tid


LEDGER = [
    ("task-delete", {"taskId": "001"}, "--petition P1"),
    ("task-update", {"taskId": "001", "changes": {"successCriteria": "no"}},
     "--petition P1"),
    ("task-insert", {"task": {
        "id": "010", "title": "another way", "supersedes": [CURE, "010"],
        "successCriteria": "B works"}}, f"amend parked-run {CURE} --waive")]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,args,said", LEDGER, ids=[c[0] for c in LEDGER])
async def test_the_steering_ledger_says_what_was_refused(held, tool, args, said):
    from tests.component.engine.test_steer_hat_tools_live import (
        _hat_that_calls_tools, _ThreadedAgent)
    run = held()
    answers: list[dict] = []
    agent = _ThreadedAgent(_hat_that_calls_tools(
        [(tool, args)], answers))
    agent.sup = run.sup
    run.sup.runner = agent
    run.sup.run.add_steering("change the plan", "change")

    await run.sup._step_generic_hat(
        "steer", transitions.successors("steer", vigilant=False))

    assert [a["ok"] for a in answers] == [False]
    [entry] = state.steering_ledger(run.root)
    assert said in json.dumps(entry)


# -- the two replacements of a cure ---------------------------------------------

@pytest.mark.parametrize("old", ["skipped", "deleted"])
def test_a_cure_that_another_task_supersedes_may_go(held, old):
    run = held()
    assert run.steer("task-insert", task={
        "id": "010", "title": "another way", "supersedes": [CURE],
        "successCriteria": "B works"})["ok"]
    assert run.steer(*(("task-delete",) if old == "deleted" else
                       ("task-update",)), taskId=CURE, **(
        {} if old == "deleted" else {"changes": UPDATES["status"]}))["ok"]

    def gate_due() -> bool:
        return not pre_review_gate.waits_for(
            run.doc["tasks"], {"cureTaskIds": [CURE]}, vigilant=False)

    # the finding and its gate now wait for the replacement, which is its cure
    assert run.finding_open() and not gate_due()
    new = run.row("010")
    assert "A works" in new["successCriteria"]
    assert state.is_review_cure(run.doc["tasks"], new,
                                run.sup._current_pass_cure_ids())
    refused = run.steer("task-delete", taskId="010")
    assert refused["ok"] is False
    assert f"task 010 carries on the open cure {CURE}" in refused["error"]
    doc = run.doc
    next(t for t in doc["tasks"] if t["id"] == "010")["status"] = "completed"
    run.sup.run.write_tasks(doc)
    assert gate_due() and not run.finding_open()


# -- a worker's split ------------------------------------------------------------

def split(run: Held, parent: str, *criteria: str) -> list[str]:
    return run.sup._apply_forced_split_report({
        "verdict": "no_verdict", "proposed_tasks": [
            {"id": f"{parent}-{n}", "title": f"part {n}", "successCriteria": c}
            for n, c in enumerate(criteria)]}, parent, 1)


@pytest.mark.parametrize("tid,criteria,said", [
    ("001", ("It opens.", "It closes."), ("open petition P1", PETITION)),
    ("002", ("The export opens offline.", "It holds ten rows."),
     ("the ruling 001-002.md", RULING, "no part holds 'It holds every row")),
], ids=["petition", "ruling"])
def test_a_split_that_loses_what_is_held_is_refused(held, tid, criteria, said):
    run = held()
    before = run.sup.run.tasks_file.read_bytes()

    [error] = split(run, tid, *criteria)

    for part in said:
        assert part in error
    assert run.sup.run.tasks_file.read_bytes() == before


def test_a_split_may_share_out_the_clauses_that_a_ruling_set(held):
    run = held()
    assert split(run, "002", "The export opens offline. It is fast: under 2 s.",
                 "It holds every row of `data.csv`.") == []
    assert run.row("002")["status"] == "superseded"

    # the parts hold the ruled clauses now, and only those
    for changes, fine in (
            ({"successCriteria": "The export opens offline."}, True),
            ({"successCriteria": "It is fast: under 2 s."}, False)):
        record = run.steer("task-update", taskId="002-0", changes=changes)
        assert record["ok"] is fine, record
    assert RULING in record["error"]
    assert run.steer("task-delete", taskId="002-1")["ok"] is False


PARTS = (f"{CURE}-0", f"{CURE}-1")


def split_cure(held) -> Held:
    run = held(worker_split_budget_per_approach=4)
    assert split(run, CURE, "Half of A works.", "The rest of A works.") == []
    assert run.row(CURE)["status"] == "superseded" and run.finding_open()
    return run


def finish(run: Held, *ids: str) -> None:
    doc = run.doc
    for t in doc["tasks"]:
        if t["id"] in ids:
            t["status"] = "validated"
    run.sup.run.write_tasks(doc)


def gate_due(run: Held) -> bool:
    return not pre_review_gate.waits_for(
        run.doc["tasks"], {"cureTaskIds": [CURE]}, vigilant=True)


def edit(run: Held, tid: str, changes: dict | None) -> dict:
    """A steer's `task-update`, or its `task-delete` for no changes."""
    return (run.steer("task-delete", taskId=tid) if changes is None else
            run.steer("task-update", taskId=tid, changes=changes))


@pytest.mark.parametrize("other_done", [False, True])
@pytest.mark.parametrize("part", PARTS)
@pytest.mark.parametrize("changes", [
    None, UPDATES["id"], UPDATES["status"], {"splitFrom": None}],
    ids=["delete", "id", "skip", "unlink"])
def test_each_unfinished_part_of_a_split_cure_stays(
        held, part, changes, other_done):
    """One part does not stand for the other: each has work of its own."""
    run = split_cure(held)
    other = PARTS[1 - PARTS.index(part)]
    if other_done:
        finish(run, other)
    before = run.sup.run.tasks_file.read_bytes()

    refused = edit(run, part, changes)

    assert refused["ok"] is False
    for said in (f"task {part} carries on the open cure {CURE}", "requirement A",
                 f"ralphctl amend parked-run {part} --waive"):
        assert said in refused["error"]
    assert f"task {other} carries" not in refused["error"]
    assert run.sup.run.tasks_file.read_bytes() == before
    finish(run, other)
    assert run.finding_open() and not gate_due(run)
    finish(run, part)
    assert gate_due(run) and not run.finding_open()


@pytest.mark.parametrize("status", ["pending", "failed"])
def test_a_part_of_a_split_cure_may_be_replaced_or_split_again(held, status):
    run = split_cure(held)
    first, second = PARTS
    doc = run.doc
    next(t for t in doc["tasks"] if t["id"] == first)["status"] = status
    run.sup.run.write_tasks(doc)
    for new, old in (("010", first), ("011", "010")):   # a chain of two
        assert run.steer("task-insert", task={
            "id": new, "title": "another way", "supersedes": [old],
            "successCriteria": "Half of A works, another way."})["ok"]
        gone = (edit(run, old, UPDATES["status"]) if status == "failed"
                and old == first else edit(run, old, None))
        assert gone["ok"], gone
    assert split(run, second, "A third of A works.", "A sixth of A works.") == []

    left = ["011", f"{second}-0", f"{second}-1"]
    while left:
        for tid in left:
            for changes in (None, UPDATES["id"], UPDATES["status"]):
                assert edit(run, tid, changes)["ok"] is False
        assert run.finding_open() and not gate_due(run)
        finish(run, left.pop())
    assert gate_due(run) and not run.finding_open()


@pytest.mark.parametrize("supersedes,changes,fine", [
    (PARTS, None, True), (PARTS, {"supersedes": []}, True),
    (PARTS[:1], {"supersedes": [PARTS[1]]}, True),
    (PARTS, {"status": "skipped", "notes": "no"}, False),
    (PARTS, {"supersedes": ["010"]}, True)],
    ids=["delete", "unlink", "swap", "skip", "itself"])
def test_a_replacement_may_go_when_what_it_replaced_stands_again(
        held, supersedes, changes, fine):
    run = split_cure(held)
    assert run.steer("task-insert", task={
        "id": "010", "title": "both halves", "supersedes": [*supersedes],
        "successCriteria": "A works"})["ok"]
    assert edit(run, "010", changes)["ok"] is fine
    finish(run, "010")
    assert gate_due(run) is not fine and run.finding_open() is fine


def test_a_replacement_stays_when_only_a_part_of_it_would_stand_again(held):
    run = split_cure(held)
    assert run.steer("task-insert", task={
        "id": "010", "title": "both halves", "supersedes": [*PARTS],
        "successCriteria": "A works"})["ok"]
    # without its link the second half would be nobody's once 010 is gone
    assert edit(run, PARTS[1], {"splitFrom": None})["ok"] is False
    assert edit(run, PARTS[0], None)["ok"]
    for changes in (None, {"supersedes": [PARTS[1]]}):
        assert edit(run, "010", changes)["ok"] is False
    assert run.finding_open()


def test_an_insert_cannot_end_an_open_cure(held):
    run = held()
    before = run.sup.run.tasks_file.read_bytes()
    refused = run.steer("task-insert", task={
        "id": "010", "title": "another way", "supersedes": [CURE, "010"],
        "successCriteria": "B works"})
    assert refused["ok"] is False and "requirement A" in refused["error"]
    assert run.sup.run.tasks_file.read_bytes() == before


# -- a delete of a task that another depends on ---------------------------------

async def live_delete(run: Held, tid: str) -> tuple[dict, str]:
    """A steer iteration that calls `task-delete`: the tool's reply and the
    notes of the steering ledger's entry."""
    from tests.component.engine.test_steer_hat_tools_live import (
        _hat_that_calls_tools, _ThreadedAgent)
    answers: list[dict] = []
    agent = _ThreadedAgent(_hat_that_calls_tools(
        [("task-delete", {"taskId": tid})], answers))
    agent.sup = run.sup
    run.sup.runner = agent
    run.sup.run.add_steering("drop that task", "drop")

    await run.sup._step_generic_hat(
        "steer", transitions.successors("steer", vigilant=False))

    [answer] = answers
    [entry] = state.steering_ledger(run.root)
    return answer, str(entry.get("notes") or "")


def depend(run: Held, tid: str) -> None:
    """Let the task that holds nothing, 009, depend on `tid`."""
    doc = run.doc
    next(t for t in doc["tasks"] if t["id"] == "009")["dependsOn"] = [tid]
    run.sup.run.write_tasks(doc)


def replaced_cure(held) -> tuple[Held, str]:
    run = held()
    assert run.steer("task-insert", task={
        "id": "010", "title": "another way", "supersedes": [CURE],
        "successCriteria": "B works"})["ok"]
    assert run.steer("task-update", taskId=CURE,
                     changes=UPDATES["status"])["ok"]
    return run, "010"


def split_ruled(held) -> tuple[Held, str]:
    run = held(worker_split_budget_per_approach=4)
    assert split(run, "002", "The export opens offline.",
                 "It holds every row of `data.csv`.") == []
    return run, "002-0"


NEEDED = {
    "petition": (lambda held: (held(), "001"),
                 ("open petition P1 (it opens offline)", PETITION)),
    "ruling": (lambda held: (held(), "002"),
               ("the ruling 001-002.md", RULING)),
    "cure": (lambda held: (held(), CURE),
             ("open cure of a blocking finding (requirement A)",
              f"ralphctl amend parked-run {CURE} --waive \"<reason>\"")),
    "waiver": (lambda held: (held(), "003"),
               ("the ruling 002-003.md", WAIVER)),
    "part of a ruled split": (split_ruled,
                              ("the ruling 001-002.md", RULING)),
    "part of a split cure": (lambda held: (split_cure(held), PARTS[1]), (
        f"carries on the open cure {CURE} of a blocking finding "
        "(requirement A)",
        f"ralphctl amend parked-run {PARTS[1]} --waive \"<reason>\"")),
    "replacement of a cure": (replaced_cure, (
        f"task 010 carries on the open cure {CURE} of a blocking finding "
        "(requirement A)",
        "ralphctl amend parked-run 010 --waive \"<reason>\""))}


@pytest.mark.asyncio
@pytest.mark.parametrize("what", NEEDED)
async def test_a_delete_of_what_is_held_and_needed_names_what_holds_it(
        held, what):
    """The dependents would not free it, so they are not what the steer is
    told about."""
    make, said = NEEDED[what]
    run, tid = make(held)
    depend(run, tid)
    before = run.sup.run.tasks_file.read_bytes()

    answer, notes = await live_delete(run, tid)

    assert answer["ok"] is False
    for part in said:
        assert part in answer["error"]
        assert part in notes
    assert "still depended on" not in answer["error"]
    assert run.sup.run.tasks_file.read_bytes() == before


@pytest.mark.asyncio
async def test_a_delete_of_a_needed_task_that_nothing_holds_names_who_needs_it(
        held):
    run = held(held_plan() + [task("011")])
    depend(run, "011")
    before = run.sup.run.tasks_file.read_bytes()

    answer, notes = await live_delete(run, "011")

    assert answer["ok"] is False
    assert answer["error"] == "still depended on by ['009']"
    assert "amend" not in notes
    assert run.sup.run.tasks_file.read_bytes() == before


def in_phases(**gates) -> dict:
    """The held tasks in phase one of a plan with the phases one and two."""
    return {"tasks": [{**t, "phase": "two" if t["id"] == "009" else "one"}
                      for t in held_plan()],
            "phases": [phase("one", **gates), phase("two")]}


@pytest.mark.parametrize("tid,said", [
    ("001", PETITION), ("002", RULING), ("003", WAIVER),
    (CURE, f"ralphctl amend parked-run {CURE} --waive")])
def test_a_steer_cannot_move_what_is_held_past_its_gate(held, tid, said):
    run = held(**in_phases())
    before = run.sup.run.tasks_file.read_bytes()
    refused = run.steer("task-update", taskId=tid, changes={"phase": "two"})
    assert refused["ok"] is False and said in refused["error"]
    assert "stays in its phase 'one'" in refused["error"]
    assert run.sup.run.tasks_file.read_bytes() == before
    assert run.steer("task-update", taskId="009", changes={"phase": "one"})["ok"]


@pytest.mark.parametrize("gate,named,fine", [
    ("closed", "two", False), ("closed", "one", True), ("closed", None, True),
    ("passed", "two", True)])
def test_the_replacement_of_a_cure_stays_behind_the_same_gate(
        held, gate, named, fine):
    run = held(**in_phases(gate=gate))
    new = {"id": "010", "title": "another way", "supersedes": [CURE],
           "successCriteria": "A works"}
    done = run.steer("task-insert", task={
        **new, **({"phase": named} if named else {})})
    assert done["ok"] is fine, done
    if fine:
        assert run.row("010")["phase"] == (named or "one")
        return
    assert "the gate of phase 'one' waits" in done["error"]
    # nor by a task that is there already
    done = run.steer("task-update", taskId="009", changes={"supersedes": [CURE]})
    assert done["ok"] is False and run.finding_open()


def test_the_notice_of_a_spent_budget_says_what_a_split_must_keep(held):
    run = held()
    for tid, told in (("002", True), ("009", False)):
        extra = run.sup._worker_assignment_extra(
            run.row(tid), spent_budget={"taskId": tid, "used": 3, "budget": 3})
        assert ("A ruling of the supervisor set this task's criteria"
                in extra) is told


# -- a cure pass -----------------------------------------------------------------

def finding(*invalidates: str) -> dict:
    return {"severity": "blocking", "curable": True, "clause": "requirement B",
            "evidence": "B is missing", "cured_when": "B works",
            "invalidates": list(invalidates)}


def record_chain(**of) -> list[dict]:
    """A plan whose record 003 of `lane.txt` rests on the check run 002."""
    rows = [task("001", "validated"),
            task("002", "validated", "001", title="verify every lane"),
            task("003", "validated", "002", title="record every lane",
                 successCriteria="`lane.txt` records the run of every lane")]
    return [{**t, **of.get(f"t{t['id']}", {})} for t in rows]


@pytest.mark.parametrize("held_by", ["petition", "waiver"])
@pytest.mark.parametrize("tid", ["002", "003"])
def test_a_cure_pass_does_not_reopen_what_is_held(held, tid, held_by):
    now = ({"status": "petitioned"} if held_by == "petition" else
           {"status": "skipped", "waivedBy": "003-x.md"})
    run = held(record_chain(**{f"t{tid}": now}))
    doc = run.doc
    doc["petitions"] = [petition(task=tid)] if held_by == "petition" else []
    doc["rulings"] = [ruling(tid, "003-x.md", mode="waive")] if (
        held_by == "waiver") else []
    run.sup.run.write_tasks(doc)
    other = "003" if tid == "002" else "002"
    before = run.row(tid)

    inserted = state.insert_cure_tasks(run.sup.run, 1, [finding("lane.txt")])

    # the cure is there, and what rests on it waits for it; the rest reopens
    cure = inserted[0]
    assert run.row(cure)["status"] == "pending"
    after = run.row(tid)
    assert after == {**before, "dependsOn": after["dependsOn"]}
    assert cure in after["dependsOn"] and tid not in inserted
    assert run.row(other)["status"] == "pending" and other in inserted
    [event] = run.events(CHANGE_REFUSED_EVENT)
    assert event["taskId"] == tid
    command = (f"ralphctl amend parked-run {tid} "
               + ('"<new criteria>" --petition P1' if held_by == "petition"
                  else '--reopen "<reason>"'))
    assert command in event["message"]
    assert tid not in (run.sup.run.read_status().get("preCureStatuses") or {})


@pytest.mark.parametrize("held_by", ["petition", "ruling", None])
def test_a_second_pass_restates_a_retake_only_when_nothing_holds_it(held, held_by):
    run = held([task("001", "validated")])
    [cure, retake] = state.insert_cure_tasks(run.sup.run, 1, [finding("a.txt")])
    doc = run.doc
    row = next(t for t in doc["tasks"] if t["id"] == retake)
    row["status"] = "petitioned" if held_by == "petition" else "validated"
    doc["petitions"] = [petition(task=retake)] if held_by == "petition" else []
    doc["rulings"] = [ruling(retake, "003-x.md", newCriteria=row[
        "successCriteria"])] if held_by == "ruling" else []
    run.sup.run.write_tasks(doc)

    [second, *more] = state.insert_cure_tasks(
        run.sup.run, 1, [finding("a.txt")])

    after = run.row(retake)
    assert second in after["dependsOn"]
    assert after["status"] == ("petitioned" if held_by == "petition"
                               else "pending")
    assert (after["successCriteria"] == row["successCriteria"]) is bool(held_by)
    assert more == ([] if held_by == "petition" else [retake])
    assert len(run.events(CHANGE_REFUSED_EVENT)) == bool(held_by)
    # the open cure of the first pass is as it was
    assert run.row(cure)["status"] == "pending"


def test_a_validated_task_that_supersedes_a_petitioned_one_closes_nothing(held):
    """The engine has no exit of its own out of a petition: the task that took
    the work over is done, and the petition still waits for its ruling."""
    run = held([task("001", "petitioned"),
                task("002", "validated", supersedes=["001"]),
                task("003", "pending", "001")])
    doc = run.doc
    doc["rulings"] = []
    run.sup.run.write_tasks(doc)
    run.sup._apply_operator_status_rulings()
    assert run.statuses() == {"001": "petitioned", "002": "validated",
                              "003": "pending"}
    assert [p["state"] for p in run.doc["petitions"]] == ["open"]
    assert run.row("003")["dependsOn"] == ["001"]
    for vigilant in (False, True):
        assert not transitions.is_legal_task_status_transition(
            "petitioned", "skipped", vigilant)


# -- a new plan of the same approach ----------------------------------------------

def phase(pid: str, **over) -> dict:
    return {"id": pid, "title": f"phase {pid}", "reviewFocus": "", "gate": "closed",
            "rounds": 0, "startHead": None, "records": [], **over}


REVIEWED = phase("one", gate="closed", rounds=2, startHead="abc", records=[
    "artifacts/phase-reviews/one-r1-review.json"])


def faulty(phased: bool = False) -> list[dict]:
    """The held tasks, a cure that was replaced, a split whose parent a ruling
    gave its criteria, and a cycle that no lint saw: nothing can run."""
    wide = "Every export opens. " * 7       # no proposal could say this
    rows = [
        task("001", "petitioned", "009", validationAttempts=2),
        task("002", "pending", "009", successCriteria=wide,
             criteriaOfRecord=wide),
        task("003", "skipped", waivedBy="002-003.md"),
        task("004", "superseded", successCriteria=RULED, criteriaOfRecord=RULED),
        task("004-a", "completed", splitFrom="004", origin="worker",
             successCriteria="The export opens offline."),
        task("004-b", "pending", "008", splitFrom="004", origin="worker",
             successCriteria="It holds every row of `data.csv`.",
             deferredBehind=["008"], deferredReason="008 first"),
        task(CURE, "skipped", origin="review-cure"),
        task("010", "pending", "009", supersedes=[CURE], origin="steer"),
        task("008", "pending", "009"), task("009", "pending", "008")]
    if phased:
        # the cycle too: a task of phase two would wait behind the petition
        rows = [{**t, "phase": "one"} for t in rows]
    return rows


KEPT = ["001", "002", "003", "004-a", "004-b", "010"]
LINKS = ["004", CURE]


class Planner:
    """Answers each planning call with the next of `changes`, made to a sound
    proposal; the first worker call ends the engine."""

    def __init__(self, tasks, phased, *changes):
        self.old = {t["id"]: t for t in tasks}
        self.phased = phased
        self.changes = list(changes)
        self.prompts: list[str] = []

    def __call__(self, sup, prompt=""):
        self.prompts.append(prompt)
        tasks = [{k: self.old[tid][k] for k in (
            "id", "title", "successCriteria", "phase") if k in self.old[tid]}
            for tid in KEPT]
        tasks.append({"id": "020", "title": "new work", "dependsOn": ["001"],
                      "successCriteria": "it works",
                      **({"phase": "two"} if self.phased else {})})
        doc = {"version": 1, "tasks": tasks}
        if self.phased:
            doc["phases"] = [{"id": p, "title": f"new {p}"} for p in ("one", "two")]
        self.changes.pop(0)(doc)
        atomic_write_json(sup.run.root / "plan-proposal.json", doc)
        return ok({"proposal_path": "plan-proposal.json", "summary": "planned"})


def replan(held, *changes, phases=None, script=None, **cfg):
    planner = Planner(faulty(bool(phases)), bool(phases), *changes)
    run = held(faulty(bool(phases)), {
        "worker": [_dies], "planning": [planner], **(script or {})},
        phases=phases, **cfg)
    doc = run.doc
    doc["rulings"] = [
        ruling("002", "001-002.md", newCriteria=run.row("002")["successCriteria"]),
        ruling("003", "002-003.md", mode="waive", status="skipped"),
        ruling("004", "003-004.md", newCriteria=RULED)]
    run.sup.run.write_tasks(doc)
    return run, planner


def sound(doc):
    pass


def without(tid):
    return lambda doc: doc["tasks"].__delitem__(KEPT.index(tid))


def changed(tid, **to):
    return lambda doc: doc["tasks"][KEPT.index(tid)].update(to)


BAD_PLANS = {
    "drops the petition's task": (without("001"), "001", PETITION),
    "renames it": (changed("001", id="011"), "001", PETITION),
    "changes its criteria": (changed("001", successCriteria="it exists"),
                             "001", PETITION),
    "changes its status": (changed("001", status="pending"), "001", PETITION),
    "drops ruled criteria": (without("002"), "002", RULING),
    "changes ruled criteria": (changed("002", successCriteria="it exists"),
                               "002", RULING),
    "drops a waived task": (without("003"), "003", WAIVER),
    "drops a part of ruled criteria": (without("004-b"), "004-b",
                                       "holds criteria set by a ruling"),
    "drops the open cure": (without("010"), "010", "requirement A"),
}


@pytest.mark.parametrize("bad", BAD_PLANS)
def test_a_new_plan_that_loses_what_is_held_is_sent_back(held, bad):
    change, tid, said = BAD_PLANS[bad]
    run, planner = replan(held, change, sound)
    left(run)

    first, second = planner.prompts
    [violation] = run.events("contract.violation")
    [found] = [e for e in violation["errors"] if said in e]
    assert f"task {tid!r}" in found and found in second
    if said == PETITION:
        assert "open petition P1" in found
    # the lint has no finding of its own on the criteria of a kept task
    assert not [e for e in violation["errors"]
                if e != found and "status" not in e and "unknown task" not in e]
    assert run.row(tid) is not None


@pytest.mark.parametrize("phased", [False, True])
def test_the_uncharged_replan_carries_what_is_held_unchanged(held, phased):
    run, planner = replan(held, changed("001", dependsOn=["002"]),
                          phases=[REVIEWED, phase("two")] if phased else None)
    record = run.root / REVIEWED["records"][0]
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text("{}")
    before = {t["id"]: t for t in run.doc["tasks"]}
    asked = run.doc["petitions"], run.doc["rulings"]
    plans: list[dict] = []      # the one write that delivers the new plan
    write = run.sup.run.write_tasks
    run.sup.run.write_tasks = lambda doc: (write(doc), plans.append(
        json.loads(json.dumps(doc))) if "020" in run.statuses() else None)
    left(run)

    # planning was told what to list, and nobody was asked
    [prompt] = planner.prompts
    shown = json.loads(re.search(r"must keep\n.*?```json\n(.*?)\n```", prompt,
                                 re.S).group(1))
    assert [t["id"] for t in shown] == KEPT
    assert PETITION in prompt and RULING in prompt and not run.parks
    assert run.sup.run.read_status()["approach"] == 1

    after = {t["id"]: t for t in plans[0]["tasks"]}
    assert set(after) == {*KEPT, *LINKS, "020"}
    for tid in (*KEPT, *LINKS):
        was, now = dict(before[tid]), dict(after[tid])
        assert now.pop("dependsOn", []) == (["002"] if tid == "001" else [])
        was.pop("dependsOn")
        if tid == "004-b":      # it waited behind a task that is gone
            was = {k: v for k, v in was.items() if "deferred" not in k}
        for baseline in {"criteriaFingerprint", "criteriaOfRecord"} - set(was):
            now.pop(baseline, None)     # the worker's pass before the replan
        assert now == was
    assert (run.doc["petitions"], run.doc["rulings"]) == asked
    assert run.finding_open()
    if phased:
        one, two = run.doc["phases"]
        assert one == {**REVIEWED, "title": "new one"}
        assert (two["gate"], two["rounds"]) == ("closed", 0)
        assert record.exists()


def test_the_replan_after_a_second_graph_fault_keeps_them_too(held):
    """Row 6: a bare answer replans the same approach once more, and no petition
    is closed by it."""
    run, planner = replan(held, without("001"), sound)
    run.sup.run.update_status(graphFaultApproaches=[1])
    with pytest.raises(Died):
        run.drive(lambda status: run.cli("answer", run.id))
    [first, second] = planner.prompts
    assert "must keep" in first and "task '001' is not in the proposal" in second
    assert run.row("001")["status"] == "petitioned"
    assert [p["state"] for p in run.doc["petitions"]] == ["open"]


def order(*ids, **work):
    """The phases `ids`, in this order; `work` puts one more task into each
    phase that it names. The held tasks stay in phase one, and no task waits
    for another."""
    def change(doc):
        doc["tasks"][-1].pop("dependsOn")
        doc["phases"] = [{"id": p, "title": f"new {p}"} for p in ids]
        doc["tasks"] += [{"id": tid, "title": "more", "phase": p,
                          "successCriteria": "it works"}
                         for p, tid in work.items()]
        if "two" not in ids:
            doc["tasks"] = [t for t in doc["tasks"] if t.get("phase") in ids]
    return change


@pytest.mark.parametrize("gate", ["closed", "passed"])
@pytest.mark.parametrize("bad,said", [
    (order("two", "one"), ["comes after 'two'", "is the last phase"]),
    (order("two", "one", "three", three="021"), ["comes after 'two'"]),
    (order("new", "one", "two", new="021"), ["comes after 'new'"]),
    (order("new", "one", new="021"), ["comes after 'new'", "is the last phase"])],
    ids=["reversed", "moved", "new first", "renamed first"])
def test_a_new_plan_keeps_the_place_of_a_gate_that_holds_work_back(
        held, bad, said, gate):
    """R2.5, "with their phase gates": a gate that stands after the work that
    it held back, or nowhere, is no gate."""
    run, planner = replan(held, bad, sound, phases=[
        {**REVIEWED, "gate": gate}, phase("two")])
    left(run)
    first, second = planner.prompts
    assert "The phases now, in order: one, two." in first
    [violation] = run.events("contract.violation")
    [found] = violation["errors"]
    assert found.startswith("phase 'one' ") and found in second
    for part in [*said, PETITION]:
        assert part in found
    assert [p["id"] for p in run.doc["phases"]] == ["one", "two"]


def test_no_work_of_a_later_phase_starts_before_the_kept_gate(held):
    """Whatever follows phase one in the new plan waits for it, and the gate
    asks what it asked before, with what the new plan adds."""
    focused = order("one", "three", "two", three="021")

    def change(doc):
        focused(doc)
        doc["phases"][0]["reviewFocus"] = "and the import"
    run, _ = replan(held, change, phases=[
        {**REVIEWED, "reviewFocus": "the export"}, phase("two")])
    left(run)
    one, *later = run.doc["phases"]
    assert one["reviewFocus"] == "the export\nand the import"
    assert (one["gate"], [p["id"] for p in later]) == ("closed", ["three", "two"])
    assert state.later_phase_ids(run.doc["phases"]) == {"two", "three"}
    assert state.phase_review_dispatchable(
        {**run.doc, "tasks": [{**t, "status": "validated"}
                              for t in run.doc["tasks"]]}, "one")
    [started] = [t for t in run.doc["tasks"] if t["status"] == "in-progress"]
    assert started["phase"] == "one"


def test_phases_ahead_of_a_kept_gate_may_go_and_the_last_has_none(held):
    """Only a gate is kept in its place: the last phase has none."""
    rows = [{**t, "phase": "two"} for t in faulty()]
    rows += [task("zero-1", "validated", phase="zero"),
             task("one-1", "validated", phase="one")]
    run = held(rows, phases=[phase("zero"), phase("one"), phase("two")])
    guard = PlanGuard(run.sup.run)

    def lost(*ids):
        return [f for f in guard.proposal_findings(
            {"tasks": [], "phases": [{"id": p} for p in ids]})
            if f.startswith("phase")]
    assert lost("one", "two") == lost("new", "two") == lost("two", "new") == []
    doc = run.doc
    for t in doc["tasks"]:
        t["phase"] = "one"
    guard = PlanGuard(run.sup.run, doc)
    assert lost("zero", "one", "two") == lost("one", "new") == lost(
        "one", "zero") == []
    assert len(lost("two", "zero", "one")) == 1


@pytest.mark.parametrize("new_work,gate", [(False, "passed"), (True, "closed")])
def test_a_passed_gate_stays_passed_unless_new_work_is_behind_it(
        held, new_work, gate):
    def into_one(doc):
        doc["tasks"] += [{"id": "021", "title": "more", "phase": (
            "one" if new_work else "two"), "successCriteria": "it works"}]
    run, _ = replan(held, into_one, phases=[
        {**REVIEWED, "gate": "passed"}, phase("two")])
    left(run)
    assert [p["gate"] for p in run.doc["phases"]] == [gate, "closed"]


def test_planning_may_not_use_the_id_of_a_finished_link(held):
    def reuse(doc):
        doc["tasks"][-1]["id"] = "004"
    run, _ = replan(held, reuse, sound)
    left(run)
    [violation] = run.events("contract.violation")
    assert "task '004' has other successCriteria" in violation["errors"][0]
    assert run.row("004")["status"] == "superseded"


def test_the_peer_plan_review_is_told_what_planning_may_not_change(held):
    asked: list[str] = []

    def peer(sup, prompt=""):
        asked.append(prompt)
        return ok({"verdict": "approved"})

    run, _ = replan(held, sound, script={"plan_review": [peer]},
                    peer_plan_review=True)
    left(run)
    assert "Tasks that this plan had to keep" in asked[0]
    assert ", ".join(KEPT) in asked[0]


def test_a_plan_with_nothing_held_gets_no_word_about_it(held):
    run = held([task("001")])
    doc = run.doc
    doc["petitions"] = doc["rulings"] = []
    run.sup.run.write_tasks(doc)
    state.cure_lineage_path(run.root).unlink()
    guard = PlanGuard(run.sup.run)
    assert (guard.prompt(), guard.review_note()) == ("", "")
    assert guard.carry_into({"tasks": []}) is False


# -- the supervisor's replan --------------------------------------------------------

def parked_with_a_petition(held):
    """Parks on 003 behind the failed 002, with P1 open on 001."""
    run = held([task("001", "petitioned"), task("002", "failed"),
                task("003", "pending", "002")],
               {"review": [judge], "planning": [fresh_plan]},
               max_approaches=1)
    doc = run.doc
    # an obligation that names a task which the next plan holds too
    doc["petitions"] = [petition(obligation="task 001: it opens offline")]
    doc["rulings"] = []
    run.sup.run.write_tasks(doc)
    return run


def fresh_plan(sup, prompt=""):
    asked_to_plan.append(PlanGuard(sup.run).prompt())
    atomic_write_json(sup.run.root / "plan-proposal.json", {
        "version": 1, "tasks": [{"id": "001", "title": "other work",
                                 "successCriteria": "it exists"}]})
    return ok({"proposal_path": "plan-proposal.json", "summary": "planned"})


asked_of_the_judge: list[str] = []
asked_to_plan: list[str] = []


def judge(sup, prompt=""):
    asked_of_the_judge.append(prompt)
    return ok({"verdict": "verified"})


@pytest.mark.parametrize("dies", [None, "_close_petitions_by_replan",
                                  "_write_composite_prd"])
def test_an_answered_replan_closes_the_open_petitions_and_names_them(held, dies):
    run = parked_with_a_petition(held)
    asked_of_the_judge.clear()
    asked_to_plan.clear()
    said: list[str] = []
    named = ("closes the open petitions P1 (task 001: it opens offline) and no "
             "finding, for none is open")

    def supervisor(status):
        [*_, command] = status["inputQuestion"]["commands"]
        assert command["command"] == "ralphctl answer parked-run --replan"
        assert named in command["effect"]
        assert named in run.cli("status", run.id)
        said.append(run.run_printed(command["command"]))

    def dead(*_):
        raise LeftParked

    if dies:
        setattr(run.sup, dies, dead)
        assert run.drive(supervisor) is None
        run.restart()
        assert run.drive() == "succeeded"
    else:
        assert run.drive(supervisor) == "succeeded"

    assert named in said[0]
    [answered] = run.events("input.answered")
    assert answered["closedPetitions"] == [
        {"id": "P1", "task": "001", "obligation": "task 001: it opens offline"}]
    for doc in (run.doc, json.loads(
            (run.root / "approaches/01/tasks.json").read_text())):
        assert [(p["id"], p["state"]) for p in doc["petitions"]] == [
            ("P1", "replanned")]
    assert run.statuses() == {"001": "completed"}
    assert run.sup.run.read_status()["approach"] == 2
    assert asked_to_plan == [""]       # the next plan is free of them
    assert asked_of_the_judge
    assert all("it opens offline" not in p for p in asked_of_the_judge)


def test_a_replan_at_a_findings_park_names_the_petitions_beside_the_findings(held):
    # the petition is on a task of the next phase, so it holds up no review
    run = held([task("001", "petitioned", phase="two"), task("002", phase="one")],
               {"review": [rejecting("review", FINDING)],
                "planning": [fresh_plan]}, phases=[phase("one"), phase("two")],
               cure_pass_ceiling=0, max_approaches=1)
    doc = run.doc
    doc["rulings"] = []
    run.sup.run.write_tasks(doc)
    state.cure_lineage_path(run.root).unlink()
    said: list[str] = []

    def supervisor(status):
        question = status["inputQuestion"]
        assert question["trigger"] == "cure_rounds_spent"
        said.append(question["commands"][-1]["effect"])
        said.append(run.cli("answer", run.id, "--replan"))

    assert run.drive(supervisor) == "succeeded"

    for text in said:
        assert ("closes the open petitions P1 (task 001: it opens offline) and "
                "the open findings F1 (requirement A)") in text
    assert [p["state"] for p in run.doc["petitions"]] == ["replanned"]
    assert run.sup.run.read_status()["approach"] == 2
