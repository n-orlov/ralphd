"""PRD v0.46 R1, row 4: tasks that wait behind a failed or skipped one park the
run, and the question's own commands answer it.

Every node runs the whole job in this process (`tests/parklib.py`): the real
loop with scripted hats, the real API, the real `ralphctl`.
"""

from __future__ import annotations

import pytest

from ralphd.engine import dead_end
from tests.covers import covers
from tests.parklib import ParkedRun, commands_of, ok, reply, task

pytestmark = covers("SPEC §4.6", reference=True)

ANSWER = "ralphctl answer parked-run"


@pytest.fixture
def parked_run(tmp_path, monkeypatch, capsys):
    def make(tasks, script=None, **cfg):
        return ParkedRun(tmp_path, monkeypatch, capsys, tasks, script, **cfg)
    return make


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
    assert run.sup.cfg.dead_end_source == "default"
    printed: list[str] = []

    def look_only(status):
        printed.append(run.ralphctl("status", run.id))
        run.ralphctl("answer", run.id)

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
    # only a failed task can be reopened; the steer names each edge to a dead one
    reopen, steer, answer = commands_of(question)
    assert reopen == "ralphctl amend parked-run 001 --reopen --file <file>"
    assert steer.startswith("ralphctl steer parked-run ")
    assert "task 003 replace 001" in steer and "task 004 replace 002" in steer
    assert answer == ANSWER
    for command in (reopen, steer, answer):
        assert command in question["text"]
        assert f"answer:  {command}\n" in printed[0]


def test_the_park_is_the_one_wake_of_the_condition(parked_run):
    run = parked_run([task("001", "failed"), task("002", "pending", "001")])

    assert run.drive() is None

    assert [e["kind"] for e in run.events("dead_end.detected")] == ["unreachable"]
    assert run.wakes() == [("input_needed", "unreachable_tasks")]


def test_a_run_that_was_left_to_a_resolver_parks_when_it_is_resumed(parked_run):
    """What 0.45 left behind: the same dead end, handed to its resolver."""
    run = parked_run([task("001", "failed"), task("002", "pending", "001")],
                     dead_end="resolve")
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
        steer, answer = commands_of(status["inputQuestion"])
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
        run.ralphctl("answer", run.id)

    def frees_nothing(status):
        run.ralphctl("answer", run.id)

    assert run.drive(frees_nothing, frees_one) is None

    first, again, rest = (p["inputQuestion"] for p in run.parks)
    assert [q["tasks"] for q in (first, again)] == [["001", "002", "003", "004"]] * 2
    assert commands_of(again) == commands_of(first)
    assert run.statuses()["002"] == "completed"
    assert rest["waitingTasks"] == [{"taskId": "004", "behind": ["003"]}]
    assert rest["tasks"] == ["003", "004"]
    assert "001" not in rest["text"] and "002" not in rest["text"]


def test_the_printed_amend_releases_the_park_itself(parked_run, tmp_path):
    run = parked_run([task("001", "failed"), task("002", "pending", "001")])
    criteria = tmp_path / "criteria.md"
    criteria.write_text("task 001 works on the restated input")

    def supervisor(status):
        reopen = commands_of(status["inputQuestion"])[0]
        run.run_printed(reopen, file=str(criteria))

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


def test_a_dead_end_of_the_last_iteration_parks_before_exhausted(parked_run):
    run = on_the_last_iteration(parked_run)

    assert run.drive(lambda status: run.ralphctl("answer", run.id)) == "exhausted"

    [park] = run.parks
    assert run.hats.phases_seen == ["worker", "verify"]
    assert run.sup.iterations_used == 3
    assert park["inputQuestion"]["deadEndKind"] == "unreachable"
    assert park["deadEnd"]["tasks"] == ["001", "002"]
    assert "unreachable" in [e["kind"] for e in run.events("dead_end.detected")]
    order = [e["type"] if e["type"] == "input.parked" else e["state"]
             for e in run.events("input.parked", "state")
             if e["type"] == "input.parked" or e["state"] == "exhausted"]
    assert order == ["input.parked", "exhausted"]


def test_a_restart_over_a_park_with_the_budget_spent_goes_on_waiting(parked_run):
    run = on_the_last_iteration(parked_run)
    assert run.drive() is None

    run.restart()
    assert run.drive() is None

    assert [p["inputQuestion"]["deadEndKind"] for p in run.parks] == [
        "unreachable"] * 2
    assert run.sup.run.read_status()["state"] == "awaiting_input"
    assert len(run.events("input.parked")) == 1


def test_a_question_quotes_ids_that_the_shell_would_read():
    asked = dead_end.question(
        "unreachable", ["a b", "002"], "run-1",
        [task("a b", "failed"), task("002", "pending", "a b")],
        {"002": ["a b"]})
    reopen, steer, _answer = commands_of(asked)
    assert reopen == "ralphctl amend run-1 'a b' --reopen --file <file>"
    assert steer == ("ralphctl steer run-1 'Change the plan: in dependsOn of "
                     "task 002 replace a b with <task id>, or drop it'")
