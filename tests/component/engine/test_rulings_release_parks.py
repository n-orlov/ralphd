"""PRD v0.46 R3.4, R4.2 and R4.5: a ruling ends the park that it resolves, with no
`answer`; a run that waits takes it at once; one that no engine serves takes it at
the resume.

The real loop with scripted hats, the real API and the real `ralphctl`
(`tests.parklib`); the clock is fake and nothing sleeps. That each ruling is applied
once is in `test_rulings_applied.py`."""

from __future__ import annotations

import asyncio
import itertools
import json
import socket

import pytest

from ralphd.engine import deferral_poll
from ralphd.engine.state import utc_from_epoch
from tests.component.engine.test_answers_survive_a_death import Parked, put_back
from tests.component.engine.test_petition_filing import (
    Died,
    _die_before_write,
    left,
)
from tests.component.engine.test_petition_hold_park import calls, petitions_about
from tests.component.engine.test_stagnation_parks import STALLED, Claims, split_plan
from tests.conftest import _real_asyncio_sleep
from tests.covers import covers
from tests.event_wait import scaled
from tests.parklib import (
    FAKE_NOW,
    LeftParked,
    ParkedRun,
    completing_worker,
    ok,
    task,
)

pytestmark = covers("SPEC §5.3")

NEW = "The export holds the first ten rows."
CRITERIA = "The export opens offline. It holds every row of `data.csv`."
SPENT = {"failureKind": "validation-exhausted", "validationAttempts": 3}
FORMS = {
    "text": [NEW],
    "clause": ["--clause", "The export opens offline", "It opens online"],
    "clause-waive": ["--clause", "The export opens offline.", "--waive", "no viewer"],
    "reopen": ["--reopen", "there is a viewer"],
    "waive": ["--waive", "not needed"]}


def ruled_on(status: str, **over) -> dict:
    return {**task("001", status, successCriteria=CRITERIA), **over}


# each row of R1's table that a ruling answers: the plan, the park's kind
def petitioned():
    return [ruled_on("petitioned"), task("002", "pending", "001")], {}, "petition_hold"


def spent():
    return [ruled_on("failed", **SPENT), task("002")], {}, "validation_exhausted"


def dead():
    return [ruled_on("failed", failureKind="requirement-unmet"),
            task("002", "pending", "001")], {}, "unreachable"


def skipped():
    return [ruled_on("skipped"), task("002", "pending", "001")], {}, "unreachable"


def stalled():
    """Two more idle iterations after the ruling are no stall: the count is fresh."""
    return [ruled_on("pending"), task("002", "pending", "001")], {
        "worker": [*[STALLED] * 5, completing_worker]}, "stagnation"


def spent_child():
    plan = split_plan(successCriteria=CRITERIA)
    return plan, {"worker": [Claims(5)]}, "stagnation"


ROWS = {"2": petitioned, "3": spent, "4, failed": dead, "4, skipped": skipped,
        "7": stalled, "8": spent_child}
CASES = [(row, form) for row, form in itertools.product(ROWS, FORMS)
         # `--reopen` is for a task that a worker no longer holds
         if not (form == "reopen" and row in ("7", "8"))]


@pytest.fixture
def run_of(tmp_path, monkeypatch, capsys):
    def make(tasks, script=None, where=".", **cfg) -> ParkedRun:
        (tmp_path / where).mkdir(exist_ok=True)
        run = ParkedRun(tmp_path / where, monkeypatch, capsys, tasks, script, **cfg)
        run.sup._deadline_epoch = FAKE_NOW + 10**9
        return run
    return make


def question(run) -> dict:
    return run.sup.run.read_status()["inputQuestion"]


def amend(run, tid: str, *argv: str) -> dict:
    """The real command, with the petition that the question names."""
    of = [p["id"] for p in run.sup.run.read_tasks().get("petitions") or []
          if p["task"] == tid and p["state"] == "open"]
    return json.loads(run.cli("--json", "amend", run.id, tid, *argv,
                              *(["--petition", of[0]] if of else [])))


def kind(q: dict) -> str:
    return q.get("deadEndKind") or q["kind"]


def ended_well(run, tid: str, form: str) -> None:
    """Everything is done, in one park that nobody answered by `answer`."""
    done = {t: s for t, s in run.statuses().items() if s != "superseded"}
    assert done.pop(tid) == ("skipped" if form == "waive" else "completed")
    assert set(done.values()) == {"completed"}
    assert len(run.events("input.parked")) == 1
    assert len(run.events("input.answered")) == 1


# -- each row, each form (R3.4) -----------------------------------------------------

@pytest.mark.parametrize("row,form", CASES)
def test_a_ruling_ends_the_park_of_its_row(run_of, row, form):
    tasks, script, parked_on = ROWS[row]()
    tid = "002-a" if row == "8" else "001"
    run = run_of(tasks, script)

    def rules(status):
        assert kind(status["inputQuestion"]) == parked_on
        told = amend(run, tid, *FORMS[form])
        assert (told["applied"], told["engineNotified"]) == (True, True)
        assert "parked" not in told
        assert run.sup.run.read_status()["state"] == "running"

    assert run.drive(rules) == "succeeded"
    ended_well(run, tid, form)
    assert "deadEnd" not in run.sup.run.read_status()
    if row == "8" and form != "waive":
        # one whole budget more
        assert run.hats.handlers["worker"][0].assigned == ["002-a"] * 6 + ["003"]


@pytest.mark.parametrize("status", ["validated", "skipped"])
def test_a_status_ruling_ends_the_park_when_something_can_run(run_of, status):
    run = run_of([ruled_on("petitioned"), task("002", "pending", "001")])

    def rules(_status):
        amend(run, "001", "--status", status, "seen")
        if status == "skipped":
            still(run)

    assert run.drive(rules) == ("succeeded" if status == "validated" else None)
    [parked] = run.events("input.parked")
    if status == "skipped":     # a dead task now, and 002 waits behind it
        q = question(run)
        assert (q["questionId"], kind(q)) == (parked["questionId"], "unreachable")
        assert run.sup.run.read_status()["deadEnd"]["kind"] == "unreachable"


def still(run) -> None:
    """The run is parked as before: no supervisor is left to answer it."""
    assert run.sup.run.read_status()["state"] == "awaiting_input"
    raise LeftParked


# -- a run that is still stuck ---------------------------------------------------------

def test_each_petition_takes_its_own_ruling_in_one_park(run_of):
    run = run_of([task("001"), task("002"), task("003", "pending", "001", "002"),
                  task("004", "pending", "002")],
                 {"worker": [petitions_about("001", "002"), *[
                     petitions_about("001", "002")], completing_worker]})
    asked: list[dict] = []

    def rules(status):
        asked.append(status["inputQuestion"])
        told = amend(run, "001", "--waive", "not needed")
        assert told["applied"] and told["parked"]["kind"] == "petition_hold"
        asked.append(question(run))
        text = run.cli("status", run.id)
        assert "petition: P2" in text and "petition: P1" not in text
        assert run.sup._pause.is_set() is False
        amend(run, "002", *FORMS["text"])

    assert run.drive(rules) == "succeeded"
    first, then = asked
    assert [h["petition"]["id"] for h in first["heldTasks"]] == ["P1", "P2"]
    assert [h["petition"]["id"] for h in then["heldTasks"]] == ["P2"]
    assert "P1" not in then["text"] and len(then["commands"]) == 1
    assert [first[k] for k in ("questionId", "parkedAt")] == [
        then[k] for k in ("questionId", "parkedAt")]
    # the park woke the supervisor once, the changed question does not
    assert [c for c in calls(run) if c[0] == "petition_hold"] == [
        ("petition_hold", None, ("P1", "P2"))]
    assert len(run.events("input.updated")) == 1


PARTLY = {
    "3": ([ruled_on("failed", **SPENT), task("002", "failed", **SPENT)], {},
          ("001", FORMS["text"]), "validation_exhausted", ["002"]),
    "4": ([ruled_on("failed"), task("002", "skipped"),
           task("003", "pending", "001", "002")], {},
          ("001", FORMS["waive"]), "unreachable", ["002", "003"]),
    # a clearer text for what waits behind the dead task frees nothing
    "4, behind": ([ruled_on("pending", dependsOn=["002"]), task("002", "skipped")],
                  {}, ("001", FORMS["text"]), "unreachable", ["001", "002"]),
    "4, then 2": ([ruled_on("skipped"), task("002", "petitioned"),
                   task("003", "pending", "001", "002")], {},
                  ("001", FORMS["waive"]), "petition_hold", None),
    "7": ([ruled_on("completed"), task("002")], {"worker": [STALLED]},
          ("001", FORMS["text"]), "stagnation", ["002"]),
    "8": (split_plan(), {"worker": [Claims(99)]},
          ("003", FORMS["text"]), "stagnation", ["002-a"]),
}


@pytest.mark.parametrize("row", PARTLY)
def test_a_ruling_that_leaves_the_run_stuck_brings_the_question_up_to_date(
        run_of, row):
    tasks, script, (tid, form), parked_on, about = PARTLY[row]
    run = run_of(tasks, script)
    before: list[dict] = []
    texts: list[str] = []

    def rules(status):
        before.append(status)
        texts.append(run.cli("amend", run.id, tid, *form))
        still(run)

    assert run.drive(rules) is None
    [was], now = before, run.sup.run.read_status()
    q = now["inputQuestion"]
    assert q["questionId"] == was["inputQuestion"]["questionId"]
    assert (kind(q), q.get("tasks")) == (parked_on, about)
    assert (now.get("deadEnd") or {}).get("tasks") == about
    assert now["pauseReason"] == ("petition_hold" if parked_on == "petition_hold"
                                  else "operator_input_needed")
    assert f"the run is still parked ({parked_on}" in texts[0]
    worked = list(run.hats.phases_seen)
    assert len(run.events("input.parked")) == 1
    assert not run.events("input.answered")
    assert [w for w in run.wakes() if w[0] == "input_needed"] == [
        w for w in run.wakes() if w[0] == "input_needed"][:1]

    # the same park stands after a restart, and wakes nobody again
    run.restart()
    assert run.drive() is None
    assert question(run) == q and run.hats.phases_seen == worked
    assert len(run.events("input.parked")) == 1


@pytest.mark.parametrize("status,form", [
    ("petitioned", "text"), ("petitioned", "waive"), ("failed", "reopen"),
    ("failed", "waive")])
def test_a_ruling_on_a_cure_opens_the_gate_that_waits_for_it(run_of, status, form):
    """R4.1's edge: the sweep waits for the pre-review gate, and that for the cure."""
    gate_runs: list[str] = []

    async def gate(cmd, **_kw):
        gate_runs.append(run.statuses()["001"])
        return deferral_poll.PollResult(0, False, "")

    run = run_of([ruled_on(status, origin="review-cure"), task("002", sweep=True)],
                 pre_review_gate_cmd="make strict-gate")
    run.sup._gate_runner = gate
    run.sup.run.update_status(preReviewGate={"a1-final-1": {
        "approach": 1, "judge": "review", "cureTaskIds": ["001"],
        "state": "pending"}})
    assert run.drive(lambda _: amend(run, "001", *FORMS[form])) == "succeeded"
    ended_well(run, "001", form)
    assert gate_runs == ["skipped" if form == "waive" else "completed"]


def test_a_ruling_ends_no_park_on_findings(tmp_path, monkeypatch, capsys):
    """It is applied there all the same, and its `answer` is still to come."""
    job = Parked(tmp_path, monkeypatch, capsys, "review")
    run = job.run
    before = question(run)
    doc = run.sup.run.read_tasks()
    doc["tasks"].append(ruled_on("petitioned", id="009"))
    run.sup.run.write_tasks(doc)
    run.restart()

    def rules(status):
        told = amend(run, "009", *FORMS["waive"])
        assert told["applied"] and told["parked"]["kind"] == "findings"
        still(run)

    assert run.drive(rules) is None
    assert run.statuses()["009"] == "skipped"
    assert question(run) == before and not run.events("input.answered")


def test_a_late_registration_is_told_of_the_question_as_it_is_now(run_of):
    from datetime import UTC, datetime

    from ralphd.cli import callbacks_reader
    from ralphd.cli.callbacks_store import Run

    run = run_of([ruled_on("skipped"), task("002", "petitioned"),
                  task("003", "pending", "001", "002")])
    assert run.drive(lambda _: amend(run, "001", *FORMS["waive"]) and still(run)
                     ) is None
    where = Run.at(run.ctl.registry, run.id)
    size = callbacks_reader.record_size(callbacks_reader.run_directory(where))
    park = callbacks_reader.open_park(where, size,
                                      now=datetime(2100, 1, 1, tzinfo=UTC))
    assert (park.reason, park.items) == ("petition_hold", ("P1",))


def test_a_refused_ruling_ends_the_command_and_leaves_the_park(run_of, monkeypatch):
    """Only the engine sees that the clause is gone."""
    from ralphd.cli import main as cli_main

    run = run_of([ruled_on("petitioned")])

    def rules(status):
        monkeypatch.setattr(cli_main, "_amend_refuse", lambda *a: None)
        monkeypatch.setattr(cli_main, "_amend_lint", lambda *a: [])
        done = run.ctl.run("amend", run.id, "001", "--clause", "It is red",
                           "--waive", "no", "--petition", "P1")
        assert done.returncode == 2
        assert "the engine REFUSED it: the criteria no longer hold" in done.stdout
        still(run)

    assert run.drive(rules) is None
    assert run.sup.run.read_tasks()["petitions"][0]["state"] == "open"


@pytest.mark.parametrize("seam", ["boundary", "restarted"])
def test_a_ruling_whose_bell_is_not_heard_is_taken_within_a_slice(run_of, seam):
    """Both waits of a park look for rulings themselves."""
    run = run_of([ruled_on("petitioned"), task("002", "pending", "001")])
    sup = run.sup
    if seam == "restarted":
        assert run.drive() is None
        run.restart()
        sup = run.sup
    waits: list[float] = []

    async def one_slice(timeout_s: float) -> bool:
        waits.append(timeout_s)
        assert len(waits) < 3, "the ruling was not taken"
        if len(waits) == 2:
            unheard(run, "001", *FORMS["text"])
        return sup._pause.is_set()

    sup._wait_pause_event = one_slice
    assert asyncio.run(asyncio.wait_for(sup._run_job_core(), scaled(15))
                       ) == "succeeded"
    assert len(waits) == 2 and max(waits) <= sup._INPUT_WAIT_SLICE_S
    ended_well(run, "001", "text")


def unheard(run, tid: str, *argv: str) -> dict:
    """`ralphctl amend` while nothing answers at the engine's address."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    run._point_ralphctl_at(port)
    told = amend(run, tid, *argv)
    assert told["engineNotified"] is False and "applied" not in told
    return told


# -- no engine is up -----------------------------------------------------------------

@pytest.mark.parametrize("row", ROWS)
def test_a_ruling_without_an_engine_waits_for_the_resume(run_of, row):
    tasks, script, _ = ROWS[row]()
    tid = "002-a" if row == "8" else "001"
    run = run_of(tasks, script)
    assert run.drive() is None

    said = run.cli("amend", run.id, tid, NEW, *(
        ["--petition", "P1"] if row == "2" else []))
    assert "the ruling is recorded and waits" in said
    assert f"`ralphctl resume {run.id}`" in said
    assert run.sup.run.read_status()["state"] == "awaiting_input"
    assert NEW not in json.dumps(run.sup.run.read_tasks())

    run.restart()
    assert run.drive() == "succeeded"
    ended_well(run, tid, "text")


def over_a_waiting_ruling(run, dies_at: int | None) -> list[str]:
    """A new engine over the ruling that came in the park: it dies before its
    `dies_at`-th write, or else once the park is gone. Returns its writes."""
    run.restart()
    made = _die_before_write(run.sup, dies_at)
    released = run.sup.resume

    def gone():
        released()
        raise Died
    run.sup.resume = gone
    left(run)
    return made


@pytest.mark.parametrize("row", ["2", "3", "4, failed", "7", "8"])
def test_the_park_ends_once_wherever_the_engine_dies(run_of, row):
    """Before each write in turn, from the one that applies the ruling until the
    park is gone: the next engine makes the rest good. With the question put back
    after that, the park stands."""
    tid = "002-a" if row == "8" else "001"

    def parked(where: str):
        tasks, script, _ = ROWS[row]()
        run = run_of(tasks, script, where=where)
        assert run.drive() is None
        status = run.sup.run.read_status()
        amend(run, tid, NEW)
        return run, status

    run, status = parked("lives")
    made = over_a_waiting_ruling(run, None)
    applied = made.index("write_tasks")
    assert made.index("input.answered", applied) > applied + 2
    stands_when_put_back(run, status)

    for n in range(applied, len(made)):
        run, status = parked(str(n))
        over_a_waiting_ruling(run, n)
        run.restart()
        assert run.drive() == "succeeded", made[:n]
        ended_well(run, tid, "text")
        assert len(run.sup.run.read_tasks()["rulings"]) == 1
        stands_when_put_back(run, status)


def stands_when_put_back(run, was: dict) -> None:
    """The job writes the question of a park that is over into `status.json`: no
    ruling of that time ends it, changes it or starts a hat."""
    seen, done = len(run.hats.phases_seen), run.statuses()
    answered = len(run.events("input.answered"))
    put_back(run, was)
    for _ in range(2):
        run.restart()
        assert run.drive() is None
        assert run.sup.run.read_status()["state"] == "awaiting_input"
        assert question(run) == was["inputQuestion"]
    assert (len(run.hats.phases_seen), run.statuses()) == (seen, done)
    assert len(run.events("input.answered")) == answered


@pytest.mark.parametrize("later", ["answer", "ruling"])
@pytest.mark.parametrize("row", ROWS)
def test_a_ruling_ends_no_park_again_after_later_ones(run_of, row, later):
    """The record that it was carried out outlives the release of each later park."""
    tasks, script, _ = ROWS[row]()
    tid = "002-a" if row == "8" else "001"
    run = run_of(tasks, script)

    def rules(status):
        amend(run, tid, NEW)
        doc = run.sup.run.read_tasks()
        doc["tasks"].append(task("009", "failed", **SPENT))
        run.sup.run.write_tasks(doc)

    def answers(status):
        if later == "answer":
            run.cli("answer", run.id)
        else:
            amend(run, "009", *FORMS["waive"])

    assert run.drive(rules, answers) == "succeeded"
    first, second = run.parks
    assert first["inputQuestion"]["questionId"] != second["inputQuestion"][
        "questionId"]
    stands_when_put_back(run, first)
    stands_when_put_back(run, second)


def test_a_ruling_taken_while_an_accepted_answer_is_made_good_is_spent_with_it(
        run_of):
    """The engine died between an answer and its release, and a ruling came before
    the next start: it is applied under a question that the answer ends."""
    run = run_of([ruled_on("completed"), task("002")],
                 {"worker": [*[STALLED] * 3, completing_worker]})

    def dies(status):
        run.sup.resume = lambda: still(run)
        run.sup.answer()

    assert run.drive(dies) is None
    [was] = run.parks
    amend(run, "002", NEW)
    run.restart()
    assert run.drive() == "succeeded"
    [ruled] = run.sup.run.read_tasks()["rulings"]
    assert ruled["park"] == was["inputQuestion"]["questionId"]
    stands_when_put_back(run, was)


@pytest.mark.parametrize("dies", [False, True])
def test_a_new_ruling_ends_a_question_that_was_put_back(run_of, dies):
    """Only the rulings of its first time are spent."""
    run = run_of([ruled_on("petitioned"), task("002", "pending", "001")])
    assert run.drive(lambda _: amend(run, "001", NEW)) == "succeeded"
    [was] = run.parks
    doc = run.sup.run.read_tasks()
    doc["tasks"].append(ruled_on("skipped", id="003"))
    run.sup.run.write_tasks(doc)
    stands_when_put_back(run, was)

    amend(run, "003", *FORMS["text"])
    if dies:
        made = over_a_waiting_ruling(run, None)
        assert "write_tasks" in made
        put_back(run, was)      # its second time is over too
        stands_when_put_back(run, was)
        return
    run.restart()
    assert run.drive() == "succeeded"
    assert run.statuses()["003"] == "completed"


def test_the_question_is_brought_up_to_date_wherever_the_engine_dies(run_of):
    tasks, _, (tid, form), _, _ = PARTLY["4, then 2"]

    def parked(where: str):
        run = run_of([dict(t) for t in tasks], where=where)
        assert run.drive() is None
        amend(run, tid, *form)
        return run

    made = over_a_waiting_ruling(parked("lives"), None)
    applied, told = made.index("write_tasks"), made.index("input.updated")
    for n in range(applied, told + 1):
        run = parked(str(n))
        over_a_waiting_ruling(run, n)
        for _ in range(2):
            run.restart()
            assert run.drive() is None
        assert kind(question(run)) == "petition_hold", made[:n]
        assert len(run.events("input.parked")) == 1
        [now] = run.events("input.updated")
        assert now["text"] == question(run)["text"]


# -- while the engine waits for a deferral (R4.2) ----------------------------------------

LATER = utc_from_epoch(FAKE_NOW + 3600)


class Clock:
    """`asyncio.sleep` moves the run's clock. During the `n`-th long sleep,
    `during[n]` happens, and that sleep then ends by the bell or not at all."""

    def __init__(self, run, monkeypatch, during=None):
        self.now, self.slept, self.during = FAKE_NOW, [], during or {}
        run.sup._now_epoch = lambda: self.now
        monkeypatch.setattr(asyncio, "sleep", self.sleep)

    async def sleep(self, delay, result=None):
        if delay < 1:
            return await _real_asyncio_sleep(0, result)
        self.slept.append(delay)
        happens = self.during.get(len(self.slept))
        if happens:
            happens()
            await _real_asyncio_sleep(scaled(10))
            raise AssertionError("the ruling did not end the wait")
        self.now += delay
        return await _real_asyncio_sleep(0, result)


@pytest.mark.parametrize("bell", ["heard", "not heard"])
@pytest.mark.parametrize("form,status", [
    ("text", "petitioned"), ("waive", "petitioned"), ("status", "petitioned"),
    ("reopen", "failed"), ("text", "failed")])
def test_a_ruling_ends_the_wait_for_a_deferral(
        run_of, monkeypatch, bell, form, status):
    """What it frees is dispatched before the deferral ends."""
    argv = FORMS.get(form) or ["--status", "validated", "seen"]
    run = run_of([ruled_on(status), task("002", "pending", "001"),
                  task("003", deferredUntil=LATER)])
    run.sup._INPUT_WAIT_SLICE_S = 30.0 if bell == "heard" else 0.02
    done_at: dict[str, float] = {}

    def rules():
        told = (amend if bell == "heard" else unheard)(run, "001", *argv)
        assert told["engineNotified"] is (bell == "heard")
        if bell == "heard":
            assert told["applied"] is True
        else:       # the engine finds it in its next slice
            assert run.statuses()["001"] == status

    clock = Clock(run, monkeypatch, {1: rules})
    worker = completing_worker

    def timed(sup, prompt=""):
        done_at.update({t["id"]: clock.now for t in sup.run.read_tasks()["tasks"]
                        if t["status"] == "in-progress"})
        return worker(sup, prompt)

    run.hats.handlers["worker"] = [timed]
    assert run.drive() == "succeeded"
    assert done_at["002"] == FAKE_NOW < done_at["003"] == FAKE_NOW + 3600
    assert ("001" in done_at) is (form in ("text", "reopen"))
    assert [e["boundedBy"] for e in run.events("deferred_wait")] == [
        "ruling", "until"]
    assert not run.parks and not run.events("dead_end.detected")


def test_a_ruling_is_taken_while_a_condition_is_being_checked(run_of):
    """The check is still running when the freed task is done."""
    run = run_of([ruled_on("petitioned"), polled("002")])
    worked = asyncio.Event()

    async def check(cmd, **_kw):
        amend(run, "001", *FORMS["text"])
        await asyncio.wait_for(worked.wait(), scaled(10))
        return deferral_poll.PollResult(0, False, "")

    def worker(sup, prompt=""):
        worked.set()
        return completing_worker(sup, prompt)

    run.sup._poll_runner = check
    run.hats.handlers["worker"] = [worker]
    assert run.drive() == "succeeded"
    done = [e["taskId"] for e in run.events("task")
            if e["newStatus"] == "completed"]
    assert done == ["001", "002"]


def polled(tid: str) -> dict:
    return task(tid, deferredUntil=utc_from_epoch(FAKE_NOW + 9000),
                deferredCondition={
                    "cmd": "test -e ready", "pollEvery": 60,
                    "pollStartedAt": utc_from_epoch(FAKE_NOW),
                    "deadlineAt": utc_from_epoch(FAKE_NOW + 9000)})


def test_one_plan_from_the_ready_task_to_the_one_park(run_of, monkeypatch):
    """R4's own scenario, in its order."""
    log: list[str] = []
    run = run_of([ruled_on("petitioned"), task("002", "pending", "001"),
                  task("003", "pending", "002"), polled("004"), task("005")])
    clock = Clock(run, monkeypatch)
    petitions_later = petitions_about("004")

    def worker(sup, prompt=""):
        log.extend(f"worker {t['id']}" for t in sup.run.read_tasks()["tasks"]
                   if t["status"] == "in-progress")
        return petitions_later(sup, prompt)

    async def check(cmd, **_kw):
        log.append("poll")
        if log.count("poll") == 5:
            log.append("amend")
            amend(run, "001", *FORMS["text"])
        return deferral_poll.PollResult(
            0 if "worker 003" in log else 1, False, "")

    used = run.sup.iterations_used
    run.sup._poll_runner = check
    run.hats.handlers["worker"] = [worker]
    assert run.drive() is None

    assert log == ["worker 005", *["poll"] * 5, "amend", "worker 001",
                   "worker 002", "worker 003", "poll", "worker 004"]
    assert clock.now == FAKE_NOW + 6 * 60
    # a wait is no iteration, no stall and no fault of the graph
    assert run.sup.iterations_used == used + 5
    assert not run.events("dead_end.detected", "graph_fault")
    [park] = run.parks
    assert [h["petition"]["id"] for h in park["inputQuestion"]["heldTasks"]] == ["P2"]
    assert calls(run)[-1] == ("petition_hold", None, ("P2",))
    assert [c for c in calls(run) if "P2" in c[2]] == calls(run)[-1:]
    assert len(run.events("input.parked")) == 1


# -- the deadline (R4.5) ------------------------------------------------------------------

@pytest.mark.parametrize("ruled", [True, False])
def test_the_deadline_holds_the_run_with_its_petitions_and_a_resume_takes_them_up(
        run_of, ruled):
    run = run_of([task("001"), task("002", "pending", "001"),
                  task("003", "petitioned"), task("004", deferredUntil=LATER)],
                 {"worker": [petitions_about("001")]})
    run.sup._deadline_epoch = FAKE_NOW + 600        # before the deferral ends
    assert run.drive() == "exhausted"

    waiting = [{"id": "P1", "task": "003"}, {"id": "P2", "task": "001"}]
    status = run.sup.run.read_status()
    assert (status["exhaustedBudget"], status["openPetitions"]) == ("time", waiting)
    ending = run.events("state")[-1]
    assert (ending["state"], ending["openPetitions"]) == ("exhausted", waiting)
    text = run.cli("status", run.id)
    for p in waiting:
        command = (f'ralphctl amend {run.id} {p["task"]} "<new criteria>" '
                   f'--petition {p["id"]}')
        assert f'waiting:   {p["id"]} on task {p["task"]} (petition)' in text
        assert f" {command}\n" in text
    assert not run.parks

    if ruled:
        said = run.cli("amend", run.id, "001", NEW, "--petition", "P2")
        assert "the ruling is recorded and waits" in said
    run.hats.handlers["worker"] = [completing_worker]
    run.restart()
    run.sup._deadline_epoch = FAKE_NOW + 10**9
    assert run.drive() is None          # on what is still open
    done = {t for t, s in run.statuses().items() if s == "completed"}
    assert done == ({"001", "002", "004"} if ruled else {"004"})
    assert [h["petition"]["id"] for h in question(run)["heldTasks"]] == (
        ["P1"] if ruled else ["P2", "P1"])
    assert "openPetitions" not in run.sup.run.read_status()


def test_the_time_in_a_park_that_a_ruling_ends_does_not_count(run_of):
    run = run_of([ruled_on("petitioned"), task("002", "pending", "001")])
    assert run.drive() is None
    run.restart()
    clock = [FAKE_NOW]
    run.sup._now_epoch = lambda: clock[0]
    run.sup._deadline_epoch = FAKE_NOW + 600
    left_before = run.sup.deadline

    def rules_after_a_week(status):
        clock[0] += 7 * 86400
        amend(run, "001", *FORMS["text"])

    assert run.drive(rules_after_a_week) == "succeeded"
    assert run.sup._deadline_epoch == FAKE_NOW + 600 + 7 * 86400
    assert run.sup.deadline - left_before == 7 * 86400
    [credit] = run.events("deadline_extended")
    assert credit["waitedS"] == 7 * 86400


def test_a_hat_at_work_is_not_ruled_on_from_under(run_of):
    """The bell leaves a ruling on the worker's own task to the boundary."""
    told: list[dict] = []
    run = run_of([ruled_on("pending")])

    def worker(sup, prompt=""):
        if not told:
            told.append(amend(run, "001", *FORMS["text"]))
            assert CRITERIA in json.dumps(sup.run.read_tasks())
        return ok({"verdict": "complete", "task_id": "001"})

    run.hats.handlers["worker"] = [worker]
    assert run.drive() == "succeeded"
    assert told[0]["engineNotified"] is True and "applied" not in told[0]
    assert run.hats.phases_seen.count("worker") == 2
