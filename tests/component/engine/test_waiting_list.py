"""PRD v0.46 R4.6 and R4.4: one list of everything that waits for the supervisor,
and one series of reminders about all of it.

The real loop with scripted hats, the real API and the real `ralphctl`
(`tests.parklib`); hours and days pass on a fake clock. A series about a park
alone is in `test_reminder_series.py`, and the one in a wait for the endpoint in
`test_retry_now.py`."""

from __future__ import annotations

import asyncio
import json
import shlex
from datetime import UTC, datetime

import pytest

from ralphd.cli import callbacks_payload, callbacks_reader
from ralphd.cli import main as cli_main
from ralphd.cli.callbacks_store import Run
from ralphd.engine import deferral_poll, petitions, state, waiting
from ralphd.engine.state import utc_from_epoch
from tests.component.engine.test_petition_hold_park import petitions_about
from tests.component.engine.test_rulings_release_parks import (
    CRITERIA,
    FORMS,
    NEW,
    SPENT,
    Clock,
    amend,
    polled,
    question,
    run_of,
    still,
)
from tests.conftest import _real_asyncio_sleep
from tests.covers import covers
from tests.event_wait import scaled
from tests.parklib import FAKE_NOW, LeftParked, ParkedRun, completing_worker, ok, task

__all__ = ["run_of"]
pytestmark = covers("SPEC §4.5")

MIN, HOUR, DAY = 60, 3600, 24 * 3600
T0 = FAKE_NOW


def at(seconds: float) -> str:
    return utc_from_epoch(T0 + seconds)


def deferral(tid: str, since: float = 0, **over) -> dict:
    return task(tid, deferredUntil=at(90 * DAY), deferredNeedsOperator=True,
                deferredAt=at(since), deferredReason="buy the licence", **over)


def petition(run: ParkedRun, tid: str, since: float = 0) -> str:
    """A petition on record, as the worker's report leaves it."""
    doc = run.sup.run.read_tasks()
    record = petitions.file_petition(
        doc, approach=1, task_id=tid, obligation=f"task {tid} works",
        ptype="environmental", evidence="no device", filed_at=at(since))
    next(t for t in doc["tasks"] if t["id"] == tid)["status"] = "petitioned"
    run.sup.run.write_tasks(doc)
    return record["id"]


def ruling(run: ParkedRun, tid: str, clause: str = "It is red") -> str:
    """A ruling that the engine refuses: no criteria hold this clause."""
    return state.write_amendment(run.ctl.registry / "configs" / run.id, tid,
                                 "not needed", clause=clause, waive=True,
                                 approach=1)


def four_kinds(run_of) -> ParkedRun:
    """One entry of each kind: petition P1, a spent task that parks the run, a
    refused ruling, and a deferral that needs the operator."""
    run = run_of([task("001"), task("002", "failed", **SPENT),
                  deferral("003", -10 * MIN), task("004", successCriteria=CRITERIA)])
    petition(run, "001", -20 * MIN)
    ruling(run, "004")
    return run


def expected(run: ParkedRun) -> list[dict]:
    asked = question(run)
    [refused] = run.events("amendment.refused")
    return [
        {"kind": "park", "id": asked["questionId"], "tasks": ["002"],
         "reason": "validation_exhausted", "since": asked["parkedAt"],
         "text": asked["saw"],
         "commands": [c["command"] for c in asked["commands"]]},
        {"kind": "petition", "id": "P1", "tasks": ["001"], "reason": "petition",
         "since": at(-20 * MIN), "text": "task 001 works", "commands": [
             f'ralphctl amend {run.id} 001 "<new criteria>" --petition P1']},
        {"kind": "ruling", "id": "001-004.md", "tasks": ["004"],
         "reason": "ruling_refused", "since": refused["ts"],
         "text": " ".join(refused["reason"].split()),
         "commands": [f'ralphctl amend {run.id} 004 "<new criteria>"']},
        {"kind": "deferral", "id": "003", "tasks": ["003"], "reason": "declared",
         "since": at(-10 * MIN), "text": "buy the licence",
         "commands": [f"ralphctl undefer {run.id} 003"]}]


def in_either(run: ParkedRun, engine: str, look) -> None:
    """`look` at the parked run, with its engine up or gone."""
    if engine == "live":
        def looks(_status):
            look()
            still(run)
        assert run.drive(looks) is None
    else:
        assert run.drive() is None
        look()


@pytest.fixture(params=["live", "dead"])
def engine(request):
    return request.param


# -- the list, and who shows it (R4.6) ------------------------------------------------

def test_one_function_lists_an_entry_of_each_kind(run_of, engine):
    run = four_kinds(run_of)

    def look():
        want = expected(run)
        assert json.loads(run.cli("--json", "status", run.id))["waiting"] == want
        assert waiting.waiting_in(
            run.root, run.ctl.registry / "configs" / run.id, run.id,
            json.loads((run.root / "status.json").read_text())) == want
        # the engine reminds about the same list
        assert run.sup._waiting() == want
        for entry in want:
            assert all(entry[k] for k in entry)

    in_either(run, engine, look)


def shown(text: str, entry: dict) -> None:
    """Every part of `entry` in what a command printed."""
    [line] = [ln for ln in text.splitlines()
              if ln.startswith(f"waiting:   {waiting.described({**entry, 'text': ''})}")]
    assert entry["id"] in line and entry["reason"] in line
    assert all(tid in line for tid in entry["tasks"])
    assert f"since {cli_main.format_local_time(entry['since'])}" in line
    assert entry["text"][:200] in (text if entry["kind"] == "park" else line)
    assert all(command in text for command in entry["commands"])


def test_status_shows_each_entry(run_of, engine):
    run = four_kinds(run_of)

    def look():
        text = run.cli("status", run.id)
        for entry in expected(run):
            shown(text, entry)
            # a park's commands stand once, with the question
            assert all(text.count(f" {command}\n") == 1
                       for command in entry["commands"])

    in_either(run, engine, look)


def test_watch_begins_with_each_entry(run_of, engine, monkeypatch):
    run = four_kinds(run_of)
    monkeypatch.setattr(cli_main, "_follow_events",
                        lambda args, run_id: print("-- events"))

    def look():
        listed, _ = run.cli("watch", run.id).split("-- events")
        for entry in expected(run):
            shown(listed, entry)
        assert run.cli("--json", "watch", run.id) == "-- events\n"

    in_either(run, engine, look)


def test_runs_shows_the_count_and_the_reasons(run_of, engine):
    run = four_kinds(run_of)
    reasons = ["validation_exhausted", "petition", "ruling_refused", "declared"]

    def look():
        header, row = run.cli("runs").splitlines()
        assert header.endswith(" WAITING")
        assert row.endswith(f" 4 ({', '.join(reasons)})")
        [row] = json.loads(run.cli("--json", "runs"))
        assert (row["waiting"], row["waitingReasons"]) == (4, reasons)

    in_either(run, engine, look)


def test_a_run_that_waits_for_nobody_lists_nothing(run_of):
    run = run_of([task("001")])
    assert run.drive() == "succeeded"
    assert json.loads(run.cli("--json", "status", run.id))["waiting"] == []
    assert "waiting:" not in run.cli("status", run.id)
    [row] = json.loads(run.cli("--json", "runs"))
    assert (row["waiting"], row["waitingReasons"]) == (0, [])
    header, row = run.cli("runs").splitlines()
    assert header.endswith(" COST") and "(" not in row


def test_the_printed_commands_empty_the_list(run_of):
    """What only the supervisor can write filled in, each command answers its
    entry; a ruling on a task with a petition names the petition."""
    run = four_kinds(run_of)
    ruling(run, "001")          # refused as well, and its task is petitioned
    asked: list[dict] = []

    def answers(_status):
        for entry in run.sup._waiting():
            asked.append(entry)
            if entry["kind"] == waiting.PARK:
                continue
            if entry["id"] in {e["id"] for e in run.sup._waiting()}:
                run.run_printed(entry["commands"][0], new_criteria=NEW)
        # the release is taken at the next boundary, which the park holds up
        assert [e["kind"] for e in run.sup._waiting()] == ["park", "deferral"]
        run.run_printed(asked[0]["commands"][0], new_criteria=NEW)

    assert run.drive(answers) == "succeeded"
    assert set(run.statuses().values()) == {"completed"}
    assert [e["id"] for e in asked[1:]] == ["P1", "001-004.md", "002-001.md", "003"]
    assert asked[3]["commands"] == [
        f'ralphctl amend {run.id} 001 "<new criteria>" --petition P1']


@pytest.mark.parametrize("next_one", ["applied", "waiting", "refused", "moved"])
def test_a_refused_ruling_is_listed_until_the_next_one_on_its_task(
        run_of, next_one):
    run = run_of([task("001", successCriteria=CRITERIA), task("002"),
                  task("003", "failed", **SPENT)])
    first = ruling(run, "001")

    def refused() -> list[str]:
        mine = [e["id"] for e in run.sup._waiting() if e["kind"] == "ruling"]
        assert [e["id"] for e in json.loads(run.cli(
            "--json", "status", run.id))["waiting"] if e["kind"] == "ruling"
        ] == mine
        return mine

    def look(_status):
        assert refused() == [first]
        state.write_amendment(run.ctl.registry / "configs" / run.id, "002", NEW)
        assert refused() == [first], "a ruling on another task"
        if next_one == "applied":
            amend(run, "001", *FORMS["clause"])
        elif next_one == "waiting":
            state.write_amendment(
                run.ctl.registry / "configs" / run.id, "001", NEW)
        elif next_one == "moved":
            run.cli("amend", run.id, "--repoint", "1", "--wave")
        else:
            second = ruling(run, "001", "It is blue")
            run.sup.take_rulings_now()
            assert refused() == [second]
            return still(run)
        assert refused() == []
        return still(run)

    assert run.drive(look) is None


def test_a_refused_ruling_on_a_task_that_left_the_plan_is_repointed(run_of):
    run = run_of([task("001", "failed", **SPENT)])
    ruling(run, "009")

    def look(_status):
        [entry] = [e for e in run.sup._waiting() if e["kind"] == "ruling"]
        assert entry["commands"] == [
            f'ralphctl amend {run.id} --repoint 1 --to "<task id>"']
        args = cli_main.build_parser().parse_args(
            shlex.split(entry["commands"][0])[1:])
        assert (args.repoint, args.to) == (1, "<task id>")
        still(run)

    assert run.drive(look) is None


@pytest.mark.parametrize("status, doc", [
    ({"state": "running", "operatorNeeded": {"waits": "x", "idle": 7}},
     {"tasks": [7, {"title": "no id"}, {"id": "001", "deferredUntil": 1}],
      "petitions": [7, {"state": "open"}]}),
    ({"state": "awaiting_input", "inputQuestion": "x"},
     {"tasks": "x", "petitions": {"P1": 1}}),
    ({}, [])])
def test_damaged_records_list_nothing_and_fail_nothing(status, doc):
    assert waiting.waiting(status, doc, [], "r") == []


@pytest.mark.parametrize("question, reason, commands", [
    ({"kind": "secret"}, "secret", ["ralphctl answer r --secret-handled"]),
    ({"kind": "findings", "trigger": "cure_rounds_spent"}, "cure_ceiling",
     ["ralphctl answer r"]),
    ({"kind": "petition_hold", "heldTasks": [{"taskId": "001"}]},
     "petition_hold", ['ralphctl amend r 001 "<new criteria>"'])])
def test_a_park_of_an_older_engine_has_its_command(question, reason, commands):
    [entry] = waiting.waiting(
        {"state": "awaiting_input",
         "inputQuestion": {**question, "parkedAt": at(0)}}, {}, [], "r")
    assert (entry["reason"], entry["commands"], entry["since"]) == (
        reason, commands, at(0))
    assert len(entry["id"]) == 12


# -- the reminders, in every state of an engine (R4.4) ---------------------------------

def reminders(run: ParkedRun) -> list[list[str]]:
    return [e["items"] for e in run.events("input.reminder")]


def timed(run: ParkedRun, now) -> list[tuple[float, list[str]]]:
    """The fake-clock times of the reminders from now on, and what they name."""
    sent, emit = [], run.sup.run.emit

    def recording(type_, **fields):
        if type_ == "input.reminder":
            sent.append((now() - T0, fields["items"]))
        return emit(type_, **fields)
    run.sup.run.emit = recording
    return sent


class LongHat:
    """Each worker's iteration takes `minutes` of the fake clock, one by one,
    and the engine looks at it after each."""

    def __init__(self, run: ParkedRun, minutes: int):
        self.run, self.minutes, self.now = run, minutes, T0
        self.looks = 0
        run.sup._INPUT_WAIT_SLICE_S = 0.001
        run.sup._now_epoch = lambda: self.now
        remind, hat = run.sup._remind_if_due, run.hats.run

        def looked():
            self.looks += 1
            return remind()

        async def long(prompt, transcript, **kw):
            result = await hat(prompt, transcript, **kw)
            for _ in range(self.minutes):
                self.now += MIN
                seen = self.looks
                async with asyncio.timeout(scaled(10)):
                    while self.looks < seen + 2:
                        await _real_asyncio_sleep(0.001)
            return result
        run.sup._remind_if_due = looked
        run.hats.run = long


def test_the_series_runs_while_tasks_run(run_of):
    run = run_of([task("001"), *(task(f"00{n}") for n in range(2, 7))])
    hat = LongHat(run, 50)
    petition(run, "001")
    sent = timed(run, lambda: hat.now)
    assert run.drive() is None       # five hats of 50 minutes, then the park
    assert sent == [(60 * MIN, ["P1"]), (180 * MIN, ["P1"])]
    assert [e["type"] for e in run.events("input.reminder", "input.parked")] == [
        "input.reminder", "input.reminder", "input.parked"]


@pytest.mark.parametrize("report, reason", [
    ({"until": at(90 * DAY), "needsOperator": True}, "declared"),
    ({"until": {"cmd": "ls /run/ralphd/steering/*.md", "pollEvery": "9h",
                "max": "2000h"}}, "operator_files")])
def test_a_deferral_that_needs_the_operator_waits_from_its_report_on(
        run_of, report, reason):
    """Also while other tasks run, long before the run has to wait for it."""
    def defers(sup, prompt=""):
        if sup.run.read_tasks()["tasks"][0]["status"] != "in-progress":
            return completing_worker(sup, prompt)
        return ok({"verdict": "deferred", "reason": "buy the licence", **report})

    run = run_of([task("001"), task("002"), task("003")], {"worker": [defers]})
    run.sup._deadline_epoch = T0 + 100 * DAY
    hat = LongHat(run, 50)
    sent = timed(run, lambda: hat.now)
    listed: list[dict] = []

    def waits(_doc):
        listed.extend(run.sup._waiting())
        raise LeftParked

    run.sup._note_operator_needed = waits      # nothing else is left to run
    assert run.drive() is None
    assert sent == [(110 * MIN, ["001"])]
    assert [(e["id"], e["reason"], e["since"], e["text"]) for e in listed] == [
        ("001", reason, at(50 * MIN), "buy the licence")]
    assert set(run.statuses().values()) == {"pending", "completed"}


@pytest.mark.parametrize("how", ["polls", "sleeps"])
def test_the_series_runs_while_the_engine_waits_for_a_deferral(
        run_of, monkeypatch, how):
    wait = {"deferredUntil": at(400 * MIN)}
    if how == "polls":
        wait["deferredCondition"] = {
            **polled("002")["deferredCondition"], "deadlineAt": at(400 * MIN)}
    run = run_of([task("001"), task("002", **wait)])
    petition(run, "001")
    checks: list[int] = []

    async def check(cmd, **_kw):
        checks.append(1)
        return deferral_poll.PollResult(0 if len(checks) > 200 else 1, False, "")

    run.sup._poll_runner = check
    clock = Clock(run, monkeypatch)
    sent = timed(run, lambda: clock.now)
    if how == "sleeps":
        run.sup._INPUT_WAIT_SLICE_S = 0.001
        looks, remind = [], run.sup._remind_if_due

        def looked():
            looks.append(1)
            return remind()

        async def sleep(delay, result=None):
            if delay < 1:
                return await _real_asyncio_sleep(0, result)
            for _ in range(int(delay // MIN)):
                clock.now += MIN
                seen = len(looks)
                async with asyncio.timeout(scaled(10)):
                    while len(looks) < seen + 2:
                        await _real_asyncio_sleep(0.001)
            return result
        run.sup._remind_if_due = looked
        monkeypatch.setattr(asyncio, "sleep", sleep)
    assert run.drive() is None
    assert sent == [(60 * MIN, ["P1"]), (180 * MIN, ["P1"])]
    # it polled, or slept, and ran no hat for it
    assert run.hats.phases_seen == ["worker"]


def test_one_series_goes_on_from_the_task_into_the_park_and_over_a_restart(run_of):
    """The park is a second item: it joins the series of the petition."""
    run = run_of([task("001"), task("002", "pending", "001"), task("003"),
                  task("004")], {"worker": [petitions_about("001")]})
    hat = LongHat(run, 50)
    sent = timed(run, lambda: hat.now)

    def drive(until: int) -> None:
        async def wait(timeout_s: float) -> bool:
            hat.now += MIN
            if hat.now >= T0 + until * MIN:
                raise LeftParked
            return run.sup._pause.is_set()

        run.sup._deadline_epoch = T0 + 10**9
        run.sup._wait_pause_event = wait
        with pytest.raises(LeftParked):
            asyncio.run(asyncio.wait_for(run.sup._run_job_core(), scaled(15)))

    drive(260)      # the petition comes at 50 minutes, the park at 150
    both = [question(run)["questionId"], "P1"]
    assert sent == [(110 * MIN, ["P1"]), (230 * MIN, both)]

    run.restart()   # what fell due at 470 is one reminder
    hat.now = T0 + 700 * MIN
    run.sup._now_epoch = lambda: hat.now
    sent = timed(run, lambda: hat.now)
    drive(1200)
    assert sent == [(700 * MIN, both), (1180 * MIN, both)]


class Minutes:
    """Looks at the run every minute of the fake clock, as its waits do."""

    def __init__(self, run: ParkedRun):
        self.run, self.now = run, T0
        run.sup._now_epoch = lambda: self.now
        self.sent = timed(run, lambda: self.now)

    def until(self, minute: int) -> list[float]:
        """The minutes of the reminders until `minute`."""
        before = len(self.sent)
        while self.now < T0 + minute * MIN:
            self.run.sup._remind_if_due()
            self.now += MIN
        return [t / MIN for t, _ in self.sent[before:]]


def test_a_second_item_neither_restarts_nor_doubles_the_series(run_of):
    run = run_of([task("001"), task("002"), deferral("003", 400 * MIN)])
    run.sup.run.update_status(state="running")
    doc = run.sup.run.read_tasks()
    held = doc["tasks"].pop()
    run.sup.run.write_tasks(doc)
    clock = Minutes(run)
    petition(run, "001")
    assert clock.until(100) == [60]
    petition(run, "002", 100 * MIN)
    assert clock.until(400) == [180]
    doc = run.sup.run.read_tasks()
    doc["tasks"].append(held)
    run.sup.run.write_tasks(doc)
    assert clock.until(500) == [420]
    assert [items for _, items in clock.sent] == [
        ["P1"], ["P1", "P2"], ["P1", "P2", "003"]]

    # the first one is settled: the series goes on for what is left
    amend(run, "001", "--waive", "not needed")
    run.sup.apply_operator_reopen_rulings(between=True)
    assert clock.until(1000) == [900]
    assert clock.sent[-1][1] == ["P2", "003"]
    amend(run, "002", "--waive", "not needed")
    run.sup.apply_operator_reopen_rulings(between=True)
    doc = run.sup.run.read_tasks()
    del doc["tasks"][2]
    run.sup.run.write_tasks(doc)

    # nothing waits: it ends, and the next item starts a new one
    assert clock.until(4000) == []
    assert "reminderSeries" not in run.sup.run.read_status()
    doc = run.sup.run.read_tasks()
    doc["tasks"].append(deferral("005", 4000 * MIN))
    run.sup.run.write_tasks(doc)
    assert clock.until(4200) == [4060, 4180]


@pytest.mark.parametrize("ending, kept", [("succeeded", False),
                                          ("exhausted", True)])
def test_a_series_ends_with_the_run_and_outlives_a_hold(run_of, ending, kept):
    run = run_of([task("001")])
    run.sup.run.update_status(state="running")
    petition(run, "001")
    Minutes(run).until(100)
    run.sup._finish(ending, None)
    assert ("reminderSeries" in run.sup.run.read_status()) is kept
    assert [e["id"] for e in json.loads(run.cli(
        "--json", "status", run.id))["waiting"]] == (["P1"] if kept else [])


def test_an_item_that_comes_as_the_last_one_goes_starts_a_new_series(run_of):
    run = run_of([task("001"), task("002")])
    run.sup.run.update_status(state="running")
    clock = Minutes(run)
    petition(run, "001")
    assert clock.until(100) == [60]
    amend(run, "001", "--waive", "not needed")
    run.sup.apply_operator_reopen_rulings(between=True)
    petition(run, "002", 100 * MIN)
    assert clock.until(300) == [160, 280]


def test_the_gaps_grow_to_a_day_and_zero_means_once_a_day(run_of):
    for first, due in ((60, [60, 180, 420, 900, 1860, 3300, 4740]),
                       (0, [1440, 2880, 4320])):
        run = run_of([task("001")], where=str(first), input_timeout_min=first)
        run.sup.run.update_status(state="running")
        petition(run, "001")
        assert Minutes(run).until(5000) == due


def test_a_refused_ruling_is_reminded_of_until_the_next_one(run_of):
    run = run_of([task("001", successCriteria=CRITERIA)])
    run.sup.run.update_status(state="running")
    file = ruling(run, "001")
    run.sup.apply_operator_reopen_rulings(between=True)
    [refused] = run.events("amendment.refused")
    clock = Minutes(run)
    clock.now = state.parse_utc(refused["ts"])
    begin = (clock.now - T0) / MIN
    assert clock.until(begin + 200) == [begin + 60, begin + 180]
    assert [items for _, items in clock.sent] == [[file]] * 2
    amend(run, "001", *FORMS["clause"])
    assert clock.until(begin + 4000) == []


def test_a_long_idle_wait_is_reminded_of_after_its_own_wake(run_of):
    """It is raised after 6 idle hours, so the series begins there."""
    run = run_of([task("001", deferredUntil=at(90 * DAY))])
    run.sup.run.update_status(state="running", operatorNeeded={
        "waits": [], "idle": {"since": at(0), "taskId": "001"}})
    assert Minutes(run).until(15 * 60) == [7 * 60, 9 * 60, 13 * 60]


def test_a_paused_run_is_reminded_of_what_waits_and_takes_no_ruling(run_of):
    run = run_of([task("001")])
    run.sup.run.update_status(state="running")
    petition(run, "001")
    clock = Minutes(run)
    run.sup.pause()
    amend(run, "001", NEW)

    async def wait(timeout_s: float) -> bool:
        clock.now += timeout_s
        if clock.now >= T0 + 200 * MIN:
            run.sup._pause.set()
        return run.sup._pause.is_set()

    run.sup._wait_pause_event = wait
    asyncio.run(asyncio.wait_for(run.sup._park_until_resumed(), scaled(15)))
    assert [t / MIN for t, _ in clock.sent] == [60, 180]
    assert run.statuses() == {"001": "petitioned"}


def test_a_fault_in_the_reminder_ends_nothing(run_of, monkeypatch):
    run = run_of([task("001"), task("002")])
    petition(run, "001")
    monkeypatch.setattr(run.sup, "_waiting",
                        lambda: (_ for _ in ()).throw(OSError("no disk")))
    run.hats.handlers["worker"] = [completing_worker]
    run.sup._park_for_petition_hold = lambda *a, **k: (_ for _ in ()).throw(
        LeftParked)
    assert run.drive() is None
    assert run.statuses()["002"] == "completed"


# -- the message and the callback -------------------------------------------------------

def test_the_message_has_each_item_with_its_command(run_of):
    run = four_kinds(run_of)
    assert run.drive() is None
    entries = run.sup._waiting()
    run.sup._send_input_reminder(question(run), entries[1:])
    text = run.events("notification.escalation")[-1]["text"]
    for entry in entries:
        assert f"waiting: {entry['id']}" in text or (
            f"waiting: task {entry['id']}" in text)
        assert all(f"answer: {c}" in text.splitlines()
                   for c in entry["commands"])


def called(run: ParkedRun) -> dict:
    """The JSON of the call for the run's newest reminder."""
    where = Run.at(run.ctl.registry, run.id)
    newest = callbacks_reader.read_run(
        where, callbacks_reader.Position(),
        launches=[{"id": "launch-1", "offset": 0}]).events[-1]
    assert (newest.type, newest.reason) == ("input_needed", "reminder")
    _, line = callbacks_payload.build_call(
        {where: [newest]}, now=datetime(2100, 1, 1, tzinfo=UTC))
    assert len(line) <= callbacks_payload.CALL_BYTES
    return json.loads(line)


def test_the_callback_names_every_item(run_of):
    run = four_kinds(run_of)
    assert run.drive() is None
    entries = run.sup._waiting()
    run.sup._send_input_reminder(question(run), entries[1:])
    [event] = called(run)["events"]
    assert event["items"] == [e["id"] for e in entries]


def test_more_items_than_a_call_takes_are_named_as_far_as_they_fit(run_of):
    """The event stays in the call, unfolded, and the list has all of them."""
    long = [f"{n:04d}-{'x' * 59}" for n in range(3000)]
    run = run_of([task(tid, deferredUntil=at(DAY), deferredNeedsOperator=True,
                       deferredAt=at(0)) for tid in long])
    run.sup.run.update_status(state="running")
    clock = Minutes(run)
    clock.now = T0 + HOUR
    run.sup._remind_if_due()
    [event] = called(run)["events"]
    assert event["items"] == long[:len(event["items"])]
    assert len(event["items"]) > 400
    assert len(run.sup._waiting()) == 3000
    # the series knows itself again by what it could name
    clock.now = T0 + 3 * HOUR
    run.sup._remind_if_due()
    assert [t for t, _ in clock.sent] == [HOUR, 3 * HOUR]
