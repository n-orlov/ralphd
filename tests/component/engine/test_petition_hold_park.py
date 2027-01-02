"""PRD v0.46 R1 row 2, R1.5, R2.6 and R4.8: a run with nothing left to do but
petitioned tasks and what waits behind them parks once. The question has one
`ralphctl amend` for each petition, no judge is asked about any, and no review
starts while one is open.

What 7 days at this park change is in `test_parks_do_not_lapse.py`."""

from __future__ import annotations

import json
import shlex
from datetime import UTC, datetime

import pytest

from ralphd.cli import callbacks_reader
from ralphd.cli.callbacks_store import Run
from ralphd.engine import petitions
from tests.component.engine.test_petition_filing import (
    Died,
    _die_before_write,
    _dies,
    left,
)
from tests.covers import covers
from tests.parklib import (
    ParkedRun,
    commands_of,
    completing_worker,
    ok,
    reply,
    task,
)

pytestmark = covers("SPEC §5.3")

AMEND = 'ralphctl amend parked-run {} "<new criteria>" --petition {}'
ANSWER = "ralphctl answer parked-run"


def petitions_about(*tids, evidence="there is no device", then=completing_worker):
    """A worker that petitions about each of `tids` and does the other tasks."""
    def worker(sup, prompt=""):
        doing = [t["id"] for t in sup.run.read_tasks()["tasks"]
                 if t["status"] == "in-progress"]
        if doing and doing[0] in tids:
            return ok({"verdict": "no_verdict", "petition": {
                "obligation": f"task {doing[0]} works", "type": "environmental",
                "evidence": evidence}})
        return then(sup, prompt)
    return worker


def verifies(sup, prompt=""):
    [tid] = [t["id"] for t in sup.run.read_tasks()["tasks"]
             if t["status"] == "awaiting-validation"][:1]
    return ok({"verdict": "verified", "task_id": tid})


@pytest.fixture
def run_of(tmp_path, monkeypatch, capsys):
    def make(*tasks, script=None, where=".", phases=None, **cfg) -> ParkedRun:
        (tmp_path / where).mkdir(exist_ok=True)
        run = ParkedRun(tmp_path / where, monkeypatch, capsys, list(tasks), {
            "review": [_dies], "verdict_gate": [_dies], "verify": [verifies],
            **(script or {})}, **cfg)
        if phases:
            run.sup.run.write_tasks({**run.sup.run.read_tasks(), "phases": [
                {"id": p, "title": p, "gate": "closed"} for p in phases]})
        return run
    return make


def calls(run: ParkedRun) -> list[tuple]:
    """Each wake that asks for something, with the ids it names."""
    reading = callbacks_reader.read_run(
        Run.at(run.ctl.registry, run.id), callbacks_reader.Position(),
        launches=[{"id": "launch-1", "offset": 0}])
    return [(w.reason, w.task, w.items) for w in reading.events
            if w.type == "input_needed"]


def rule(run, text="it works on the desk") -> None:
    """Every `amend` that the standing question prints, then its `answer`."""
    question = run.sup.run.read_status()["inputQuestion"]
    for command in commands_of(question):
        if command.startswith("ralphctl amend"):
            run.run_printed(command, new_criteria=text)
    run.run_printed(ANSWER)


# -- one park, one question ------------------------------------------------------

@pytest.mark.parametrize("vigilant", [False, True])
def test_one_question_has_one_amend_for_each_petition(run_of, vigilant):
    """005 is verified while the first petition is open: nobody judges it."""
    run = run_of(
        task("001"), task("005"), task("002"), task("003", "pending", "001"),
        task("004", "pending", "003", "002"), vigilant=vigilant,
        peer_verdict_gate=True, script={"worker": [petitions_about("001", "002")]})
    printed: list[str] = []
    assert run.drive(lambda s: (printed.append(run.cli("status", run.id)),
                                run.run_printed(ANSWER))) is None

    assert set(run.hats.phases_seen) == {"worker", *(["verify"] * vigilant)}
    first, again = (park["inputQuestion"] for park in run.parks)
    for question in (first, again):       # the answer alone settles nothing
        assert (question["kind"], question["expiresAt"]) == ("petition_hold", None)
        assert commands_of(question) == [
            AMEND.format("001", "P1"), AMEND.format("002", "P2"), ANSWER]
        assert [(h["taskId"], h["petition"]["id"], h["dependents"])
                for h in question["heldTasks"]] == [
            ("001", "P1", ["003", "004"]), ("002", "P2", ["004"])]
    for said in (*commands_of(first), "there is no device", "task 001 works",
                 "task 001 is petitioned (P1); behind it wait 003, 004"):
        assert said in first["text"] and said in printed[0]
    assert calls(run) == [("petition", "001", ()),
                          *[("petition_hold", None, ("P1", "P2"))] * 2]


def test_the_printed_commands_let_the_run_finish(run_of):
    run = run_of(task("001"), task("002"), task("003", "pending", "001", "002"),
                 script={"worker": [petitions_about("001", "002")],
                         "review": [reply(verdict="verified")]})

    def rules(status):
        run.hats.handlers["worker"] = [completing_worker]
        rule(run)

    assert run.drive(rules) == "succeeded"
    assert len(run.parks) == 1
    assert set(run.statuses().values()) == {"completed"}
    assert [p["state"] for p in run.sup.run.read_tasks()["petitions"]] == [
        "replaced"] * 2


def test_a_task_id_is_quoted_for_the_shell_and_a_task_needs_no_record(run_of):
    """A petitioned task of an older run can have no petition on record."""
    run = run_of(task("a&b", "petitioned"), task("002", "pending", "a&b"))
    run.sup.run.write_tasks({**run.sup.run.read_tasks(), "petitions": []})
    assert run.drive() is None
    question = run.parks[0]["inputQuestion"]
    assert shlex.split(commands_of(question)[0]) == [
        "ralphctl", "amend", "parked-run", "a&b", "<new criteria>"]
    assert question["heldTasks"][0]["petition"] is None


# -- petitions and dead tasks together (R1.5) ---------------------------------------

def both_groups(question) -> None:
    """003 waits behind the failed 002, 004 behind the petitioned 001."""
    assert question["deadTasks"][0]["taskId"] == "002"
    assert question["waitingTasks"] == [{"taskId": "003", "behind": ["002"]}]
    [held] = question["heldTasks"]
    assert (held["taskId"], held["petition"]["id"], held["dependents"]) == (
        "001", "P1", ["004"])
    for said in ("task 003 waits behind 002",
                 "task 001 is petitioned (P1); behind it waits 004"):
        assert said in question["saw"] and said in question["text"]
    commands = commands_of(question)
    assert commands.count(AMEND.format("001", "P1")) == 1
    assert any(c.startswith("ralphctl amend parked-run 002 ") for c in commands)
    assert commands[-2:] == [ANSWER, f"{ANSWER} --replan"]
    assert "P1" in question["commands"][-1]["effect"]   # what a replan closes


PLAN = [task("001"), task("002", "failed"), task("003", "pending", "002"),
        task("004", "pending", "001")]


def test_one_park_lists_what_is_dead_and_what_is_petitioned(run_of):
    run = run_of(*PLAN, script={"worker": [petitions_about("001")]})
    assert run.drive() is None
    [park] = run.parks
    assert park["inputQuestion"]["deadEndKind"] == "unreachable"
    both_groups(park["inputQuestion"])
    assert run.hats.phases_seen == ["worker"]
    assert calls(run) == [("unreachable_tasks", None, ("P1",))]


def test_a_task_that_used_up_its_attempts_beside_a_petition_is_one_question(
        run_of):
    """The park about the spent attempts is the run's only one then, so it lists
    the petitions too."""
    run = run_of(
        task("001"), task("002", "validation-failed", validationAttempts=2),
        task("003", "pending", "002"), task("004", "pending", "001"),
        vigilant=True, script={"worker": [petitions_about("001")],
                               "verify": [reply(verdict="rejected", task_id="002",
                                                reason="it does not work")]})
    # the petition is filed first
    doc = run.sup.run.read_tasks()
    doc["tasks"][0]["status"], doc["tasks"][1]["dependsOn"] = "petitioned", []
    petitions.file_petition(doc, approach=1, task_id="001", ptype="environmental",
                            obligation="task 001 works", evidence="no device",
                            filed_at="2026-01-01T00:00:00Z")
    run.sup.run.write_tasks(doc)
    assert run.drive() is None
    [park] = run.parks
    assert park["inputQuestion"]["deadEndKind"] == "validation_exhausted"
    both_groups(park["inputQuestion"])


def test_the_attempts_park_leaves_out_petitions_while_others_can_run(run_of):
    run = run_of(task("001", "petitioned"),
                 task("002", "failed", failureKind="validation-exhausted"),
                 task("003"))
    assert run.drive() is None
    assert "heldTasks" not in run.parks[0]["inputQuestion"]


@pytest.mark.parametrize("first", ["the petition", "the failed task"])
def test_what_one_ruling_leaves_is_asked_again(run_of, first):
    run = run_of(*PLAN, script={"worker": [petitions_about("001")]})

    def rules(status):
        run.hats.handlers["worker"] = [completing_worker]
        tid, petition = (("001", ["--petition", "P1"])
                         if first == "the petition" else ("002", []))
        run.cli("amend", run.id, tid, "--reopen", *petition, "there is one now")
        assert run.sup._pause.is_set(), "a reopen releases this park"

    assert run.drive(rules) is None
    question = run.parks[1]["inputQuestion"]
    if first == "the petition":
        assert question["deadEndKind"] == "unreachable"
        assert "heldTasks" not in question
        assert run.statuses()["004"] == "completed"
    else:
        assert question["kind"] == "petition_hold"
        assert run.statuses()["003"] == "completed"


# -- the one wake of a petition that leaves nothing else to do (R4.8) -----------------

def test_the_wake_of_the_park_is_the_only_one_and_lists_the_petition(run_of):
    run = run_of(task("001"), task("002", "pending", "001"),
                 script={"worker": [petitions_about("001")]})
    assert run.drive() is None
    assert run.hats.phases_seen == ["worker"] and len(run.parks) == 1
    assert calls(run) == [("petition_hold", None, ("P1",))]
    [filed] = run.events("petition.filed")        # the record has it all the same
    assert (filed["petitionId"], filed["atPark"]) == ("P1", True)
    # a command registered later is told of the open park in the same way
    where = Run.at(run.ctl.registry, run.id)
    size = callbacks_reader.record_size(callbacks_reader.run_directory(where))
    park = callbacks_reader.open_park(where, size, now=datetime(2100, 1, 1, tzinfo=UTC))
    assert (park.reason, park.items) == ("petition_hold", ("P1",))


@pytest.mark.parametrize("plan", ["petitions", "dead tasks too"])
def test_the_one_wake_comes_wherever_the_engine_dies(run_of, plan):
    """The record of the petition, the park and their events are several writes:
    the engine dies before each in turn and is started again."""
    tasks = PLAN if plan == "dead tasks too" else [
        task("001"), task("002", "pending", "001")]
    reason = "unreachable_tasks" if plan == "dead tasks too" else "petition_hold"

    def engine(where: str, dies_at: int | None):
        run = run_of(*tasks, where=where,
                     script={"worker": [petitions_about("001")]})
        made = _die_before_write(run.sup, dies_at)
        left(run)
        return run, made

    run, made = engine("lives", None)
    assert calls(run) == [(reason, None, ("P1",))]
    start = made.index("write_tasks")           # the worker takes the task
    assert made.index("petition.filed") > made.index("input.parked") > start
    for deaths in range(start, len(made) + 1):
        run, _ = engine(str(deaths), deaths)
        run.restart()
        left(run)
        assert calls(run) == [(reason, None, ("P1",))], made[max(0,deaths-9):deaths+1]
        assert len(run.events("petition.filed")) == 1, made[:deaths]
        assert run.sup.run.read_status()["inputQuestion"]["heldTasks"]


def steers(run) -> None:
    run.sup.run.add_steering("do 001 otherwise", "steer.md")


def waives_the_dead_task(run) -> None:
    run.cli("amend", run.id, "002", "--waive", "not needed")


def pauses(run) -> None:
    run.sup._pause.clear()


@pytest.mark.parametrize("meanwhile", [steers, waives_the_dead_task, pauses])
def test_a_petition_wakes_by_itself_when_something_else_comes_first(
        run_of, meanwhile):
    """What came during the worker's turn is taken at the same boundary: the
    park, if there is one at all, comes later."""
    told = []
    made: list[ParkedRun] = []

    def worker(sup, prompt=""):
        if made[0].statuses()["001"] == "in-progress":
            meanwhile(made[0])
            return petitions_about("001")(sup, prompt)
        return looks(sup, prompt)

    def looks(sup, prompt=""):
        told.append(calls(made[0]))
        raise Died

    run = run_of(*PLAN, script={"worker": [worker], "steer": [looks]})
    made.append(run)
    left(run)
    assert (told or [calls(run)]) == [[("petition", "001", ())]]
    assert bool(told) == (meanwhile is not pauses)


def test_the_last_iteration_of_the_budget_parks_before_it_is_exhausted(run_of):
    run = run_of(task("001"), task("002", "pending", "001"),
                 script={"worker": [petitions_about("001")]},
                 iterations=2, iterations_used=1)
    assert run.drive(lambda status: rule(run)) == "exhausted"
    assert [p["inputQuestion"]["kind"] for p in run.parks] == ["petition_hold"]

    # and a resume with nothing left to spend finds the park as it was
    run = run_of(task("001"), task("002", "pending", "001"), where="again",
                 script={"worker": [petitions_about("001")]},
                 iterations=2, iterations_used=1)
    assert run.drive() is None
    run.sup.iterations_used = 2
    run.restart()
    assert run.drive() is None
    assert run.parks[1]["inputQuestion"] == run.parks[0]["inputQuestion"]


@pytest.mark.parametrize("dead", [[], PLAN[1:3]], ids=["petitions", "dead too"])
def test_long_petitions_still_wake_and_fit_their_event(run_of, dead):
    """The callbacks skip a line over 1 MiB."""
    tids = [f"{n}" for n in range(100, 140)]
    doc = {"tasks": [*dead, *(task(t, "petitioned") for t in tids)]}
    for tid in tids:
        petitions.file_petition(
            doc, approach=1, task_id=tid, obligation=f"task {tid}: " + "é" * 9000,
            ptype="environmental", evidence="\U0001f600" * 20_000,
            filed_at="2026-01-01T00:00:00Z")
    run = run_of(*doc["tasks"])
    run.sup.run.write_tasks({"version": 1, **doc})
    for p in doc["petitions"]:              # they were told of at their filing
        run.sup.run.emit("petition.filed", petitionId=p["id"], taskId=p["task"])
    assert run.drive() is None
    assert calls(run)[-1] == (
        "unreachable_tasks" if dead else "petition_hold", None,
        tuple(p["id"] for p in doc["petitions"]))
    [line] = [e for e in (run.root / "events.jsonl").read_bytes().splitlines()
              if json.loads(e)["type"] == "input.parked"]
    assert len(line) < callbacks_reader.MAX_BYTES / 2
    question = run.parks[0]["inputQuestion"]
    assert len([c for c in commands_of(question)
                if " --petition P" in c]) == len(tids)
    assert question["heldTasks"][0]["petition"]["evidence"].endswith("...")


# -- no review while one is open (R2.6) -------------------------------------------------

@pytest.mark.parametrize("vigilant", [False, True])
@pytest.mark.parametrize("phases", [None, ["one", "two"], ["zero", "one"]],
                         ids=["plan", "first phase", "last phase"])
def test_no_gate_and_no_review_starts_over_an_open_petition(
        run_of, phases, vigilant):
    """However often the park is answered without a ruling. A phase before the
    petitioned task's own is reviewed."""
    phase = {"phase": "one"} if phases else {}
    extra = [task("000", phase="zero")] if phases == ["zero", "one"] else (
        [task("009", phase="two")] if phases else [])
    run = run_of(task("001", **phase), task("002", **phase), *extra,
                 phases=phases, vigilant=vigilant, peer_verdict_gate=True,
                 script={"worker": [petitions_about("001")],
                         "review": [reply(verdict="verified")],
                         "verdict_gate": [reply(verdict="verified")]})
    answer = [lambda status: run.run_printed(ANSWER)] * 3
    assert run.drive(*answer) is None
    assert [p["inputQuestion"]["kind"] for p in run.parks] == ["petition_hold"] * 4
    judged = [e["planPhase"] for e in run.events("phase_gate.passed")]
    assert judged == (["zero"] if phases == ["zero", "one"] else [])
    assert run.hats.phases_seen.count("review") == len(judged)
    assert run.hats.phases_seen.count("verdict_gate") == len(judged)
    assert run.sup.run.read_status().get("verdict") is None


def test_only_a_ruling_closes_a_petition_and_lets_the_run_end(run_of):
    """Neither a judge's old word nor a waived finding about the same clause."""
    run = run_of(task("001"), task("002", "completed"),
                 script={"worker": [petitions_about("001")],
                         "review": [reply(verdict="verified")]})
    obligation = petitions.task_petition_obligation(task("001"))

    def says_otherwise(status):
        for about in (obligation, "task 001 works"):
            petitions.record_confirmed_adjudications(run.sup.run, [
                {"obligation": about, "adjudication": "CONFIRMED"}])
            run.sup.run.add_waiver(clause=about, finding="F1", judge="review")
        run.run_printed(ANSWER)

    def waives(status):
        run.cli("amend", run.id, "001", "--waive", "--petition", "P1",
                "not needed")
        run.run_printed(ANSWER)

    assert run.drive(says_otherwise, waives) == "succeeded"
    assert len(run.parks) == 2
    assert run.hats.phases_seen[-1] == "review"
    assert run.hats.phases_seen.count("review") == 1
