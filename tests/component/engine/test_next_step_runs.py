"""The engine carries out what `scheduler.next_step` decides (v0.46 R4.1, R4.3):
it waits without starting an iteration, and it parks where nothing can move.

The real loop with scripted hats, the real API and the real `ralphctl`
(`tests.parklib`); the clock is fake and nothing sleeps."""

from __future__ import annotations

import itertools

import pytest

from ralphd.engine import deferral_poll
from ralphd.engine.state import atomic_write_json, utc_from_epoch, utcnow
from tests.component.engine.test_answers_survive_a_death import (
    ANSWERS,
    JUDGES,
    Parked,
)
from tests.component.engine.test_rulings_on_open_tasks import _unreachable
from tests.parklib import FAKE_NOW, ParkedRun, ok, reply, task

LATER = utc_from_epoch(FAKE_NOW + 3600)


@pytest.fixture
def parked_run(tmp_path, monkeypatch, capsys):
    def make(*tasks, script=None, phases=None, gates=None, **cfg) -> ParkedRun:
        run = ParkedRun(tmp_path, monkeypatch, capsys, list(tasks), script, **cfg)
        run.sup._deadline_epoch = FAKE_NOW + 10**9
        if phases:
            run.sup.run.write_tasks({**run.sup.run.read_tasks(), "phases": [
                {"id": p, "title": p, "gate": "closed"} for p in phases]})
        if gates:
            run.sup.run.update_status(preReviewGate=gates)
        return run
    return make


def answer(run):
    return lambda status: run.cli("answer", run.id)


def no_fault(run) -> None:
    assert not run.events("graph_fault")
    assert not [e for e in run.events("dead_end.detected")
                if e["kind"] in ("stagnation", "no_selectable")]


# -- waiting (R4.3) ---------------------------------------------------------------

def test_the_ready_task_runs_the_deferred_one_is_awaited_and_then_the_run_parks(
        parked_run):
    run = parked_run(
        task("001", "petitioned"), task("002", "pending", "001"),
        task("003", "pending", "002"), task("004", deferredUntil=LATER),
        task("005"))
    assert run.drive() is None

    assert run.hats.phases_seen == ["worker", "worker"]
    assert run.statuses() == {"001": "petitioned", "002": "pending",
                              "003": "pending", "004": "completed",
                              "005": "completed"}
    done = [e["taskId"] for e in run.events("task")
            if e["newStatus"] == "completed"]
    assert done == ["005", "004"]
    [waited] = run.events("deferred_wait")
    assert waited["taskId"] == "004"
    [park] = run.parks
    assert park["inputQuestion"]["kind"] == "petition_hold"
    assert park["inputQuestion"]["heldTasks"][0]["dependents"] == ["002", "003"]
    no_fault(run)


def test_answers_that_change_nothing_start_no_iteration_and_make_no_stall(
        parked_run):
    """More of them than iterations without progress are allowed."""
    run = parked_run(task("001", "petitioned"), task("002", "pending", "001"))
    used = run.sup.iterations_used
    assert run.drive(*[answer(run)] * 4) is None
    assert [p["inputQuestion"]["kind"] for p in run.parks] == ["petition_hold"] * 5
    assert run.hats.phases_seen == [] and run.sup.iterations_used == used
    no_fault(run)


def test_a_condition_that_is_polled_many_times_starts_no_iteration(parked_run):
    run = parked_run(task(
        "001", deferredUntil=utc_from_epoch(FAKE_NOW + 4000), deferredCondition={
            "cmd": "test -e ready", "pollEvery": 30,
            "pollStartedAt": utc_from_epoch(FAKE_NOW),
            "deadlineAt": utc_from_epoch(FAKE_NOW + 4000)}))
    clock = itertools.count(FAKE_NOW, 7)
    run.sup._now_epoch = lambda: float(next(clock))
    polls: list[list[str]] = []

    async def poll(cmd, **_kw):
        polls.append(list(run.hats.phases_seen))
        return deferral_poll.PollResult(0 if len(polls) == 6 else 1, False, "")

    run.sup._poll_runner = poll
    assert run.drive() == "succeeded"
    assert polls == [[]] * 6        # no hat had run before the last of them
    assert run.statuses() == {"001": "completed"}
    no_fault(run)


# -- spent attempts (row 3) ---------------------------------------------------------

@pytest.mark.parametrize("others", [[], [task("002"), task("003", "pending", "002")]],
                         ids=["the last", "others can run"])
def test_a_spent_task_with_nothing_behind_it_parks_once(parked_run, others):
    spent = task("001", "failed", failureKind="validation-exhausted",
                 validationAttempts=3)
    run = parked_run(spent, *others)
    assert run.drive(answer(run)) == "succeeded"

    [park] = run.parks
    assert park["inputQuestion"]["deadEndKind"] == "validation_exhausted"
    assert run.statuses() == {"001": "failed", **{
        t["id"]: "completed" for t in others}}
    # a plan that ends with the last task is reviewed at once; of one that was
    # finished already, the worker is asked once
    assert run.hats.phases_seen == ["worker"] * (len(others) or 1) + ["review"]


# -- gates --------------------------------------------------------------------------

def test_a_phase_whose_only_task_is_petitioned_is_not_reviewed(parked_run):
    run = parked_run(task("001", "petitioned", phase="one"),
                     task("002", phase="two"), phases=["one", "two"])
    assert run.drive() is None
    [park] = run.parks
    assert park["inputQuestion"]["kind"] == "petition_hold"
    assert park["inputQuestion"]["heldTasks"][0]["dependents"] == ["002"]
    assert run.hats.phases_seen == []


def a_gate_pass(**entry) -> dict:
    return {"a1-final-1": {"approach": 1, "judge": "review",
                           "cureTaskIds": ["cure"], "state": "pending", **entry}}


REPAIR = {"repairTaskId": "repair", "state": "repair", "exitStatus": 1}


@pytest.mark.parametrize("status,kind", [("petitioned", "petition_hold"),
                                         ("failed", "dead_end")])
@pytest.mark.parametrize("waited", ["cure", "repair"])
def test_the_pre_review_gate_waits_for_a_ruling_and_no_answer_opens_it(
        parked_run, waited, status, kind):
    """R4.1: a petitioned or failed cure, or repair task, keeps it closed."""
    gate_runs: list[str] = []

    async def gate(cmd, **_kw):
        gate_runs.append(cmd)
        return deferral_poll.PollResult(0, False, "")

    tasks = [task("cure", status if waited == "cure" else "completed",
                  origin="review-cure"), task("sweep", sweep=True)]
    if waited == "repair":
        tasks.append(task("repair", status, gateRepairFor="a1-final-1"))
    run = parked_run(*tasks, pre_review_gate_cmd="make strict-gate",
                     gates=a_gate_pass(**(REPAIR if waited == "repair" else {})))
    run.sup._gate_runner = gate

    def ruled(answered):
        doc = run.sup.run.read_tasks()
        next(t for t in doc["tasks"] if t["id"] == waited)["status"] = "pending"
        run.sup.run.write_tasks(doc)
        run.cli("answer", run.id)

    assert run.drive(answer(run), ruled) == "succeeded"

    for park in run.parks:
        question = park["inputQuestion"]
        assert question["kind"] == kind
        assert (f"pre-review gate stays closed until {waited} is settled or "
                "replaced") in question["text"]
        assert "does not open" in question["text"]
    assert len(run.parks) == 2
    # the gate ran once the task was done, before what it holds back
    assert gate_runs == ["make strict-gate"]
    assert run.hats.phases_seen[:2] == ["worker", "worker"]
    assert run.statuses()["sweep"] == "completed"


def test_the_gate_reruns_once_a_failed_repair_task_is_replaced(parked_run):
    gate_runs: list[list[str]] = []

    async def gate(cmd, **_kw):
        gate_runs.append([t for t, s in run.statuses().items() if s == "completed"])
        return deferral_poll.PollResult(0, False, "")

    run = parked_run(
        task("cure", "completed", origin="review-cure"),
        task("repair", "failed", gateRepairFor="a1-final-1"),
        task("instead", supersedes=["repair"]), task("sweep", sweep=True),
        pre_review_gate_cmd="make strict-gate", gates=a_gate_pass(**REPAIR))
    run.sup._gate_runner = gate
    assert run.drive() == "succeeded"
    assert gate_runs == [["cure", "instead"]] and not run.parks
    [record] = run.sup.run.read_status()["preReviewGate"].values()
    assert record["state"] == "passed"


# -- a restart is no exception to the order --------------------------------------------

def killed_in_review(run) -> None:
    for n, meta in ((1, {"phase": "worker", "endedAt": utcnow()}),
                    (2, {"phase": "review"})):
        atomic_write_json(run.sup.run.iteration_dir(n) / "meta.json",
                          {"number": n, "startedAt": utcnow(), **meta})
    atomic_write_json(run.sup.run.review_early_verdict_file,
                      {"approach": 1, "verdict": "verified", "reason": "early"})


def asked(reason):
    return lambda run: run.sup.run.emit(
        "operator_escalation", reason=reason, approach=1)


STOPPED = {
    "killed in the review": killed_in_review,
    "an incurable finding": asked("rejected_incurable"),
    "the last approach": asked("rejected_last_approach"),
    "a judge's finding": asked("operator_input_needed"),
    "the deadline": lambda run: run.sup.run.emit(
        "review_deadline_unreviewed", approach=1)}


@pytest.mark.parametrize("stopped", STOPPED)
@pytest.mark.parametrize("status,hats,parks", [
    ("completed", ["review"], 0),
    ("pending", ["worker", "review"], 0),
    # a finished plan asks the worker once, and is then reviewed
    ("awaiting-validation", ["verify", "worker", "review"], 0),
    ("petitioned", [], 1)])
def test_a_run_stopped_at_the_final_review_goes_on_with_what_runs_first(
        parked_run, stopped, status, hats, parks):
    run = parked_run(task("001", "validated"), task("002", status),
                     vigilant=status == "awaiting-validation",
                     script={"verify": [lambda sup, prompt="": ok(
                         {"task_id": "002", "verdict": "verified"})]})
    STOPPED[stopped](run)
    assert run.drive() == (None if parks else "succeeded")
    assert run.hats.phases_seen == hats
    assert [p["inputQuestion"]["kind"] for p in run.parks] == (
        ["petition_hold"] * parks)
    # no later review may conclude on what the dead one had noted
    if stopped == "killed in the review" and status != "completed":
        assert not run.sup.run.review_early_verdict_file.exists()


# -- nor is an answer, or a judge that is asked again ------------------------------------

@pytest.mark.parametrize("judge", ["review", "verdict_gate"])
@pytest.mark.parametrize("status,hats,park", [
    ("completed", [], None),
    ("pending", ["worker", "review"], None),
    ("awaiting-validation", ["verify", "worker", "review"], None),
    ("failed", [], "dead_end"),
    ("petitioned", [], "petition_hold")])
def test_an_answered_park_goes_on_with_what_runs_first(
        parked_run, judge, status, hats, park):
    """The plan changed while the run was parked `verified_unchanged` and its
    engine was gone: the judge of that park is asked only when its turn comes."""
    run = parked_run(
        task("001", "validated"), task("002", "validated"),
        vigilant=status == "awaiting-validation",
        peer_verdict_gate=judge == "verdict_gate", script={
            "verdict_gate": [reply(verdict="verified")],
            "verify": [reply(task_id="002", verdict="verified")]})
    key = run.sup._review_state_key()
    if judge == "review":
        run.sup._record_review_dispatch_key(1, key)
        run.sup._record_deferred_verified_key(1, ["a steer"])
    else:
        run.sup._record_gate_judged_key(1, key)
    assert run.drive() is None
    assert run.parks[0]["pauseReason"] == "verified_unchanged"
    assert run.parks[0]["inputQuestion"]["judge"] == judge

    doc = run.sup.run.read_tasks()
    doc["tasks"][1].update(status=status, **(
        {"failureKind": "validation-exhausted"} if status == "failed" else {}))
    run.sup.run.write_tasks(doc)
    run.sup._workspace_head_sha = lambda: "another head"
    asked_before = len(run.hats.phases_seen)
    run.restart()
    run.sup._workspace_head_sha = lambda: "another head"
    assert run.drive(answer(run)) == (None if park else "succeeded")
    judges = [] if park else [judge] if judge not in hats else []
    assert run.hats.phases_seen[asked_before:] == hats + judges
    assert [p["inputQuestion"]["kind"] for p in run.parks[2:]] == (
        [park] if park else [])


@pytest.mark.parametrize("judge", ["gate", "phase-review", "phase-gate"])
def test_waiving_the_findings_ends_no_run_past_an_open_petition(
        tmp_path, monkeypatch, capsys, judge):
    """Nor does it open a phase gate or ask the peer gate. (At a question of the
    final review the command is refused: `test_answer_outcomes.py`.)"""
    job = Parked(tmp_path, monkeypatch, capsys, judge)
    run, calls = job.run, dict(job.calls)
    doc = run.sup.run.read_tasks()
    phase = {"phase": "a"} if doc.get("phases") else {}
    doc["tasks"].append(task("009", "petitioned", **phase))
    run.sup.run.write_tasks(doc)
    assert run.drive(job.answer(*ANSWERS["waive"])) is None
    assert run.parks[-1]["inputQuestion"]["kind"] == "petition_hold"
    assert job.calls == calls and not run.events("phase_gate.passed")
    assert run.sup.run.read_status().get("verdict") != "verified"

    def ruled(status):
        run.cli("amend", run.id, "009", "--waive", "--petition", "P1", "not needed")
        run.cli("answer", run.id)

    run.restart()
    assert run.drive(ruled) == "succeeded"
    assert job.calls["review"] > calls["review"]


@pytest.mark.parametrize("scope", ["plan", "phase"])
@pytest.mark.parametrize("judge", ["review", "verdict_gate"])
def test_a_judge_that_waits_gives_way_to_a_task_that_a_ruling_reopens(
        parked_run, judge, scope):
    """The endpoint is out while the judge is asked; the ruling comes during
    the wait, and the judge is asked again after the task is done."""
    verified = reply(verdict="verified")
    phase = {"phase": "one"} if scope == "phase" else {}
    run = parked_run(
        task("001", "validated", **phase), task("002", "failed", **phase),
        *([task("003", phase="two")] if phase else []),
        phases=["one", "two"] if phase else None,
        peer_verdict_gate=judge == "verdict_gate", infra_outage_budget_s=60.0,
        script={"review": [verified], "verdict_gate": [verified],
                judge: [_unreachable, verified]})

    async def backoff(seconds):
        run.cli("amend", run.id, "002", "--reopen", "the device is back")
        return seconds, False

    run.sup._wait_out_backoff = backoff
    assert run.drive() == "succeeded"
    seen = run.hats.phases_seen
    first = seen.index(judge)
    assert seen[first:first + 3] == [judge, "worker", "review"]
    assert set(run.statuses().values()) <= {"validated", "completed"}


def test_an_early_verdict_ends_no_run_past_a_task_that_a_ruling_reopened(
        parked_run):
    """The attempt noted `verified`, was ruled past, and hit its time limit."""
    def cut_off(sup, prompt=""):
        atomic_write_json(sup.run.review_early_verdict_file,
                          {"approach": 1, "verdict": "verified", "reason": "early"})
        run.cli("amend", run.id, "002", "--reopen", "the device is back")
        result = ok({})
        result.timed_out, result.final_text = True, ""
        return result

    run = parked_run(task("001", "validated"), task("002", "failed"),
                     script={"review": [cut_off, reply(verdict="verified")]})
    assert run.drive() == "succeeded"
    assert run.hats.phases_seen == ["worker", "review", "worker", "review"]
    assert run.statuses()["002"] == "completed"
    assert "provisionalVerdict" not in run.sup.run.read_status()


def in_the_third_phase(parked_run, judge, *replies, cfg=None) -> ParkedRun:
    """Phase `one` has passed and the judge of phase `two` is asked: `replies`
    are what it says, in order."""
    verified = reply(verdict="verified")
    run = parked_run(
        task("001", "failed", phase="one"),
        task("002", "validated", phase="two"),
        task("003", phase="three"),
        phases=["one", "two", "three"],
        peer_verdict_gate=judge == "verdict_gate", **(cfg or {}),
        script={"review": [verified], "verdict_gate": [verified],
                judge: [*replies, verified]})
    doc = run.sup.run.read_tasks()
    doc["phases"][0]["gate"] = "passed"
    run.sup.run.write_tasks(doc)
    return run


def dispatched_with(run) -> list[tuple[str, str]]:
    """Each hat of `run` from now on, with the status of task 001 then."""
    seen: list[tuple[str, str]] = []
    real = run.sup._run_iteration_once

    async def spy(phase, *args, **kwargs):
        seen.append((phase, run.statuses()["001"]))
        return await real(phase, *args, **kwargs)

    run.sup._run_iteration_once = spy
    return seen


def reopen(run, task_id) -> None:
    run.cli("amend", run.id, task_id, "--reopen", "the device is back")


def cut_off_after_a_ruling(run):
    """A truncated reply, for which the judge is asked again; the ruling on
    task 001 came while it ran."""
    def say(sup, prompt=""):
        reopen(run[0], "001")
        result = ok({})
        result.final_text, result.output_truncated = "", True
        return result
    return say


@pytest.mark.parametrize("wait", ["outage", "judge-retry"])
@pytest.mark.parametrize("judge", ["review", "verdict_gate"])
def test_a_phase_judge_gives_way_to_work_reopened_in_a_passed_phase(
        parked_run, judge, wait):
    made: list[ParkedRun] = []
    first = _unreachable if wait == "outage" else cut_off_after_a_ruling(made)
    run = in_the_third_phase(parked_run, judge, first,
                             cfg={"infra_outage_budget_s": 60.0})
    made.append(run)

    async def backoff(seconds):
        reopen(run, "001")
        return seconds, False

    run.sup._wait_out_backoff = backoff
    seen = dispatched_with(run)
    assert run.drive() == "succeeded"
    at = [phase for phase, _ in seen].index(judge)
    # the task is done before any judge is asked again, and phase `two` is then
    # judged from its review on, before phase `three`'s work
    again = ["review", "verdict_gate"] if judge == "verdict_gate" else ["review"]
    assert seen[at:at + 3 + len(again)] == [
        (judge, "failed"), ("worker", "in-progress"),
        *((hat, "completed") for hat in again), ("worker", "completed")]
    assert [e["planPhase"] for e in run.events("phase_gate.passed")] == [
        "two"]


@pytest.mark.parametrize("judge", ["review", "verdict_gate"])
def test_a_phase_judge_is_not_asked_first_past_work_of_a_passed_phase(
        parked_run, judge):
    """The ruling came after the order was read, before the first question."""
    run = in_the_third_phase(parked_run, judge)
    name = {"review": "_run_review_iteration",
            "verdict_gate": "_dispatch_verdict_gate"}[judge]
    real = getattr(run.sup, name)

    async def ruled_first(*args, **kwargs):
        if run.statuses()["001"] == "failed":
            reopen(run, "001")
        return await real(*args, **kwargs)

    setattr(run.sup, name, ruled_first)
    seen = dispatched_with(run)
    assert run.drive() == "succeeded"
    assert (judge, "failed") not in seen and (judge, "pending") not in seen
    hats = [phase for phase, _ in seen]
    assert hats.index("worker") < hats.index(judge)


@pytest.mark.parametrize("judge", ["review", "verdict_gate"])
def test_a_phase_judge_is_asked_again_past_work_of_a_later_phase(
        parked_run, judge):
    """The ruling gives back nothing that runs before the phase's review."""
    run = in_the_third_phase(parked_run, judge, _unreachable,
                             cfg={"infra_outage_budget_s": 60.0})
    doc = run.sup.run.read_tasks()
    doc["tasks"][2]["status"] = "failed"
    run.sup.run.write_tasks(doc)

    async def backoff(seconds):
        reopen(run, "003")
        return seconds, False

    run.sup._wait_out_backoff = backoff
    seen = dispatched_with(run)
    assert run.drive() == "succeeded"
    hats = [phase for phase, _ in seen]
    at = hats.index(judge)
    assert hats[at:at + 2] == [judge, judge]
    assert run.statuses()["003"] == "completed"


# -- a circle through a gate (rows 5 and 6) -------------------------------------------

def behind_a_later_phase() -> list[dict]:
    return [task("001", "pending", "002", phase="one", deferredBehind=["002"],
                 deferredBehindAdded=["002"], deferredReason="after 002"),
            task("002", phase="two")]


def test_a_circle_through_a_phase_gate_is_replanned(parked_run):
    told: list[str] = []

    def plan(sup, prompt=""):
        told.append(prompt)
        atomic_write_json(sup.run.root / "plan-proposal.json", {
            "version": 1, "tasks": [{"id": "010", "title": "one piece",
                                     "successCriteria": "it works"}]})
        return ok({"proposal_path": "plan-proposal.json", "summary": "planned"})

    run = parked_run(*behind_a_later_phase(), phases=["one", "two"],
                     script={"planning": [plan]})
    assert run.drive() == "succeeded"

    [fault] = run.events("graph_fault")
    assert (fault["kind"], fault["repeated"]) == ("cycle", False)
    assert fault["cycleTaskIds"] == ["001", "002"]
    [prompt] = told
    for edge in ("001 -> 002", "002 -> the gate of phase one",
                 "the gate of phase one -> 001"):
        assert edge in prompt
    assert run.hats.phases_seen[0] == "planning" and not run.parks
    assert run.statuses() == {"010": "completed"}


def test_the_second_circle_parks_and_the_question_names_the_gate(parked_run):
    run = parked_run(*behind_a_later_phase(), phases=["one", "two"])
    run.sup.run.update_status(graphFaultApproaches=[1])
    assert run.drive() is None

    [park] = run.parks
    question = park["inputQuestion"]
    assert question["deadEndKind"] == "no_selectable"
    for said in ("task 001 depends on 002", "task 002 waits for the gate of "
                 "phase one", "the gate of phase one waits for task 001"):
        assert said in question["saw"]
    assert run.hats.phases_seen == []
