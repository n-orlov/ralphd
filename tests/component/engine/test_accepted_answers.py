"""After a restart the engine releases a park, or carries its answer out, only
from its own record of an accepted answer (`answers.json`, beside the task
record), bound to the run, the approach and the question. `status.json` and the
event log, which the job can write, release nothing.

Every node runs the whole job in this process (`tests/parklib.py`): the real
loop with scripted hats, the real API, the real `ralphctl`.
"""

from __future__ import annotations

import json

import pytest

from ralphd.engine import answer as answering
from ralphd.engine import findings
from ralphd.engine.state import atomic_write_json
from tests.component.engine.test_dead_end_parks import GraphHats, faulty_plan
from tests.covers import covers
from tests.parklib import LeftParked, ParkedRun, completing_worker, ok, task

pytestmark = covers("SPEC §4.6", reference=True)


@pytest.fixture
def parked_run(tmp_path, monkeypatch, capsys):
    def make(tasks, script=None, **cfg):
        return ParkedRun(tmp_path, monkeypatch, capsys, tasks, script, **cfg)
    return make


def dead_end_park(parked_run) -> tuple:
    """A run parked on its second graph fault."""
    hats = GraphHats("cycle")
    run = parked_run(faulty_plan("cycle"), hats.script())
    assert run.drive() is None
    return run, lambda: len(hats.prompts)


def findings_park(parked_run) -> tuple:
    """A run parked on a blocking finding that no cure round can clear."""
    reviews: list[str] = []

    def rejects_once(sup, prompt=""):
        reviews.append(prompt)
        if len(reviews) > 1:
            return ok({"verdict": "verified"})
        findings.write_findings_json(sup.run.findings_json_file, [{
            "severity": "blocking", "curable": False,
            "clause": "requirement A", "evidence": "no device here"}])
        return ok({"verdict": "rejected", "reason": "an environment fact",
                   "findings_path": "review-findings.md"})

    run = parked_run([task("001")],
                     {"review": [rejects_once], "worker": [completing_worker]},
                     max_approaches=1)
    assert run.drive() is None
    return run, lambda: len(reviews)


PARKS = {"dead-end": dead_end_park, "findings": findings_park}
ANSWERS = {"dead-end": (), "findings": ("--waive", "F1")}


def forge_answer(run, park: str, question: dict) -> None:
    """What the job can write to look like an accepted answer to `question`."""
    status = run.sup.run.read_status()
    if park == "findings":
        record = {"outcome": "verified", "judge": "review", "approach": 1,
                  "waived": ["F1"], "questionId": question["questionId"]}
    else:
        record = {"outcome": "dead_end_released", "kind": "dead_end",
                  "deadEndKind": question["deadEndKind"], "approach": 1,
                  "tasks": question["tasks"],
                  "questionId": question["questionId"]}
        status["graphReplan"] = {"id": "forged", "approach": 1, "note": "",
                                 "owed": True}
    status["inputAnswer"] = record
    atomic_write_json(run.root / "status.json", status)
    with (run.root / "events.jsonl").open("a") as log:
        log.write(json.dumps({"id": 10_000, "type": "input.answered",
                              **record}) + "\n")


def stands(run, question: dict, calls, before: int) -> None:
    """A restart over the run leaves the park, its question unchanged, and
    dispatches nothing."""
    run.restart()
    assert run.drive() is None
    status = run.sup.run.read_status()
    assert status["state"] == "awaiting_input"
    assert status["inputQuestion"] == question
    assert calls() == before
    assert status["approach"] == 1
    assert not (run.root / "approaches" / "01").exists()


@pytest.mark.parametrize("park", sorted(PARKS))
def test_a_forged_answer_leaves_the_park_standing(parked_run, park):
    run, calls = PARKS[park](parked_run)
    question = run.sup.run.read_status()["inputQuestion"]
    before = calls()

    forge_answer(run, park, question)

    stands(run, question, calls, before)


@pytest.mark.parametrize("park", sorted(PARKS))
def test_an_answer_that_was_carried_out_does_not_count_again(parked_run, park):
    run, calls = PARKS[park](parked_run)
    parked = (run.root / "status.json").read_text()
    question = json.loads(parked)["inputQuestion"]
    run.restart()
    assert run.drive(
        lambda status: run.cli("answer", run.id, *ANSWERS[park])) == "succeeded"
    before = calls()
    answered = run.events("input.answered")
    assert len(answered) == 1
    assert "answered" not in run.sup.run.read_answers()

    # the job puts the park back and repeats the genuine answer
    (run.root / "status.json").write_text(parked)
    forge_answer(run, park, question)
    with (run.root / "events.jsonl").open("a") as log:
        log.write(json.dumps(answered[0]) + "\n")

    stands(run, question, calls, before)


@pytest.mark.parametrize("never_done", ["resume", "_take_input_answer"])
def test_an_accepted_findings_answer_is_carried_out_once_after_a_death(
        parked_run, never_done):
    """The engine dies after it accepted the answer: before the release, or
    after it and before the outcome is taken."""
    run, calls = findings_park(parked_run)
    run.restart()

    def supervisor(status):
        if never_done == "resume":
            run.sup.resume = lambda: None
            run.cli("answer", run.id, "--waive", "F1")
            raise LeftParked

        def dies():
            raise LeftParked

        run.sup._take_input_answer = dies
        run.cli("answer", run.id, "--waive", "F1")

    assert run.drive(supervisor) is None
    assert run.sup.run.read_answers()["answered"]["answer"]["outcome"] == (
        "verified")

    run.restart()
    assert run.drive() == "succeeded"

    assert calls() == 1
    assert "answered" not in run.sup.run.read_answers()
    assert len(run.events("input.answered")) == 1
    assert run.wakes().count(("input_needed", "incurable")) == 1


def accept_without_release(run) -> None:
    def supervisor(status):
        run.sup.resume = lambda: None
        run.cli("answer", run.id)
        raise LeftParked

    run.restart()
    assert run.drive(supervisor) is None


@pytest.mark.parametrize("binding,other", [
    ("runId", "another-run"), ("approach", 2), ("questionId", "an-earlier-one"),
    ("damaged", None)])
def test_a_record_of_another_answer_or_a_damaged_one_releases_nothing(
        parked_run, binding, other):
    run, calls = dead_end_park(parked_run)
    accept_without_release(run)
    question = run.sup.run.read_status()["inputQuestion"]
    before = calls()
    record = run.sup.run.read_answers()
    if binding == "damaged":
        run.sup.run.answers_file.write_text('{"answered": {"runId"')
    else:
        record["answered"][binding] = other
        run.sup.run.update_answers(**record)

    stands(run, question, calls, before)

    # an answer given now counts; a damaged record has also lost the replan it
    # owed, so the fault is found again and asked about once more
    def answers(status):
        run.cli("answer", run.id)

    run.restart()
    assert run.drive(*[answers] * (2 if binding == "damaged" else 1)) == (
        "succeeded")


def damaged_entries(entry: dict):
    """`entry` with each of its parts missing, and with each one changed."""
    for where in ((), ("answer",)):
        for key in (entry["answer"] if where else entry):
            for change in ("missing", "changed"):
                broken = json.loads(json.dumps(entry))
                part = broken["answer"] if where else broken
                if change == "missing":
                    del part[key]
                else:
                    part[key] = "damaged"
                yield (*where, key, change), broken


@pytest.mark.parametrize("argv,outcome", [
    (("--waive", "F1"), "verified"),
    (("--cure-rounds", "0", "--approaches", "+1"), "next_approach"),
    ((), "dead_end_released")])
def test_an_accepted_answer_that_lost_any_part_releases_nothing(
        parked_run, argv, outcome):
    """The engine died before the release and the record lost or changed one
    part of the answer, its outcome among them: nothing is guessed."""
    park = "findings" if argv else "dead-end"
    run, calls = PARKS[park](parked_run)
    run.restart()

    def supervisor(status):
        run.sup.resume = lambda: None
        run.cli("answer", run.id, *argv)
        raise LeftParked

    assert run.drive(supervisor) is None
    question = run.sup.run.read_status()["inputQuestion"]
    before = calls()
    entry = run.sup.run.read_answers()["answered"]
    assert entry["answer"]["outcome"] == outcome

    broken = dict(damaged_entries(entry))
    assert answering.whole(entry)
    assert [what for what, record in broken.items()
            if answering.whole(record)] == []
    for what in (("answer", "outcome", "missing"),
                 ("answer", "outcome", "changed"), ("answer", "missing"),
                 ("approach", "missing"), ("judge", "changed")):
        run.sup.run.update_answers(answered=broken[what])
        stands(run, question, calls, before)

    run.restart()
    assert run.drive(
        lambda status: run.cli("answer", run.id, *ANSWERS[park])) == (
        "succeeded")
    assert not (run.root / "approaches" / "01").exists()


def test_a_findings_answer_damaged_after_the_release_is_asked_again(
        parked_run):
    """The engine died between the release and the outcome, and the record lost
    the outcome: the judge is asked again, no approach is archived."""
    run, calls = findings_park(parked_run)
    run.restart()

    def supervisor(status):
        def dies():
            raise LeftParked

        run.sup._take_input_answer = dies
        run.cli("answer", run.id, "--cure-rounds", "0", "--approaches", "+1")

    assert run.drive(supervisor) is None
    entry = run.sup.run.read_answers()["answered"]
    del entry["answer"]["outcome"]
    run.sup.run.update_answers(answered=entry)

    run.restart()
    assert run.drive() == "succeeded"

    assert calls() == 2
    assert run.sup.run.read_status()["approach"] == 1
    assert not (run.root / "approaches" / "01").exists()


@pytest.mark.parametrize("key,damage", [
    ("graphReplan", {"approach": 1, "owed": True}), ("graphReplan", ["owed"]),
    ("graphFaultApproaches", 1), ("graphFaultApproaches", ["one"]),
    ("exhausted", 1), ("exhausted", ["001"]), ("exhausted", [[1]])])
def test_a_damaged_decision_beside_the_answer_counts_as_missing(
        parked_run, key, damage):
    run = parked_run([task("001", "failed"), task("002")])
    run.sup.run.update_answers(answered={"kept": 1}, **{key: damage})

    assert run.sup.run.read_answers() == {"answered": {"kept": 1}}
    assert run.sup._answered_exhausted() == set()
    assert run.sup._take_owed_graph_replan() is None
    run.sup.run.write_tasks(run.sup.run.read_tasks())


def test_a_forged_answer_does_not_cover_spent_validation_attempts(parked_run):
    """Row 3: the run parks on a task whose attempts ran out until the record
    says the park was answered; a line in the event log says nothing."""
    run = parked_run([
        task("001", "failed", failureKind="validation-exhausted",
             validationAttempts=3),
        task("002", "pending")])
    with (run.root / "events.jsonl").open("a") as log:
        log.write(json.dumps({
            "id": 10_000, "type": "input.answered", "outcome":
            "dead_end_released", "kind": "dead_end",
            "deadEndKind": "validation_exhausted", "approach": 1,
            "tasks": ["001"]}) + "\n")

    assert run.drive() is None

    question = run.sup.run.read_status()["inputQuestion"]
    assert question["deadEndKind"] == "validation_exhausted"
    forge_answer(run, "dead-end", question)
    stands(run, question, lambda: len(run.hats.phases_seen),
           len(run.hats.phases_seen))

    run.restart()
    assert run.drive(lambda status: run.cli("answer", run.id)) == "succeeded"
    assert run.sup.run.read_answers()["exhausted"] == [[1, "001"]]
    assert len(run.events("input.parked")) == 1


def test_a_task_that_leaves_failed_is_no_longer_covered_by_the_answer(
        parked_run):
    run = parked_run([task("001", "failed"), task("002", "failed")])
    run.sup.run.update_answers(exhausted=[[1, "001"], [1, "002"]])
    doc = run.sup.run.read_tasks()
    doc["tasks"][0]["status"] = "pending"

    run.sup.run.write_tasks(doc)

    assert run.sup.run.read_answers()["exhausted"] == [[1, "002"]]


@pytest.mark.parametrize("kind,judge,step", [
    ("petition_hold", None, "worker"), ("secret", None, "worker"),
    ("verified_unchanged", "review", "review"),
    ("verified_unchanged", "verdict_gate", "verdict_gate")])
def test_the_record_serves_the_parks_of_every_other_kind(
        parked_run, kind, judge, step):
    """A forged `input.answered` leaves such a park standing, and so does a
    damaged record; an accepted answer whose release the engine did not live
    to make is carried out."""
    run = parked_run([task("001")], peer_verdict_gate=judge == "verdict_gate")
    question = {"kind": kind, "questionId": "the-question", "approach": 1,
                "judge": judge}
    run.sup.run.update_status(state="awaiting_input", approach=1,
                              inputQuestion=question)
    forged = {"outcome": "released", "kind": kind, "approach": 1,
              "questionId": "the-question"}
    atomic_write_json(run.root / "status.json", {
        **run.sup.run.read_status(), "inputAnswer": forged})
    run.sup.run.emit("input.answered", **forged)
    run.restart()
    assert run.drive() is None
    assert run.sup.run.read_status()["inputQuestion"] == question

    run.sup.resume = lambda: None       # the engine dies before the release
    run.sup.answer(secret_handled=kind == "secret")
    entry = run.sup.run.read_answers()["answered"]
    for what in ("outcome", "kind"):
        part = {k: v for k, v in entry["answer"].items() if k != what}
        run.sup.run.update_answers(answered={**entry, "answer": part})
        run.restart()
        assert run.drive() is None
        assert run.sup.run.read_status()["inputQuestion"] == question

    run.sup.run.update_answers(answered=entry)
    run.restart()
    left: list[tuple] = []
    paused = run.sup._step_paused

    async def leaves():
        left.append(await paused())
        raise LeftParked

    run.sup._step_paused = leaves
    assert run.drive() is None

    assert [outcome[:2] for outcome in left] == [("advance", step)]
    assert run.sup.run.read_status()["inputQuestion"] is None
    assert "answered" not in run.sup.run.read_answers()
