"""PRD v0.46 R1, rows 7 and 8: three iterations in a row without progress, and a
part of a split task that used up its own progress budget, park the run. A bare
`ralphctl answer` goes on in the same approach with a fresh count, and gives that
part one more budget of the same size; nothing is archived unasked.

Every node runs the whole job in this process (`tests/parklib.py`): the real
loop with scripted hats, the real API, the real `ralphctl`. What a week without
an answer changes is in `test_parks_do_not_lapse.py`, and what `--replan` does in
`test_answer_replan.py`.
"""

from __future__ import annotations

import itertools

import pytest

from ralphd.engine.state import atomic_write_json
from tests.component.engine.test_answers_survive_a_death import (dies_after,
                                                                 put_back)
from tests.covers import covers
from tests.parklib import (LeftParked, ParkedRun, commands_of,
                           completing_worker, ok, reply, task)

pytestmark = covers("SPEC §4.6", reference=True)

ANSWER = "ralphctl answer parked-run"
REPLAN = f"{ANSWER} --replan"
STALLED = reply(verdict="no_verdict")
WAKE = [("input_needed", "stagnation")]


@pytest.fixture
def parked_run(tmp_path, monkeypatch, capsys):
    def make(tasks, script=None, **cfg):
        return ParkedRun(tmp_path, monkeypatch, capsys, tasks, script, **cfg)
    return make


def bare(run):
    return lambda status: run.cli("answer", run.id)


def nothing_was_archived(run) -> None:
    assert not any((run.root / "approaches").rglob("*"))
    assert "planning" not in run.hats.phases_seen
    assert "resolver" not in run.hats.phases_seen
    assert run.sup.run.read_status()["approach"] == 1


# -- row 7: three iterations without progress ---------------------------------

def test_three_iterations_without_progress_park_the_run(parked_run):
    run = parked_run([task("001", "completed"), task("002"),
                      task("003", "pending", "002")],
                     {"worker": [STALLED]}, max_approaches=3)
    printed: list[str] = []

    def look_only(status):
        printed.append(run.cli("status", run.id))
        raise LeftParked

    assert run.drive(look_only) is None

    [status] = run.parks
    question = status["inputQuestion"]
    assert status["state"] == "awaiting_input"
    assert (question["kind"], question["deadEndKind"], question["tasks"]) == (
        "dead_end", "stagnation", ["002", "003"])
    assert question["expiresAt"] is None and "splitChild" not in question
    assert run.hats.phases_seen == ["worker"] * 3
    for fact in ("three iterations in a row made no progress",
                 "tasks still open: 002 (in-progress), 003 (pending)"):
        assert fact in question["saw"]
        assert fact in question["text"]
        assert fact in printed[0]
    assert commands_of(question) == [
        ANSWER, 'ralphctl amend parked-run 002 "<new criteria>"', REPLAN]
    assert "fresh count" in question["commands"][0]["effect"]
    for command in question["commands"]:
        assert command["command"] in question["text"]
        assert f"answer:  {command['command']}\n" in printed[0]
        assert command["effect"] in printed[0]
    assert run.wakes() == WAKE
    nothing_was_archived(run)


def test_an_answer_goes_on_in_the_approach_with_a_fresh_count(parked_run):
    """Two more idle iterations are no stagnation after the answer, a third is."""
    run = parked_run([task("001"), task("002")], {"worker": [
        *[STALLED] * 5, completing_worker, *[STALLED] * 3, completing_worker]},
        max_approaches=3)
    said: list[str] = []

    def supervisor(status):
        said.append(run.run_printed(commands_of(status["inputQuestion"])[0]))

    assert run.drive(supervisor, supervisor) == "succeeded"

    assert [p["inputQuestion"]["tasks"] for p in run.parks] == [
        ["001", "002"], ["002"]]
    assert run.hats.phases_seen == ["worker"] * 10 + ["review"]
    assert all("goes on in this approach, with a fresh count" in s for s in said)
    assert run.wakes()[:2] == WAKE * 2
    assert "deadEnd" not in run.sup.run.read_status()
    nothing_was_archived(run)


def test_a_restart_over_the_park_asks_once_and_the_answer_goes_on(parked_run):
    run = parked_run([task("001")],
                     {"worker": [*[STALLED] * 3, completing_worker]})
    assert run.drive() is None

    run.restart()
    assert run.drive() is None
    run.restart()
    assert run.drive(bare(run)) == "succeeded"

    first, *again = (p["inputQuestion"] for p in run.parks)
    assert again == [first, first]
    assert len(run.events("input.parked")) == 1
    assert run.wakes()[:1] == WAKE and WAKE[0] not in run.wakes()[1:]
    nothing_was_archived(run)


def test_the_last_iteration_of_the_budget_parks_before_exhausted(parked_run):
    run = parked_run([task("001")], {"worker": [STALLED]}, iterations=4)

    assert run.drive(bare(run)) == "exhausted"

    assert run.parks[0]["inputQuestion"]["deadEndKind"] == "stagnation"
    assert run.hats.phases_seen == ["worker"] * 3
    assert run.sup.run.read_status()["exhaustedBudget"] == "iterations"
    nothing_was_archived(run)


def test_an_abort_in_the_park_ends_the_run(parked_run):
    run = parked_run([task("001")], {"worker": [STALLED]})

    def supervisor(status):
        run.sup.abort("stop here")
        run.sup._pause.set()

    assert run.drive(supervisor) == "aborted"

    assert len(run.parks) == 1
    nothing_was_archived(run)


@pytest.mark.parametrize("left, ended, parks", [
    ("pending", None, 2), ("skipped", "succeeded", 1)])
def test_a_park_nobody_answered_is_raised_again_by_the_resumed_run(
        parked_run, left, ended, parks):
    """Without another iteration; a plan with no open task left is no stall,
    and its review follows."""
    run = parked_run([task("001")], {"worker": [STALLED]})

    def supervisor(status):
        run.sup.abort("stop here")
        run.sup._pause.set()

    assert run.drive(supervisor) == "aborted"
    worked = run.hats.calls["worker"]
    doc = run.sup.run.read_tasks()
    doc["tasks"][0]["status"] = left
    run.sup.run.write_tasks(doc)

    run.restart()
    assert run.drive() == ended

    assert len(run.parks) == parks
    assert run.hats.calls["worker"] == worked + (left == "skipped")


def test_an_option_that_is_no_answer_to_it_is_refused(parked_run):
    run = parked_run([task("001")], {"worker": [STALLED]})

    def supervisor(status):
        refused = run.ctl.run("answer", run.id, "--cure-rounds", "1")
        assert refused.returncode == 5
        assert "it made no progress" in refused.stderr
        assert f"`{ANSWER}`" in refused.stderr and f"`{REPLAN}`" in refused.stderr
        raise LeftParked

    assert run.drive(supervisor) is None
    assert "answered" not in run.sup.run.read_answers()


def test_a_stall_on_the_wall_of_the_approach_before_ends_nothing(parked_run):
    """0.45 recorded what each approach stalled on, and ended the run when two
    in a row named the same wall. Such a record says nothing any more."""
    run = parked_run([task("001")], {"worker": [
        *[reply(verdict="no_verdict", reason="the same wall")] * 3,
        completing_worker], "planning": [STALLED]}, max_approaches=3)
    wall = "the same wall"
    run.sup.run.update_status(
        state="running", approach=1,
        blockerSignatures={"0": wall, "1": wall},
        blockerSignatureOrigins={"0": "stagnation", "1": "stagnation"})

    assert run.drive(bare(run)) == "succeeded"

    assert len(run.parks) == 1
    nothing_was_archived(run)


# -- row 8: a part of a split task spent its own progress budget ---------------

def split_plan(**child) -> list[dict]:
    return [task("002", "superseded"),
            task("002-a", splitFrom="002", origin="worker", **child),
            task("003", "pending", "002-a")]


class Claims:
    """A worker that reports real progress (a new file) on its task for `times`
    iterations without finishing it, and completes whatever comes after."""

    def __init__(self, times: int):
        self.left, self.files = times, itertools.count(1)
        self.assigned: list[str] = []

    def __call__(self, sup, prompt=""):
        claimed = [t["id"] for t in sup.run.read_tasks()["tasks"]
                   if t["status"] == "in-progress"]
        self.assigned += claimed
        if not self.left:
            return completing_worker(sup, prompt)
        self.left -= 1
        name = f"part-{next(self.files)}.txt"
        (sup.workspace / name).write_text(name)
        return ok({"verdict": "no_verdict", "progress": {
            "summary": "one more part", "evidence": [
                {"kind": "file", "ref": name}]}})


def test_a_split_child_that_spent_its_budget_parks_the_run(parked_run):
    run = parked_run(split_plan(), {"worker": [Claims(99)]}, max_approaches=3)
    printed: list[str] = []

    def look_only(status):
        printed.append(run.cli("status", run.id))
        raise LeftParked

    assert run.drive(look_only) is None

    [status] = run.parks
    question = status["inputQuestion"]
    assert (status["state"], question["kind"], question["deadEndKind"]) == (
        "awaiting_input", "dead_end", "stagnation")
    assert question["tasks"] == ["002-a"]
    assert question["splitChild"] == {
        "id": "002-a", "splitFrom": "002", "used": 3, "budget": 3}
    assert question["expiresAt"] is None
    fact = ("task 002-a, split from task 002, used up its progress budget "
            "(3 of 3 iterations)")
    go_on, ruling, replan = question["commands"]
    assert (go_on["command"], ruling["command"], replan["command"]) == (
        ANSWER, 'ralphctl amend parked-run 002-a "<new criteria>"', REPLAN)
    assert "one more progress budget of 3 iterations" in ruling["effect"]
    assert ("give task 002-a one more progress budget of 3 iterations"
            in go_on["effect"])
    for text in (question["text"], printed[0]):
        assert fact in text
        for command in (go_on, ruling, replan):
            assert command["command"] in text and command["effect"] in text
    assert run.hats.phases_seen == ["worker"] * 3
    assert run.wakes() == WAKE
    # it is not split a second time
    assert set(run.statuses()) == {"002", "002-a", "003"}
    nothing_was_archived(run)


@pytest.mark.parametrize("estimate,size", [(None, 3), (2, 4)])
def test_each_answer_gives_the_child_one_more_budget_of_the_same_size(
        parked_run, estimate, size):
    work = Claims(2 * size + 1)
    run = parked_run(split_plan(
        **({"estimatedIterations": estimate} if estimate else {})),
        {"worker": [work]})
    said: list[str] = []

    def supervisor(status):
        said.append(run.run_printed(commands_of(status["inputQuestion"])[0]))

    assert run.drive(supervisor, supervisor) == "succeeded"

    assert [p["inputQuestion"]["splitChild"] for p in run.parks] == [
        {"id": "002-a", "splitFrom": "002", "used": size, "budget": size}] * 2
    assert all("task 002-a gets one more progress budget" in s for s in said)
    # two whole budgets, one iteration of the third, and the one that is done
    assert work.assigned == ["002-a"] * (2 * size + 2) + ["003"]
    assert run.sup.run.read_answers()["progressGrants"] == [[1, "002-a"]] * 2
    assert run.wakes()[:2] == WAKE * 2
    nothing_was_archived(run)


def test_a_budget_spent_by_the_last_iteration_parks_before_exhausted(
        parked_run):
    run = parked_run(split_plan(), {"worker": [Claims(99)]}, iterations=4)

    assert run.drive(bare(run)) == "exhausted"

    [status] = run.parks
    assert status["inputQuestion"]["splitChild"]["id"] == "002-a"
    assert run.sup.run.read_status()["exhaustedBudget"] == "iterations"
    nothing_was_archived(run)


def test_a_restart_before_the_park_still_parks(parked_run):
    """The engine dies with the child's budget spent and nobody asked yet."""
    run = parked_run(split_plan(), {"worker": [Claims(99)]})
    run.sup._park_stagnation = lambda spent_child: (_ for _ in ()).throw(
        LeftParked())
    assert run.drive() is None
    assert run.parks == []

    run.restart()
    assert run.drive() is None

    assert run.parks[0]["inputQuestion"]["splitChild"]["id"] == "002-a"
    assert run.hats.phases_seen == ["worker"] * 3
    assert run.wakes() == WAKE


@pytest.mark.parametrize("question", ["gone", "put back"])
def test_the_budget_is_given_once_wherever_the_engine_dies(
        tmp_path, monkeypatch, capsys, question):
    """The engine dies after each write in turn, from the acceptance of the
    answer on. The restarted one gives the child one budget and asks nobody;
    with the question put back after the release, the park stands."""
    for count in itertools.count(1):
        where = tmp_path / str(count)
        where.mkdir()
        run = ParkedRun(where, monkeypatch, capsys, split_plan(),
                        {"worker": [Claims(6)]})
        assert run.drive() is None
        run.restart()
        made = dies_after(run.sup, count)
        parked = run.sup.run.read_status()

        def supervisor(status, run=run, made=made, count=count):
            done = run.ctl.run("answer", run.id)
            if done.returncode or len(made) >= count:
                raise LeftParked

        assert run.drive(supervisor) is None
        spent = "answered" not in run.sup.run.read_answers()
        assert run.sup.run.read_answers()["progressGrants"] == [[1, "002-a"]]
        if question == "put back":
            put_back(run, parked)
        parks, worked = len(run.parks), run.hats.phases_seen.count("worker")

        run.restart()
        assert run.drive() is None

        [again] = run.parks[parks:]
        assert again["inputQuestion"]["splitChild"]["used"] == 3
        stands = question == "put back" and spent
        assert (again["inputQuestion"]["questionId"]
                == parked["inputQuestion"]["questionId"]) is stands
        assert run.hats.phases_seen.count("worker") == (
            worked if stands else 6), (count, made)
        assert run.sup.run.read_answers()["progressGrants"] == [[1, "002-a"]]
        if spent:
            break
    assert count > 3


def test_a_new_plan_that_uses_the_childs_id_again_starts_a_new_budget(
        parked_run):
    def plan(sup, prompt=""):
        atomic_write_json(sup.run.root / "plan-proposal.json", {
            "version": 1, "tasks": [
                {"id": "002-a", "title": "other work", "dependsOn": [],
                 "successCriteria": "the other work is done"}]})
        return ok({"proposal_path": "plan-proposal.json", "summary": "planned"})

    run = parked_run(split_plan(), {"planning": [plan], "worker": [Claims(3)]})

    assert run.drive(lambda status: run.run_printed(REPLAN)) == "succeeded"

    assert run.sup.run.read_status()["approach"] == 2
    assert run.statuses() == {"002-a": "completed"}
    assert run.hats.phases_seen.count("worker") == 4
    # the worker that completed it was not held to a forced split
    assert run.events("contract.violation") == []
    assert "progressBudget" not in run.sup.run.read_status()
