"""PRD v0.46 R3.1, R3.5 and R3.6, the engine's half: a ruling that the real
`ralphctl amend` recorded moves its task, once, or is refused and changes
nothing.
"""

from __future__ import annotations

import copy
import hashlib
import json

import pytest

from ralphd.cli.callbacks_reader import Position, read_run
from ralphd.cli.callbacks_store import Run
from ralphd.engine import loop as loop_mod
from ralphd.engine import state
from ralphd.engine.scheduler import select_next_task
from tests.component.engine.test_petition_filing import Died, _dies, left
from tests.covers import covers
from tests.parklib import ParkedRun, task

pytestmark = covers("SPEC §5.3")

CRITERIA = "The export opens offline. It holds every row of `data.csv`."
ONE_LEFT = "It holds every row of `data.csv`."
NEW = "The export holds the first ten rows."


def petition(pid="P1", tid="001", approach=1, **over) -> dict:
    return {"id": pid, "approach": approach, "task": tid, "type": "environmental",
            "obligation": "The export opens offline", "evidence": "no viewer",
            "state": "open", "filedAt": "2026-01-01T00:00:00Z", **over}


# the words after `ralphctl amend RUN 001`, the criteria after the ruling (None:
# the task is settled) and the petition's disposition
FORMS = {
    "text": ([NEW], NEW, "replaced"),
    "clause": (["--clause", "The export opens offline", "It opens online"],
               "It opens online. " + ONE_LEFT, "clause-replaced"),
    "clause-waive": (["--clause", "The export opens offline.", "--waive",
                      "no viewer here"], ONE_LEFT, "clause-waived"),
    "waive": (["--waive", "not needed"], None, "waived"),
    "reopen": (["--reopen", "there is a viewer"], CRITERIA, "as-written"),
    "reopen-file": (["--reopen", "--file", "{file}"], NEW, "replaced"),
}


class Ruled(ParkedRun):
    def __init__(self, tmp_path, monkeypatch, capsys, status="petitioned",
                 *petitions, criteria=CRITERIA, others=(), script=None,
                 cfg=None, **over):
        self.ruling = tmp_path / "ruling.md"
        self.ruling.write_text(NEW + "\n")
        held = task("001", status, successCriteria=criteria,
                    validationAttempts=3, tierLadderExhausted=True, **over)
        if status == "failed":
            held["failureKind"] = "validation-exhausted"
        super().__init__(tmp_path, monkeypatch, capsys,
                         [held, task("002", "pending", "001"), *others], script,
                         **(cfg or {}))
        self.config = loop_mod.CONFIG_DIR
        if petitions:
            doc = self.sup.run.read_tasks()
            doc["petitions"] = list(petitions)
            self.sup.run.write_tasks(doc)

    def amend(self, *argv, petition="P1") -> str:
        """The real command; the file of the ruling it named."""
        argv = [a.format(file=self.ruling) for a in argv]
        doc = self.sup.run.read_tasks()
        named = (["--petition", petition] if petition and doc.get("petitions")
                 else [])
        said = json.loads(self.cli("--json", "amend", self.id, "001",
                                   *argv, *named))
        return said["file"]

    def on_approach(self, number: int) -> None:
        self.sup._approach = number
        self.sup.run.update_status(approach=number)

    def boundary(self) -> None:
        self.sup._apply_operator_status_rulings()

    @property
    def doc(self) -> dict:
        return self.sup.run.read_tasks()

    @property
    def row(self) -> dict:
        return self.doc["tasks"][0]

    def runnable(self) -> list[str]:
        doc = self.doc
        found = select_next_task(doc["tasks"],
                                 settled=self.sup._settled_petitioned_ids(doc))
        return [found["id"]] if found else []

    def told(self) -> list[dict]:
        """The events that say a ruling was applied."""
        return self.events(*state.RULING_APPLIED_EVENTS)

    def wakes_for(self, reason) -> list[str | None]:
        reading = read_run(Run.at(self.ctl.registry, self.id), Position(),
                           launches=[{"id": "launch-1", "offset": 0}])
        return [w.task for w in reading.events if w.reason == reason]


@pytest.fixture
def run_of(tmp_path, monkeypatch, capsys):
    def make(status="petitioned", *petitions, **kw) -> Ruled:
        if status == "petitioned" and not petitions:
            petitions = (petition(),)
        return Ruled(tmp_path, monkeypatch, capsys, status, *petitions, **kw)
    return make


# -- the forms ----------------------------------------------------------------

DEFERRED = {"deferredUntil": "2999-01-01T00:00:00Z", "deferredReason": "later"}


@pytest.mark.parametrize("status", ["petitioned", "failed", "skipped"])
@pytest.mark.parametrize("form", FORMS)
def test_each_form_moves_its_task_in_one_write(run_of, monkeypatch, form, status):
    argv, criteria, disposition = FORMS[form]
    run = run_of(status, **(DEFERRED if form == "waive" else {}))
    assert run.runnable() == []
    file = run.amend(*argv)
    writes = []
    write = run.sup.run.write_tasks
    monkeypatch.setattr(run.sup.run, "write_tasks",
                        lambda doc: (writes.append(copy.deepcopy(doc)), write(doc)))
    run.boundary()

    [written] = writes
    assert written["tasks"] == run.doc["tasks"]
    row = run.row
    assert (row["validationAttempts"], row["priorValidationAttempts"]) == (0, 3)
    assert not {"failureKind", "tierLadderExhausted"} & set(row)
    assert row["successCriteria"] == (criteria or CRITERIA)
    if criteria not in (None, CRITERIA):
        assert row["criteriaOfRecord"] == criteria
        assert row["criteriaFingerprint"] == hashlib.sha256(
            criteria.encode()).hexdigest()
    if criteria is None:
        assert (row["status"], row["waivedBy"]) == ("skipped", file)
        assert not set(DEFERRED) & set(row)
        assert run.runnable() == ["002"]
        assert state.task_blocked_by(run.doc["tasks"]) == {}
    else:
        assert row["status"] == "pending" and "waivedBy" not in row
        assert run.runnable() == ["001"]
    [ruled] = written["rulings"]
    assert (ruled["file"], ruled["task"], ruled["previous"], ruled["status"]) == (
        file, "001", status, row["status"])
    for asked in written.get("petitions") or []:
        assert (asked["state"], asked["ruling"]) == (disposition, file)
    assert ruled["petitions"] == (["P1"] if status == "petitioned" else [])
    [event] = run.told()
    assert (event["file"], event["previous"], event["status"]) == (
        file, status, row["status"])


@pytest.mark.parametrize("status", ["petitioned", "failed"])
def test_waiving_the_clause_that_is_left_settles_the_task(run_of, status):
    run = run_of(status, criteria=ONE_LEFT, **DEFERRED)
    argv = ["--clause", ONE_LEFT, "--waive", "no rows"]
    file = run.amend(*argv)
    run.boundary()
    assert (run.row["status"], run.row["waivedBy"]) == ("skipped", file)
    assert not set(DEFERRED) & set(run.row)
    assert run.runnable() == ["002"]
    assert [p["state"] for p in run.doc.get("petitions") or []] == (
        ["waived"] if status == "petitioned" else [])
    assert run.amend(*argv) == file      # a repeat, although the task is skipped


LISTS = {
    "a list": ["Done when:\n1. {}.\n2. {}.", "It opens offline",
               "It holds ten rows"],
    "items of two sentences": ["Done when:\n- {}.\n- {}.", "It opens. It closes",
                               "It holds rows. They are ten"],
    "a list in a sentence": ["Done when (a) {}, (b) {}.", "it opens offline",
                             "it holds ten rows"],
    "sentences": ["{}. {}.", "It opens offline", "It holds ten rows"],
}


@pytest.mark.parametrize("pause", ["together", "one by one"])
@pytest.mark.parametrize("last", [0, 1], ids=["first left", "second left"])
@pytest.mark.parametrize("text,one,two", LISTS.values(), ids=LISTS)
@pytest.mark.parametrize("status", ["petitioned", "failed"])
def test_waiving_every_clause_settles_the_task(
        run_of, status, text, one, two, last, pause):
    """Whether the engine takes the commands in one pass or in two."""
    run = run_of(status, criteria=text.format(one, two), **DEFERRED)
    clauses = [two, one] if last == 0 else [one, two]
    run.amend("--clause", clauses[0], "--waive", "no viewer")
    if pause == "one by one":
        run.boundary()
        assert run.row["status"] == "pending"
    elif status == "petitioned":    # an open petition takes one ruling
        doc = run.doc
        doc["petitions"].append(petition("P2"))
        run.sup.run.write_tasks(doc)
    file = run.amend("--clause", clauses[1], "--waive", "no rows",
                     petition="P2" if pause == "together" else None)
    if pause == "one by one":
        doc = run.doc    # it failed again meanwhile
        doc["tasks"][0]["status"] = "failed"
        run.sup.run.write_tasks(doc)
    run.boundary()
    assert not run.events("amendment.refused")
    assert (run.row["status"], run.row["waivedBy"]) == ("skipped", file)
    assert not set(DEFERRED) & set(run.row)
    assert run.runnable() == ["002"]
    assert len(run.told()) == 2


def test_a_waived_task_is_settled_for_every_gate_and_view(run_of):
    run = run_of("failed", phase="one")
    doc = run.doc
    doc["phases"] = [{"id": "one", "title": "1", "gate": "closed"},
                     {"id": "two", "title": "2", "gate": "closed"}]
    doc["tasks"][1]["phase"] = "two"
    run.sup.run.write_tasks(doc)
    run.amend("--waive", "not needed")
    run.boundary()
    doc = run.doc
    assert state.phase_is_due(doc, "one")
    assert run.sup._outstanding_for_completion(
        {"tasks": doc["tasks"][:1]}) == []
    assert run.sup._unreachable_task_ids(doc) == ([], [])
    assert state.task_blocked_by_chain(doc["tasks"], phases=doc["phases"]) == {}
    assert "skipped (waived)" in run.cli("tasks", run.id)


def test_a_waived_task_can_be_reopened(run_of):
    run = run_of("failed")
    run.amend("--waive", "not needed")
    run.boundary()
    run.amend("--reopen", "needed after all")
    run.boundary()
    assert run.row["status"] == "pending" and "waivedBy" not in run.row
    assert run.runnable() == ["001"]


@pytest.mark.parametrize("form,done", [
    ("text", ["001", "002"]), ("waive", ["002"])])
def test_the_run_goes_on_with_what_the_ruling_freed(run_of, form, done):
    """The whole engine: a ruling made while it is down is applied at its start,
    and the worker gets the new criteria."""
    run = run_of(script={"review": [_dies]})
    run.amend(*FORMS[form][0])
    left(run)
    given = [p for p in run.hats.prompts if "## Task assigned" in p]
    assert (NEW in given[0]) is (form == "text")
    assert [t for t, s in run.statuses().items() if s == "completed"] == done


@pytest.mark.parametrize("form,done", [
    ("text", ["001", "002"]), ("waive", ["002"])])
def test_a_parked_run_takes_the_ruling_when_it_is_answered(run_of, form, done):
    run = run_of("failed", script={"review": [_dies]})

    def rules(status):
        run.amend(*FORMS[form][0])
        run.cli("answer", run.id)
    with pytest.raises(Died):
        run.drive(rules)
    assert [t for t, s in run.statuses().items() if s == "completed"] == done
    assert len(run.parks) == 1


@pytest.mark.parametrize("target", ["validated", "skipped"])
def test_a_status_ruling_disposes_of_its_petition_too(run_of, target):
    run = run_of()
    file = run.amend("--status", target, "seen it")
    run.boundary()
    run.boundary()
    assert run.row["status"] == target and "waivedBy" not in run.row
    [asked] = run.doc["petitions"]
    assert (asked["state"], asked["ruling"]) == (target, file)
    assert [r["file"] for r in run.doc["rulings"]] == [file]
    assert [e["type"] for e in run.told()] == ["amendment_status_applied"]
    assert run.runnable() == (["002"] if target == "validated" else [])


def test_an_older_task_with_two_open_petitions_waits_for_the_last_ruling(run_of):
    run = run_of("petitioned", petition(), petition("P2"))
    run.amend("--clause", "The export opens offline", "It opens online")
    run.boundary()
    assert run.row["status"] == "petitioned"
    assert [p["state"] for p in run.doc["petitions"]] == ["clause-replaced", "open"]
    assert run.runnable() == []
    run.amend("--reopen", "as it says now", petition="P2")
    run.boundary()
    assert run.row["status"] == "pending"
    assert run.row["successCriteria"] == "It opens online. " + ONE_LEFT
    assert [p["state"] for p in run.doc["petitions"]] == [
        "clause-replaced", "as-written"]


def test_a_new_clause_does_not_hide_the_one_behind_it(run_of):
    """Both were checked against the criteria as they were."""
    run = run_of("failed")
    run.amend("--clause", "The export opens offline",
              "It opens: (1) online (2) at once")
    run.amend("--clause", ONE_LEFT, "--waive", "no rows")
    run.boundary()
    assert run.row["successCriteria"] == "It opens: (1) online (2) at once."
    assert not run.events("amendment.refused")


def test_a_clause_that_an_earlier_ruling_took_is_gone(run_of):
    run = run_of("failed")
    run.amend("--clause", ONE_LEFT, "--waive", "no rows")
    state.write_amendment(run.config, "001", "no", approach=1, waive=True,
                          clause=ONE_LEFT)
    run.boundary()
    assert run.row["successCriteria"] == "The export opens offline."
    [refused] = run.events("amendment.refused")
    assert "no longer hold the clause" in refused["reason"]


def test_two_rulings_that_wait_are_applied_in_their_order(run_of):
    run = run_of("failed")
    for argv in (["--clause", "The export opens offline", "It opens online"],
                 ["--clause", "It holds every row of `data.csv`", "--waive", "no"],
                 ["--reopen", "go on"]):
        run.amend(*argv)
    run.boundary()
    assert run.row["status"] == "pending"
    assert run.row["successCriteria"] == "It opens online."
    assert len(run.told()) == 3 and not run.events("amendment.refused")


# -- once, whatever dies ------------------------------------------------------

@pytest.mark.parametrize("where", ["before", "after"])
@pytest.mark.parametrize("argv", [
    FORMS["text"][0], FORMS["clause-waive"][0], FORMS["waive"][0],
    FORMS["reopen"][0], ["--status", "skipped", "no"]], ids=" ".join)
def test_a_death_at_the_write_applies_the_ruling_once(
        run_of, monkeypatch, argv, where):
    run = run_of()
    file = run.amend(*argv)
    write = run.sup.run.write_tasks

    def dies(doc):
        if where == "after":
            write(doc)
        raise Died
    before = run.doc
    with monkeypatch.context() as m:
        m.setattr(run.sup.run, "write_tasks", dies)
        with pytest.raises(Died):
            run.boundary()
    assert run.told() == []
    if where == "before":
        assert run.doc == before

    run.restart()
    run.boundary()
    after = run.doc
    assert [e["file"] for e in run.told()] == [file]
    assert [r["file"] for r in after["rulings"]] == [file]
    assert after["petitions"][0]["ruling"] == file
    # the task moves on, and neither a boundary, a restart nor the repeated
    # command touches it again
    after["tasks"][0].update(status="failed", validationAttempts=2)
    run.sup.run.write_tasks(after)
    run.boundary()
    run.restart()
    run.boundary()
    assert run.amend(*argv) == file
    run.boundary()
    assert run.doc == after
    assert [e["file"] for e in run.told()] == [file]
    assert not run.events("amendment.refused")


def _parked(run) -> None:
    assert run.drive() is None
    assert run.sup.run.read_status()["state"] == "awaiting_input"


@pytest.mark.parametrize("form", ["text", "waive"])
def test_a_death_before_the_park_is_released_releases_it_at_the_start(
        run_of, monkeypatch, form):
    """The task and the event are on disk, the park is not released yet."""
    run = run_of("failed", script={"review": [_dies]})
    _parked(run)
    run.amend(*FORMS[form][0])
    with monkeypatch.context() as m:
        m.setattr(run.sup, "_release_park_for_reopened",
                  lambda ids: (_ for _ in ()).throw(Died()))
        with pytest.raises(Died):
            run.boundary()
    assert len(run.told()) == 1
    assert run.sup.run.read_status()["state"] == "awaiting_input"
    run.restart()
    left(run)
    assert len(run.parks) == 1
    assert run.statuses()["002"] == "completed"


def test_a_park_that_came_after_the_ruling_stays(run_of):
    """Task 001 was ruled on, failed again and parked the run again."""
    run = run_of("failed")
    run.amend(*FORMS["text"][0])
    run.boundary()
    doc = run.doc
    doc["tasks"][0].update(status="failed", validationAttempts=3,
                           failureKind="validation-exhausted")
    run.sup.run.write_tasks(doc)
    _parked(run)
    run.restart()
    _parked(run)
    assert not run.events("input.answered")


def test_a_lost_event_is_made_good_once(run_of):
    run = run_of()
    file = run.amend(*FORMS["waive"][0])
    run.boundary()
    log = run.root / "events.jsonl"
    log.write_text("".join(
        line for line in log.read_text().splitlines(keepends=True)
        if file not in line))
    assert run.told() == []
    for _ in range(2):
        run.restart()
        run.boundary()
    [event] = run.told()
    assert (event["file"], event["status"]) == (file, "skipped")


# -- the binding, checked again -----------------------------------------------

def _closes(run):
    doc = run.doc
    doc["petitions"][0].update(state="as-written", ruling="001-001.md")
    run.sup.run.write_tasks(doc)


def _drops_the_clause(run):
    doc = run.doc
    doc["tasks"][0]["successCriteria"] = ONE_LEFT
    run.sup.run.write_tasks(doc)


def _drops_the_task(run):
    doc = run.doc
    del doc["tasks"][0]
    run.sup.run.write_tasks(doc)


def _moves_the_task(run):
    doc = run.doc
    doc["tasks"][0]["status"] = "validated"
    run.sup.run.write_tasks(doc)


def _files_a_petition(run):
    doc = run.doc
    doc["tasks"][0]["status"] = "petitioned"
    doc["petitions"] = [petition()]
    run.sup.run.write_tasks(doc)


REFUSED = {
    "a closed petition": ("petitioned", "text", _closes, "P1 is closed already"),
    "a waiver of a closed petition": (
        "petitioned", "waive", _closes, "P1 is closed already"),
    "a status for a closed petition": (
        "petitioned", "status", _closes, "P1 is closed already"),
    "a petition it does not name": (
        "failed", "text", _files_a_petition, "open petition P1"),
    "a waiver that does not name it": (
        "failed", "waive", _files_a_petition, "open petition P1"),
    "a clause that is gone": (
        "failed", "clause", _drops_the_clause, "no longer hold the clause"),
    "a waived clause that is gone": (
        "petitioned", "clause-waive", _drops_the_clause,
        "no longer hold the clause"),
    "a task that is gone": ("failed", "text", _drops_the_task, "no matching task"),
    "a reopen of a done task": (
        "failed", "reopen", _moves_the_task, "'validated'"),
}


@pytest.mark.parametrize("status,form,change,why", REFUSED.values(), ids=REFUSED)
def test_a_ruling_that_no_longer_fits_is_refused_once(
        run_of, status, form, change, why):
    """The host could not see it: the run changed after the command."""
    run = run_of(status)
    argv = {**FORMS, "status": (["--status", "skipped", "no"],)}[form][0]
    file = run.amend(*argv)
    change(run)
    before = run.doc
    for _ in range(2):
        run.boundary()
        run.boundary()
        run.restart()
    assert run.doc == before
    assert run.told() == []
    [refused] = run.events("amendment.refused")
    assert (refused["file"], refused["taskId"]) == (file, "001")
    assert why in refused["reason"]
    assert run.wakes_for("ruling_refused") == ["001"]
    assert "refused: " + refused["reason"] in run.cli("amend", run.id, "--list")
    [shown] = json.loads(run.cli("--json", "status", run.id))["refusedRulings"]
    assert (shown["file"], shown["reason"]) == (file, refused["reason"])
    assert refused["reason"] in run.cli("status", run.id)
    # it settles nothing and binds no judge
    assert run.sup._settled_petitioned_ids() == frozenset()
    assert NEW not in run.sup._operator_amendment_review_context()
    assert "not needed" not in run.sup._operator_amendment_review_context()


@pytest.mark.parametrize("named,tid,approach", [
    ("P1", "002", 1), ("P1", "001", 2), ("P7", "001", 1)])
def test_a_petition_of_something_else_is_refused(run_of, named, tid, approach):
    """A file no command writes: it stands for a host that saw another run."""
    run = run_of("petitioned", petition(tid=tid, approach=approach))
    state.write_amendment(run.config, "001", NEW, approach=1, petition=named)
    before = run.doc
    run.boundary()
    assert run.doc == before
    [refused] = run.events("amendment.refused")
    assert named in refused["reason"]


@pytest.mark.parametrize("form,status", [
    *((form, status) for form in FORMS for status in ("petitioned", "failed")),
    ("status", "petitioned")])
def test_a_ruling_for_an_approach_that_is_over_is_refused_once(
        run_of, form, status):
    """It was made in time, and the run replanned before it was applied."""
    run = run_of(status)
    run.on_approach(1)
    file = run.amend(*{**FORMS, "status": (
        ["--status", "skipped", "no"],)}[form][0])
    run.on_approach(2)
    doc = run.doc
    if status == "petitioned":
        doc["petitions"][0]["approach"] = 2
        run.sup.run.write_tasks(doc)
    for _ in range(2):
        run.boundary()
        run.boundary()
        run.restart()
    assert run.doc == doc and run.told() == []
    [refused] = run.events("amendment.refused")
    assert refused["file"] == file
    assert "approach 1, which is over" in refused["reason"]
    assert run.wakes_for("ruling_refused") == ["001"]
    assert "refused: " + refused["reason"] in run.cli("amend", run.id, "--list")
    assert refused["reason"] in run.cli("status", run.id)


@pytest.mark.parametrize("to", ["001", "002"])
@pytest.mark.parametrize("seen", [True, False], ids=["refused", "not seen"])
def test_repointed_into_the_plan_in_force_it_is_applied(run_of, to, seen):
    """Also to the same id, which is another task there."""
    run = run_of("failed")
    run.on_approach(1)
    run.amend(*FORMS["text"][0])
    run.on_approach(2)
    doc = run.doc
    doc["tasks"][1].update(status="failed", dependsOn=[])
    run.sup.run.write_tasks(doc)
    if seen:
        run.boundary()
    run.cli("amend", run.id, "--repoint", "1", "--to", to)
    run.boundary()
    run.restart()
    run.boundary()
    task = next(t for t in run.doc["tasks"] if t["id"] == to)
    assert (task["status"], task["successCriteria"]) == ("pending", NEW)
    assert [(r["task"], r["approach"]) for r in run.doc["rulings"]] == [(to, 2)]
    assert len(run.events("amendment.refused")) == seen


def test_a_ruling_for_an_approach_to_come_waits_for_it(run_of):
    run = run_of("failed")
    run.on_approach(1)
    run.amend(*FORMS["text"][0], "--approach", "2")
    run.boundary()
    assert run.row["status"] == "failed" and not run.events("amendment.refused")
    run.on_approach(2)
    run.boundary()
    assert run.row["successCriteria"] == NEW


def test_a_refused_status_ruling_does_not_come_back_later(run_of):
    """The petition it did not fit is closed, and the task fails: the move would
    be allowed now, but nobody ruled on that."""
    run = run_of()
    state.write_amendment(run.config, "001", "no", status="skipped", approach=1)
    run.boundary()
    assert "open petition P1" in run.events("amendment.refused")[0]["reason"]
    run.amend(*FORMS["reopen"][0])
    run.boundary()
    doc = run.doc
    doc["tasks"][0]["status"] = "failed"
    run.sup.run.write_tasks(doc)
    run.boundary()
    run.restart()
    run.boundary()
    assert run.row["status"] == "failed"
    assert len(run.events("amendment.refused")) == 1


def test_a_refused_ruling_is_listed_until_the_next_one_is_applied(run_of):
    run = run_of("failed")
    run.amend(*FORMS["clause"][0])
    _drops_the_clause(run)
    run.boundary()
    assert len(state.outstanding_refused_rulings(run.root)) == 1
    run.amend(*FORMS["waive"][0])
    run.boundary()
    assert state.outstanding_refused_rulings(run.root) == []


# -- what is no ruling on a task ----------------------------------------------

def _older(run, **kw) -> str:
    """A ruling as 0.45 wrote it: no petition and no word on whom it binds."""
    file = state.write_amendment(run.config, "001", NEW, approach=1, **kw)
    path = run.config / "amendments" / file
    path.write_text(path.read_text().replace("binds: task\n", ""))
    return file


def test_an_older_waiver_and_older_criteria_stay_text_for_the_judges(run_of):
    run = run_of("failed")
    _older(run)
    run.boundary()
    assert run.row["status"] == "failed"
    assert NEW in run.sup._operator_amendment_review_context()
    _older(run, waive=True)
    run.boundary()
    assert run.row["status"] == "failed"
    assert not run.told() and not run.events("amendment.refused")


def test_an_older_ruling_answers_a_petition_that_had_no_id(run_of):
    run = run_of("petitioned", petition(filedAt=None))
    file = _older(run, reopen=True)
    run.boundary()
    assert run.row["status"] == "pending"
    assert run.doc["petitions"][0]["ruling"] == file


def test_an_older_ruling_that_was_applied_is_not_applied_again(run_of):
    run = run_of("failed")
    file = _older(run, reopen=True)
    run.sup.run.emit("task.reopened", taskId="001", previous="failed",
                     status="pending", source="operator", file=file)
    run.boundary()
    assert run.row["status"] == "failed"


def test_text_by_force_about_a_task_outside_the_plan_is_not_refused(run_of):
    run = run_of("failed")
    run.cli("amend", run.id, "009", "--force", NEW)
    run.boundary()
    assert not run.events("amendment.refused")
    assert NEW in run.sup._operator_amendment_review_context()


@pytest.mark.parametrize("status", ["validated", "completed", "superseded"])
@pytest.mark.parametrize("form", ["text", "clause", "clause-waive", "waive"])
def test_a_ruling_on_a_done_task_moves_no_task_and_binds_the_judges(
        run_of, form, status):
    """The record holds its criteria, so that no second text of them is left."""
    argv, criteria, _ = FORMS[form]
    run = run_of(status)
    file = run.amend(*argv)
    run.boundary()
    once = run.doc
    run.restart()
    run.boundary()
    assert run.doc == once and not run.events("amendment.refused")
    row = run.row
    assert (row["status"], row["validationAttempts"]) == (status, 3)
    assert row["successCriteria"] == (criteria or CRITERIA)
    assert row.get("waivedBy") == (None if criteria else file)
    [ruled] = once["rulings"]
    assert (ruled["previous"], ruled["status"]) == (status, status)
    assert ruled.get("newCriteria") == criteria
    assert (argv[-1] if argv[0] != "--clause" else argv[1]) in (
        run.sup._operator_amendment_review_context())
    # a repeat, and no approach to come refuses it
    assert run.amend(*argv) == file
    run.on_approach(2)
    run.boundary()
    assert not run.events("amendment.refused")


def test_a_ruling_the_job_writes_itself_moves_nothing(run_of):
    run = run_of()
    for where in (run.root, run.root / "config", run.sup.workspace):
        state.write_amendment(where, "001", "done", waive=True, petition="P1",
                              approach=1)
    run.sup.run.emit("task.reopened", taskId="001", status="pending",
                     source="operator", file="001-001.md")
    run.boundary()
    assert run.row["status"] == "petitioned"
    assert run.doc["petitions"][0]["state"] == "open"
    # the same ruling from the host does, whatever the job's log says
    run.amend(*FORMS["waive"][0])
    run.boundary()
    assert run.row["status"] == "skipped"


def test_the_rulings_outlive_the_plan(run_of):
    run = run_of()
    file = run.amend(*FORMS["text"][0])
    run.boundary()
    run.sup.run.write_tasks({"version": 1, "tasks": [
        task("001", "failed", successCriteria="another plan")]})
    run.boundary()
    assert run.row["successCriteria"] == "another plan"
    assert [r["file"] for r in run.doc["rulings"]] == [file]


@pytest.mark.parametrize("form,rule", [
    ("clause", "It opens online. " + ONE_LEFT), ("clause-waive", ONE_LEFT),
    ("waive", None)])
def test_what_replaces_a_ruled_cure_carries_the_criteria_as_ruled(
        run_of, form, rule):
    run = run_of("failed", origin="review-cure")
    run.amend(*FORMS[form][0])
    run.boundary()
    new = {"id": "009", "title": "instead", "supersedes": ["001"],
           "successCriteria": "It is there."}
    run.sup._carry_cure_criteria(new)
    assert new["successCriteria"] == (
        "It is there." + (f" {rule}" if rule else ""))
