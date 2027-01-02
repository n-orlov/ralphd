"""PRD v0.46 R1, rows 3 to 6: a task that used up its validation attempts, tasks
that wait behind a failed or skipped one, and a second graph fault in one
approach park the run, and the question's own commands answer it. A first graph
fault replans and asks nobody.

Every node runs the whole job in this process (`tests/parklib.py`): the real
loop with scripted hats, the real API, the real `ralphctl`.
"""

from __future__ import annotations

import json

import pytest

from ralphd.engine import dead_end, deferral_poll, findings
from ralphd.engine.state import atomic_write_json
from tests.covers import covers
from tests.parklib import (LeftParked, ParkedRun, commands_of,
                           completing_worker, ok, reply, task)

pytestmark = covers("SPEC §4.6", reference=True)

ANSWER = "ralphctl answer parked-run"
REPLAN = f"{ANSWER} --replan"


@pytest.fixture
def parked_run(tmp_path, monkeypatch, capsys):
    def make(tasks, script=None, **cfg):
        return ParkedRun(tmp_path, monkeypatch, capsys, tasks, script, **cfg)
    return make


def rulings_on(tid: str, run: str = "parked-run") -> list[str]:
    """What a question prints for the dead task `tid` (v0.46 R3.1)."""
    return [f"ralphctl amend {run} {tid} {form}" for form in (
        '"<new criteria>"', '--reopen "<reason>"', '--waive "<reason>"')]


def repoint(sup, tid: str, *behind: str) -> None:
    doc = sup.run.read_tasks()
    next(t for t in doc["tasks"] if t["id"] == tid)["dependsOn"] = list(behind)
    sup.run.write_tasks(doc)


def test_tasks_behind_a_dead_one_park_the_run_with_its_answers(parked_run):
    run = parked_run([
        task("001", "failed", failureKind="requirement-unmet"),
        task("002", "skipped"),
        task("003", "pending", "001"),
        task("004", "pending", "003", "002"),
        task("005", "pending")])
    printed: list[str] = []

    def look_only(status):
        printed.append(run.cli("status", run.id))
        run.cli("answer", run.id)

    assert run.drive(look_only) is None

    status = run.parks[0]
    question = status["inputQuestion"]
    assert status["state"] == "awaiting_input"
    assert (question["kind"], question["deadEndKind"]) == (
        "dead_end", "unreachable")
    assert question["expiresAt"] is None
    # the independent task ran first, and no hat was asked about the rest
    assert run.hats.phases_seen == ["worker"]
    assert run.statuses()["005"] == "completed"
    # what waits, what is dead, and what the engine saw
    assert question["waitingTasks"] == [
        {"taskId": "003", "behind": ["001"]},
        {"taskId": "004", "behind": ["001", "002"]}]
    assert question["deadTasks"] == [
        {"taskId": "001", "status": "failed", "failureKind": "requirement-unmet"},
        {"taskId": "002", "status": "skipped"}]
    for fact in ("task 001 is failed (requirement-unmet)", "task 002 is skipped",
                 "task 003 waits behind 001", "task 004 waits behind 001, 002"):
        assert fact in question["saw"]
        assert fact in question["text"]
        assert fact in printed[0]
    # each dead task can be ruled on; the steer names each edge to a dead one
    *rulings, steer, answer, replan = commands_of(question)
    assert rulings == [*rulings_on("001"), *rulings_on("002")]
    assert steer.startswith("ralphctl steer parked-run ")
    assert "task 003 replace 001" in steer and "task 004 replace 002" in steer
    assert (answer, replan) == (ANSWER, REPLAN)
    for command in (*rulings, steer, answer, replan):
        assert command in question["text"]
        assert f"answer:  {command}\n" in printed[0]


def test_the_park_is_the_one_wake_of_the_condition(parked_run):
    run = parked_run([task("001", "failed"), task("002", "pending", "001")])

    assert run.drive() is None

    assert [e["kind"] for e in run.events("dead_end.detected")] == ["unreachable"]
    assert run.wakes() == [("input_needed", "unreachable_tasks")]


def test_a_run_that_was_left_to_a_resolver_parks_when_it_is_resumed(parked_run):
    """What 0.45 left behind: the same dead end, handed to its resolver."""
    run = parked_run([task("001", "failed"), task("002", "pending", "001")])
    run.sup.run.update_status(state="running", deadEnd=dead_end.record(
        "unreachable", ["001", "002"], 1, "resolving"))

    assert run.drive() is None

    assert run.hats.phases_seen == []
    assert run.parks[0]["deadEnd"]["state"] == "escalated"
    assert run.parks[0]["inputQuestion"]["deadEndKind"] == "unreachable"


def test_an_answer_after_a_steered_plan_edit_lets_the_waiting_task_run(parked_run):
    def steer_hat(sup, prompt=""):
        assert "in dependsOn of task 002 replace 001 with 003" in prompt
        repoint(sup, "002", "003")
        return ok({"settled": True})

    run = parked_run(
        [task("001", "skipped"), task("002", "pending", "001"),
         task("003", "completed")], {"steer": [steer_hat]})

    def supervisor(status):
        *_rulings, steer, answer, _replan = commands_of(status["inputQuestion"])
        run.run_printed(steer, task_id="003")
        assert run.sup.run.read_status()["state"] == "awaiting_input"
        assert "dead-end park is released" in run.run_printed(answer)

    assert run.drive(supervisor) == "succeeded"

    assert len(run.parks) == 1
    assert run.statuses()["002"] == "completed"
    assert run.hats.phases_seen[:2] == ["steer", "worker"]
    assert "deadEnd" not in run.sup.run.read_status()


def test_a_bare_answer_parks_again_on_what_still_holds(parked_run):
    run = parked_run([
        task("001", "skipped"), task("002", "pending", "001"),
        task("003", "skipped"), task("004", "pending", "003")])

    def frees_one(status):
        repoint(run.sup, "002")
        run.cli("answer", run.id)

    def frees_nothing(status):
        run.cli("answer", run.id)

    assert run.drive(frees_nothing, frees_one) is None

    first, again, rest = (p["inputQuestion"] for p in run.parks)
    assert [q["tasks"] for q in (first, again)] == [["001", "002", "003", "004"]] * 2
    assert commands_of(again) == commands_of(first)
    assert run.statuses()["002"] == "completed"
    assert rest["waitingTasks"] == [{"taskId": "004", "behind": ["003"]}]
    assert rest["tasks"] == ["003", "004"]
    assert "001" not in rest["text"] and "002" not in rest["text"]


def test_the_printed_amend_releases_the_park_itself(parked_run):
    run = parked_run([task("001", "failed"), task("002", "pending", "001")])

    def supervisor(status):
        run.run_printed(commands_of(status["inputQuestion"])[0],
                        new_criteria="task 001 works on the restated input")

    assert run.drive(supervisor) == "succeeded"

    assert len(run.parks) == 1
    assert run.statuses() == {"001": "completed", "002": "completed"}


# the last iteration the budget allows is the verify that exhausts 001
LAST_ITERATION = {"vigilant": True, "iterations": 3}


def on_the_last_iteration(parked_run):
    return parked_run(
        [task("001", "validation-failed", validationAttempts=2),
         task("002", "pending", "001")],
        {"verify": [reply(task_id="001", verdict="rejected",
                          reason="criterion 2 is not met")]}, **LAST_ITERATION)


def test_dead_ends_of_the_last_iteration_park_before_exhausted(parked_run):
    run = on_the_last_iteration(parked_run)

    def answer(status):
        run.cli("answer", run.id)

    assert run.drive(answer, answer) == "exhausted"

    exhausted, behind = run.parks
    assert run.hats.phases_seen == ["worker", "verify"]
    assert run.sup.iterations_used == 3
    assert exhausted["inputQuestion"]["deadEndKind"] == "validation_exhausted"
    assert behind["inputQuestion"]["deadEndKind"] == "unreachable"
    assert behind["deadEnd"]["tasks"] == ["001", "002"]
    assert [e["kind"] for e in run.events("dead_end.detected")] == [
        "validation_exhausted", "unreachable"]
    order = [e["type"] if e["type"] == "input.parked" else e["state"]
             for e in run.events("input.parked", "state")
             if e["type"] == "input.parked" or e["state"] == "exhausted"]
    assert order == ["input.parked", "input.parked", "exhausted"]


def test_a_restart_over_a_park_with_the_budget_spent_goes_on_waiting(parked_run):
    run = on_the_last_iteration(parked_run)
    assert run.drive() is None

    run.restart()
    assert run.drive(lambda status: run.cli("answer", run.id)) is None

    assert [p["inputQuestion"]["deadEndKind"] for p in run.parks] == [
        "validation_exhausted"] * 2 + ["unreachable"]
    assert run.sup.run.read_status()["state"] == "awaiting_input"
    assert len(run.events("input.parked")) == 2


# -- row 3: a task used up its validation attempts ---------------------------

def verifier(*rejected: str):
    """Rejects the tasks named, each time with a reason, and passes the rest."""
    def verify(sup, prompt=""):
        tid = next(t["id"] for t in sup.run.read_tasks()["tasks"]
                   if t["status"] == "awaiting-validation")
        if tid in rejected:
            return ok({"task_id": tid, "verdict": "rejected",
                       "reason": f"task {tid} still\nmisses the empty input"})
        return ok({"task_id": tid, "verdict": "verified"})
    return verify


def exhausting(parked_run, tasks, script=None, **cfg):
    """A vigilant run whose verifier never accepts task 001."""
    return parked_run(tasks, {"verify": [verifier("001")], **(script or {})},
                      vigilant=True, **cfg)


def spent(tid: str, *behind: str) -> dict:
    return task(tid, "failed", *behind, failureKind="validation-exhausted",
                validationAttempts=3, validationNotes="criterion 2 is not met")


def kinds(run) -> list[str]:
    return [p["inputQuestion"]["deadEndKind"] for p in run.parks]


def test_a_task_that_used_up_its_attempts_parks_the_run_once(parked_run):
    run = exhausting(parked_run, [
        task("001"), task("002", "pending", "001"), task("003")])
    # a contract that declares petitions changes nothing
    run.sup.run.prd_file.write_text(
        "# PRD\n\n## Petition protocol\n\n- File a petition when stuck.\n")
    printed: list[str] = []

    def look_only(status):
        printed.append(run.cli("status", run.id))
        raise LeftParked

    assert run.drive(look_only) is None

    status = run.parks[0]
    question = status["inputQuestion"]
    assert status["state"] == "awaiting_input"
    assert (question["kind"], question["deadEndKind"], question["tasks"]) == (
        "dead_end", "validation_exhausted", ["001"])
    assert question["expiresAt"] is None
    # parked at the third rejection, before any other task and any other hat
    assert run.hats.phases_seen == ["worker", "verify"] * 3
    assert run.statuses() == {"001": "failed", "002": "pending", "003": "pending"}
    assert not run.sup.run.petitions_file.exists()
    assert question["deadTasks"] == [{"taskId": "001", "status": "failed",
                                      "failureKind": "validation-exhausted"}]
    assert question["waitingTasks"] == [{"taskId": "002", "behind": ["001"]}]
    for fact in ("a task used up its validation attempts",
                 "task 001 is failed (validation-exhausted)",
                 "task 001 was rejected 3 times, the last time with: "
                 "task 001 still misses the empty input",
                 "task 002 waits behind 001"):
        assert fact in question["saw"]
        assert fact in question["text"]
        assert fact in printed[0]
    assert commands_of(question) == [
        *rulings_on("001"), ANSWER, REPLAN]
    for command in commands_of(question):
        assert command in question["text"]
        assert f"answer:  {command}\n" in printed[0]
    assert "pre-review gate" not in question["text"]
    assert [w for w in run.wakes() if w[0] == "input_needed"] == [
        ("input_needed", "validation_exhausted")]


def test_an_answer_goes_on_without_the_task_up_to_what_waits_behind_it(parked_run):
    run = exhausting(parked_run, [
        task("001"), task("002", "pending", "001"), task("003"),
        task("004", "pending", "003")])

    assert run.drive(lambda status: run.run_printed(
        commands_of(status["inputQuestion"])[-2])) is None

    assert kinds(run) == ["validation_exhausted", "unreachable"]
    assert run.statuses() == {"001": "failed", "002": "pending",
                              "003": "validated", "004": "validated"}
    assert run.parks[1]["inputQuestion"]["tasks"] == ["001", "002"]
    assert [w for w in run.wakes() if w[0] == "input_needed"] == [
        ("input_needed", "validation_exhausted"),
        ("input_needed", "unreachable_tasks")]


@pytest.mark.parametrize("others", [[], [task("002"), task("003")]])
def test_an_answer_with_nothing_behind_the_task_ends_in_the_review(
        parked_run, others):
    run = exhausting(parked_run, [task("001"), *others])

    run.drive(lambda status: run.cli("answer", run.id))

    assert kinds(run) == ["validation_exhausted"]
    assert set(run.statuses().values()) <= {"failed", "validated"}
    assert "review" in run.hats.phases_seen


def test_the_tasks_still_waiting_for_the_verifier_are_verified_after_the_answer(
        parked_run):
    run = exhausting(parked_run, [
        task("001", "awaiting-validation", validationAttempts=2),
        task("002", "awaiting-validation"), task("003")])

    def supervisor(status):
        # the rejection ended its verify batch
        assert run.statuses()["002"] == "awaiting-validation"
        run.cli("answer", run.id)

    run.drive(supervisor)

    assert kinds(run) == ["validation_exhausted"]
    assert run.statuses() == {"001": "failed", "002": "validated",
                              "003": "validated"}


def test_an_answered_task_does_not_park_again_after_a_restart(parked_run):
    def engine_stops(sup, prompt=""):
        raise LeftParked

    run = exhausting(
        parked_run, [spent("001"), task("002", "pending", "001"), task("003")],
        {"worker": [engine_stops, completing_worker]})
    run.drive(lambda status: run.cli("answer", run.id))
    assert run.hats.phases_seen == ["worker"]

    run.restart()
    assert run.drive() is None

    assert run.statuses()["003"] == "validated"
    assert kinds(run) == ["validation_exhausted", "unreachable"]


def test_a_park_nobody_answered_is_raised_again_by_the_resumed_run(parked_run):
    run = exhausting(parked_run, [spent("001"), task("002")])
    run.drive(lambda status: run.sup.abort("stop here"))
    assert run.statuses()["002"] == "pending"

    run.restart()
    assert run.drive() is None

    assert kinds(run) == ["validation_exhausted"] * 2


def test_what_a_0_45_run_left_to_its_resolver_parks_when_it_is_resumed(parked_run):
    run = exhausting(parked_run, [spent("001"), task("002")])
    run.sup.run.emit("dead_end.detected", kind="validation_exhausted",
                     taskIds=["001"], approach=1)
    run.sup.run.update_status(state="running", deadEnd=dead_end.record(
        "validation_exhausted", ["001"], 1, "resolving"))

    assert run.drive() is None

    assert run.hats.phases_seen == []
    assert kinds(run) == ["validation_exhausted"]
    assert run.parks[0]["deadEnd"]["state"] == "escalated"


def test_the_printed_amend_does_the_task_again_and_asks_about_the_other_one(
        parked_run):
    """In the same park: the question is brought up to date, and wakes nobody."""
    run = parked_run([spent("001"), spent("002"), task("003", "pending", "001")],
                     {"verify": [verifier()]}, vigilant=True)

    def supervisor(status):
        run.run_printed(commands_of(status["inputQuestion"])[0],
                        new_criteria="task 001 works on the restated input")
        raise LeftParked

    assert run.drive(supervisor) is None

    first = run.parks[0]["inputQuestion"]
    second = run.sup.run.read_status()["inputQuestion"]
    assert first["tasks"] == ["001", "002"]
    assert second["tasks"] == ["002"]
    assert second["deadEndKind"] == "validation_exhausted"
    assert second["questionId"] == first["questionId"]
    assert run.statuses()["001"] == "pending"
    assert len(run.events("input.parked")) == 1


def test_attempts_used_up_again_after_a_reopen_park_again(parked_run):
    run = exhausting(parked_run, [spent("001")])

    def supervisor(status):
        run.run_printed(commands_of(status["inputQuestion"])[0],
                        new_criteria="task 001 works on the restated input")

    assert run.drive(supervisor) is None
    assert kinds(run) == ["validation_exhausted"] * 2
    assert run.hats.phases_seen == ["worker", "verify"] * 3


def test_an_answered_task_that_starts_over_is_asked_about_again(parked_run):
    """A new plan (or a cure pass) puts the answered task's id back to work:
    the answer was about the task as it stood then."""
    def replanned_meanwhile(sup, prompt=""):
        doc = sup.run.read_tasks()
        started_over = doc["tasks"][0]
        started_over.update(status="pending", validationAttempts=0)
        del started_over["failureKind"]
        sup.run.write_tasks(doc)
        return completing_worker(sup)

    run = exhausting(parked_run, [spent("001"), task("002")],
                     {"worker": [replanned_meanwhile, completing_worker]})

    run.drive(lambda status: run.cli("answer", run.id))

    assert run.statuses()["002"] == "validated"
    assert kinds(run) == ["validation_exhausted"] * 2


def test_an_exhausted_cure_parks_and_no_answer_opens_the_pre_review_gate(
        parked_run):
    """The cure of a pass whose gate is open, beside a task it does not touch
    and a sweep that the gate holds back."""
    gate_runs: list[str] = []

    async def gate(cmd, **_kw):
        gate_runs.append(cmd)
        return deferral_poll.PollResult(0, False, "all checks passed")

    run = exhausting(parked_run, [
        task("000", "validated"), task("001", origin="review-cure"),
        task("002"), task("003", "pending", "000", sweep=True)],
        pre_review_gate_cmd="make strict-gate")
    run.sup._gate_runner = gate
    run.sup.run.update_status(preReviewGate={"a1-final-1": {
        "approach": 1, "judge": "review", "cureTaskIds": ["001"],
        "state": "pending"}})

    def answer(status):
        run.cli("answer", run.id)

    assert run.drive(answer, answer) is None

    asked, *again = (p["inputQuestion"] for p in run.parks)
    assert kinds(run) == ["validation_exhausted", "unreachable", "unreachable"]
    assert asked["tasks"] == ["001"]
    for question in again:      # with the sweep that the gate holds back
        assert question["tasks"] == ["001", "003"]
        assert question["waitingTasks"] == [
            {"taskId": "003", "behind": ["001"]}]
    for question in (asked, *again):
        assert ("the pre-review gate stays closed until 001 is settled or "
                "replaced") in question["saw"]
        *_, last, _replan = question["commands"]
        assert last["command"] == ANSWER
        assert "does not open the pre-review gate" in last["effect"]
        assert last["effect"] in question["text"]
    # the answer let the independent task run, and nothing past the gate
    assert run.statuses() == {"000": "validated", "001": "failed",
                              "002": "validated", "003": "pending"}
    assert gate_runs == []
    assert "review" not in run.hats.phases_seen
    gates = run.sup.run.read_status()["preReviewGate"]
    assert gates["a1-final-1"]["state"] == "pending"
    assert [w for w in run.wakes() if w[0] == "input_needed"] == [
        ("input_needed", "validation_exhausted"),
        ("input_needed", "unreachable_tasks"),
        ("input_needed", "unreachable_tasks")]


def test_a_question_quotes_ids_that_the_shell_would_read():
    asked = dead_end.question(
        "unreachable", ["a b", "002"], "run-1",
        [task("a b", "failed"), task("002", "pending", "a b")],
        {"002": ["a b"]})
    *rulings, steer, _answer, _replan = commands_of(asked)
    assert rulings == rulings_on("'a b'", "run-1")
    assert steer == ("ralphctl steer run-1 'Change the plan: in dependsOn of "
                     "task 002 replace a b with <task id>, or drop it'")


# -- rows 5 and 6: a graph fault ---------------------------------------------

# kind: (what task 001 of the first plan depends on, what task 002 of a later
# plan is made to depend on)
GRAPH_FAULTS = {"cycle": ("002", "002"), "edge": ("ghost", "ghost")}


def said(kind: str, tid: str, behind: str) -> str:
    """The faulty edge as the question says it."""
    missing = " (not a task in the plan)" if kind == "edge" else ""
    return f"task {tid} depends on {behind}{missing}"


class GraphHats:
    """Planning delivers a sound plan of two tasks. `breaks` times, the worker
    iteration that completes task 001 puts a fault into the plan, by a write
    planning's lint does not see."""

    def __init__(self, kind: str, *, breaks: int = 1):
        self.broken = GRAPH_FAULTS[kind][1]
        self.breaks = breaks
        self.prompts: list[str] = []

    def plan(self, sup, prompt=""):
        self.prompts.append(prompt)
        atomic_write_json(sup.run.root / "plan-proposal.json", {
            "version": 1, "tasks": [
                {"id": tid, "title": f"task {tid}", "dependsOn": behind,
                 "successCriteria": f"task {tid} works"}
                for tid, behind in (("001", []), ("002", ["001"]))]})
        return ok({"proposal_path": "plan-proposal.json", "summary": "planned"})

    def work(self, sup, prompt=""):
        if self.breaks:
            self.breaks -= 1
            repoint(sup, "002", self.broken)
        return completing_worker(sup, prompt)

    def script(self) -> dict:
        return {"planning": [self.plan], "worker": [self.work]}


def faulty_plan(kind: str) -> list[dict]:
    return [task("001", "pending", GRAPH_FAULTS[kind][0]),
            task("002", "pending", "001")]


def engine_dies(sup, step: str, call: int) -> None:
    """The engine process dies as it enters `step` for the `call`-th time; a
    planning step that a resume skips does not count."""
    real = getattr(sup, step)
    calls: list[int] = []

    async def enter(*args, **kwargs):
        if not kwargs.get("skip_planning", args[:1] == (True,)):
            calls.append(1)
            if len(calls) == call:
                raise LeftParked
        return await real(*args, **kwargs)

    setattr(sup, step, enter)


@pytest.mark.parametrize("kind", sorted(GRAPH_FAULTS))
def test_a_first_graph_fault_replans_the_approach_and_asks_nobody(
        parked_run, kind):
    hats = GraphHats(kind, breaks=0)
    run = parked_run(faulty_plan(kind), hats.script())

    assert run.drive() == "succeeded"

    assert run.parks == []
    # no resolver: the replan is the first thing dispatched
    assert run.hats.phases_seen[:2] == ["planning", "worker"]
    assert "resolver" not in run.hats.phases_seen
    assert f"001 -> {GRAPH_FAULTS[kind][0]}" in hats.prompts[0]
    status = run.sup.run.read_status()
    assert (status["approach"], status["graphFaultApproaches"]) == (1, [1])
    assert "graphReplan" not in status
    assert not (run.root / "approaches" / "01").exists()
    assert run.events("dead_end.detected", "input.parked") == []
    assert "input_needed" not in [kind_ for kind_, _ in run.wakes()]


@pytest.mark.parametrize("kind", sorted(GRAPH_FAULTS))
def test_a_second_graph_fault_parks_and_an_answer_replans_once_more(
        parked_run, kind):
    hats = GraphHats(kind, breaks=1)
    run = parked_run(faulty_plan(kind), hats.script())
    woke: list[list[tuple]] = []

    def supervisor(status):
        woke.append(run.wakes())
        answer, replan = commands_of(status["inputQuestion"])
        assert (answer, replan) == (ANSWER, REPLAN)
        assert f"answer:  {ANSWER}\n" in run.cli("status", run.id)
        assert "replans this approach once more" in run.run_printed(answer)

    assert run.drive(supervisor) == "succeeded"

    assert woke == [[("input_needed", "no_selectable_tasks")]]
    [status] = run.parks
    question = status["inputQuestion"]
    assert status["state"] == "awaiting_input"
    assert (question["kind"], question["deadEndKind"]) == (
        "dead_end", "no_selectable")
    assert question["expiresAt"] is None
    broken = GRAPH_FAULTS[kind][1]
    for text in (question["saw"], question["text"]):
        assert said(kind, "002", broken) in text
    assert question["edges"] == [{"from": "002", "to": broken}]
    assert question["tasks"] == ["002"]
    assert ANSWER in question["text"]
    # the same approach, planned a second time and told the edges again
    assert len(hats.prompts) == 2
    assert f"002 -> {broken}" in hats.prompts[1]
    final = run.sup.run.read_status()
    assert final["approach"] == 1 and "ending" not in final
    assert "graphReplan" not in final and "deadEnd" not in final
    assert not (run.root / "approaches" / "01").exists()
    assert "resolver" not in run.hats.phases_seen


def test_a_first_fault_before_a_restart_counts_and_the_park_survives_one(
        parked_run):
    hats = GraphHats("cycle")
    run = parked_run(faulty_plan("cycle"), hats.script())
    engine_dies(run.sup, "_step_worker", 2)     # the new plan is there
    assert run.drive() is None
    assert run.parks == [] and len(hats.prompts) == 1

    run.restart()
    assert run.drive() is None          # the second fault parks

    [status] = run.parks
    assert status["inputQuestion"]["deadEndKind"] == "no_selectable"
    assert len(hats.prompts) == 1

    run.restart()
    assert run.drive(lambda status: run.cli("answer", run.id)) == "succeeded"
    assert len(hats.prompts) == 2
    assert run.sup.run.read_status()["approach"] == 1
    assert run.wakes().count(("input_needed", "no_selectable_tasks")) == 1


@pytest.mark.parametrize("answered", [False, True])
def test_a_replan_that_a_restart_cut_off_is_still_made(parked_run, answered):
    """The engine dies before planning delivers the plan: after a first fault
    nobody is asked, and after the answer nobody is asked a second time."""
    hats = GraphHats("cycle", breaks=1 if answered else 0)
    run = parked_run(faulty_plan("cycle"), hats.script())
    engine_dies(run.sup, "_step_planning", 2 if answered else 1)
    answers = [lambda status: run.cli("answer", run.id)] if answered else []
    assert run.drive(*answers) is None
    parks = len(run.parks)
    assert parks == len(answers)

    run.restart()
    assert run.drive() == "succeeded"

    assert len(run.parks) == parks
    assert len(hats.prompts) == (2 if answered else 1)
    assert "graphReplan" not in run.sup.run.read_status()


@pytest.mark.parametrize("answered", [False, True])
def test_a_replan_whose_plan_is_on_disk_is_not_made_again(parked_run, answered):
    """The engine dies right after the write that delivers the plan: that plan
    is worked, and no fault or answer is replanned a second time."""
    hats = GraphHats("cycle", breaks=1 if answered else 0)
    run = parked_run(faulty_plan("cycle"), hats.script())
    replans = 2 if answered else 1
    write = run.sup.run.write_tasks

    def dies_after_the_plan(doc):
        write(doc)
        if len(hats.prompts) == replans:
            raise LeftParked

    run.sup.run.write_tasks = dies_after_the_plan
    answers = [lambda status: run.cli("answer", run.id)] if answered else []
    assert run.drive(*answers) is None
    parks = len(run.parks)
    assert (parks, len(hats.prompts)) == (len(answers), replans)
    assert [t["dependsOn"] for t in run.sup.run.read_tasks()["tasks"]] == [
        [], ["001"]]

    run.restart()
    assert run.drive() == "succeeded"

    assert (len(run.parks), len(hats.prompts)) == (parks, replans)
    assert "graphReplan" not in run.sup.run.read_status()


@pytest.mark.parametrize("dies", ["as it parks", "as it is resumed"])
def test_a_park_wakes_once_whenever_the_engine_dies(parked_run, dies):
    """The engine dies right after the first write of the park, or of the
    episode that resumes it: the park is there, and is told once."""
    hats = GraphHats("cycle", breaks=0)
    run = parked_run(faulty_plan("cycle"), hats.script())
    run.sup.run.update_status(approach=1, graphFaultApproaches=[1])
    if dies == "as it is resumed":
        assert run.drive() is None
        run.restart()
    update = run.sup.run.update_status

    def dies_after_the_write(**patch):
        update(**patch)
        if "inputQuestion" in patch and (dies == "as it is resumed"
                                         or patch["inputQuestion"]):
            raise LeftParked

    run.sup.run.update_status = dies_after_the_write
    assert run.drive() is None
    status = run.sup.run.read_status()
    assert status["state"] == "awaiting_input"
    assert status["inputQuestion"]["deadEndKind"] == "no_selectable"

    run.restart()
    assert run.drive(lambda status: run.cli("answer", run.id)) == "succeeded"

    assert run.parks[-1]["inputQuestion"] == status["inputQuestion"]
    assert run.parks[-1]["pauseReason"] == status["pauseReason"]
    assert len(hats.prompts) == 1
    assert run.wakes().count(("input_needed", "no_selectable_tasks")) == 1


def dies_in_answer(run, *never_done: str, command: tuple = ()):
    """A supervisor whose answer is the engine's last act: the process dies
    before the steps `never_done` of `LoopSupervisor.answer`."""
    def supervisor(status):
        for step in never_done:
            setattr(run.sup, step, lambda *args, **kwargs: None)
        run.cli("answer", run.id, *command)
        raise LeftParked

    return supervisor


@pytest.mark.parametrize("never_done", [("_clear_dead_end", "resume"),
                                        ("resume",)])
@pytest.mark.parametrize("kind", sorted(GRAPH_FAULTS))
def test_an_accepted_answer_outlives_the_engine_that_took_it(
        parked_run, kind, never_done):
    """The engine dies after it recorded the answer and before it released the
    park: the next one makes the replan, asks nobody again and wakes nobody."""
    hats = GraphHats(kind)
    run = parked_run(faulty_plan(kind), hats.script())
    assert run.drive(dies_in_answer(run, *never_done)) is None
    status = run.sup.run.read_status()
    assert status["state"] == "awaiting_input"
    assert len(run.events("input.answered")) == 1 and len(hats.prompts) == 1

    run.restart()
    assert run.drive() == "succeeded"

    assert (len(run.parks), len(hats.prompts)) == (1, 2)
    final = run.sup.run.read_status()
    assert final["approach"] == 1 and final["inputQuestion"] is None
    assert "graphReplan" not in final and "deadEnd" not in final
    assert len(run.events("input.parked")) == 1
    assert len(run.events("input.answered")) == 1
    assert run.wakes().count(("input_needed", "no_selectable_tasks")) == 1


def test_an_engine_that_died_before_the_answer_was_recorded_still_asks(
        parked_run):
    """An earlier park's answer does not count for the next one, although the
    two questions say the same."""
    hats = GraphHats("cycle", breaks=2)
    run = parked_run(faulty_plan("cycle"), hats.script())
    emit = run.sup.run.emit

    def dies_before_the_second_park_is_told(type_, **fields):
        if type_ == "input.parked" and len(run.parks) == 1:
            raise LeftParked
        return emit(type_, **fields)

    run.sup.run.emit = dies_before_the_second_park_is_told
    assert run.drive(lambda status: run.cli("answer", run.id)) is None
    assert run.sup.run.read_status()["state"] == "awaiting_input"
    assert len(run.events("input.answered")) == 1

    run.restart()
    assert run.drive(lambda status: run.cli("answer", run.id)) == "succeeded"

    assert (len(run.parks), len(hats.prompts)) == (2, 3)
    assert run.wakes().count(("input_needed", "no_selectable_tasks")) == 2


def test_a_question_without_an_id_is_asked_again_over_an_earlier_answer(
        parked_run):
    """0.45 gave a question no id, so an answer in the log may be one to an
    earlier park: the run asks rather than go on unasked."""
    hats = GraphHats("cycle")
    run = parked_run(faulty_plan("cycle"), hats.script())
    assert run.drive(dies_in_answer(run, "_clear_dead_end", "resume")) is None
    status, log = run.root / "status.json", run.root / "events.jsonl"
    seeded = json.loads(status.read_text())
    qid = seeded["inputQuestion"].pop("questionId")
    atomic_write_json(status, seeded)
    log.write_text(log.read_text().replace(f'"{qid}"', "null"))

    run.restart()
    assert run.drive(lambda status: run.cli("answer", run.id)) == "succeeded"

    assert (len(run.parks), len(hats.prompts)) == (2, 2)
    assert len(run.events("input.parked")) == 2


@pytest.mark.parametrize("told", [True, False])
def test_an_accepted_answer_to_findings_outlives_the_engine_too(
        parked_run, told):
    """The same for a park with an outcome of its own: the waiver is carried
    out once, also when the engine died before it logged the answer."""
    def rejects(sup, prompt=""):
        findings.write_findings_json(sup.run.findings_json_file, [{
            "severity": "blocking", "clause": "task 001 works",
            "evidence": "it does not", "curable": False}])
        return ok({"verdict": "rejected"})

    run = parked_run([task("001", "completed")], {
        "worker": [reply(verdict="plan_complete")], "review": [rejects]})
    if not told:
        emit = run.sup.run.emit
        run.sup.run.emit = lambda type_, **fields: (
            None if type_ == "input.answered" else emit(type_, **fields))
    assert run.drive(dies_in_answer(
        run, "resume", command=("--waive", "F1"))) is None
    assert run.sup.run.read_status()["state"] == "awaiting_input"

    run.restart()
    assert run.drive() == "succeeded"

    assert len(run.parks) == 1
    assert run.hats.phases_seen.count("review") == 1
    assert len(run.events("input.parked")) == 1
    assert len(run.events("input.answered")) == 1
    assert [kind for kind, _ in run.wakes()].count("input_needed") == 1


def test_a_run_that_0_45_ended_on_its_task_graph_still_loads(parked_run):
    run = parked_run(faulty_plan("cycle"))
    run.sup.run.update_status(
        state="failed", ending="unschedulable_task_graph", verdict=None,
        approach=1, graphFaultApproaches=[1],
        reason="approach 1 produced an unschedulable task graph twice")

    printed = run.cli("status", run.id)
    status = json.loads(run.cli("--json", "status", run.id))

    assert "failed" in printed
    assert "unschedulable task graph twice" in printed
    assert status["ending"] == "unschedulable_task_graph"
