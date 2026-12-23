"""PRD C.2: where a callback registered for an existing run starts.

Each test writes a record, registers through `ralphctl on-event --exec` and
then writes what happens next. The first call is what the scheduler makes up
later, so a condition that was looked up only then would not be in it.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ralphd.cli import callbacks_process
from ralphd.cli.callbacks_launches import add_launch
from ralphd.cli.callbacks_schedule import Scheduler
from ralphd.cli.callbacks_store import ENV_DIR, Run, Store
from tests.conftest import call_ralphctl_in_process

PARK = {"kind": "dead_end", "deadEndKind": "stagnation"}
ASKS = ("input_needed", "stagnation")
LATER = datetime(2100, 1, 1, tzinfo=UTC)  # past every burst and pause


class Desk:
    def __init__(self, tmp_path: Path, capsys) -> None:
        self.state = tmp_path / "state"
        self.record = self.state / "runs" / "my-run" / "events.jsonl"
        self.record.parent.mkdir(parents=True)
        self.store = Store(tmp_path / "callbacks")
        self.capsys = capsys
        self.lines = 0

    def line(self, type_: str, **fields) -> str:
        self.lines += 1
        return json.dumps({"id": self.lines, "ts": "2026-01-02T03:04:05Z",
                           "type": type_, **fields})

    def write(self, text: str) -> None:
        with self.record.open("a") as handle:
            handle.write(text)

    def append(self, type_: str, **fields) -> None:
        self.write(self.line(type_, **fields) + "\n")

    def state_is(self, state: str) -> None:
        self.append("state", state=state)

    def failed(self, task: str) -> None:
        self.append("task", taskId=task, newStatus="failed")

    def register(self, command: str = "true") -> dict:
        env = {**os.environ, ENV_DIR: str(self.store.root),
               "RALPHD_REGISTRY": str(self.state)}
        result = call_ralphctl_in_process(
            ["--json", "on-event", "my-run", "--exec", command], env=env,
            capsys=self.capsys)
        assert result.returncode == 0, result.stderr
        return self.store.registration(json.loads(result.stdout)["id"])

    def first_call(self, command: str = "true") -> list[tuple[str, str]]:
        """`(type, reason or task)` of each event of the call that is due for
        `command`."""
        calls = []

        class Ended:
            def poll(self):
                return 0

        def start(call):
            calls.append(call)
            return Ended()

        Scheduler(self.store, start=start,
                  clock=lambda: LATER).look()
        return [(event["type"], event.get("reason") or event.get("task"))
                for call in calls if call.command == command
                for event in json.loads(call.payload)["events"]]


@pytest.fixture
def desk(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(callbacks_process, "start_process", lambda store: None)
    desk = Desk(tmp_path, capsys)
    desk.state_is("running")
    return desk


def test_a_running_run_brings_only_what_comes_later(desk):
    desk.failed("001")
    desk.append("input.parked", **PARK)
    desk.append("input.answered")
    desk.state_is("running")
    size = desk.record.stat().st_size

    registration = desk.register()

    assert registration["start"]["offset"] == size
    assert registration["park"] is None
    assert desk.first_call() == []
    desk.failed("002")
    assert desk.first_call() == [("task_failed", "002")]


def test_a_parked_run_brings_its_park(desk):
    desk.failed("001")
    desk.append("input.parked", **PARK)
    desk.state_is("awaiting_input")

    park = desk.register()["park"]

    assert (park["reason"], park["time"]) == ("stagnation", "2026-01-02T03:04:05Z")
    assert park["id"].startswith("ev-")
    assert desk.first_call() == [ASKS]


def test_a_parked_run_answered_before_the_first_call_still_brings_its_park(desk):
    desk.append("input.parked", **PARK)
    desk.state_is("awaiting_input")

    desk.register()
    desk.append("input.answered")
    desk.state_is("running")

    assert desk.first_call() == [ASKS]


def test_a_resumed_and_still_parked_run_brings_its_park(desk):
    desk.append("input.parked", **PARK)
    desk.state_is("awaiting_input")
    (desk.record.parent / "host.json").write_text(
        json.dumps({"recordOffset": desk.record.stat().st_size}))
    desk.state_is("awaiting_input")

    desk.register()

    assert desk.first_call() == [ASKS]


@pytest.mark.parametrize("closing", [
    ("input.answered", {}),
    ("input.timed_out", {}),
    ("state", {"state": "running"}),
])
def test_an_answered_run_brings_no_park(desk, closing):
    desk.append("input.parked", **PARK)
    desk.state_is("awaiting_input")
    desk.append(closing[0], **closing[1])

    assert desk.register()["park"] is None
    assert desk.first_call() == []


def test_a_park_that_timed_out_as_it_parked_asks_nothing(desk):
    desk.append("input.parked", timeoutAtPark=True, **PARK)

    assert desk.register()["park"] is None
    assert desk.first_call() == []


def test_an_aborted_run_brings_its_ending_and_no_park(desk):
    desk.append("input.parked", **PARK)
    desk.state_is("aborted")

    assert desk.register()["park"] is None
    assert desk.first_call() == [("run_ended", "aborted")]


def test_an_ended_run_brings_its_ending_and_nothing_before_it(desk):
    desk.failed("001")
    desk.state_is("succeeded")

    desk.register()

    assert desk.first_call() == [("run_ended", "succeeded")]


def test_a_resume_before_the_first_call_takes_the_ending_back_from_nobody(desk):
    desk.state_is("exhausted")
    desk.register()

    with desk.store.registry() as reg:
        add_launch(desk.store, reg, Run.at(desk.state, "my-run"),
                   desk.record.stat().st_size)
    desk.state_is("running")

    assert desk.first_call() == [("run_ended", "exhausted")]


def test_the_ending_of_an_earlier_launch_is_not_brought(desk):
    desk.state_is("exhausted")
    (desk.record.parent / "host.json").write_text(
        json.dumps({"recordOffset": desk.record.stat().st_size}))

    desk.register()

    assert desk.first_call() == []
    desk.state_is("succeeded")
    assert desk.first_call() == [("run_ended", "succeeded")]


def test_a_later_registration_skips_the_launches_the_run_file_already_has(desk):
    desk.register()
    desk.state_is("exhausted")
    with desk.store.registry() as reg:
        add_launch(desk.store, reg, Run.at(desk.state, "my-run"),
                   desk.record.stat().st_size)
    desk.state_is("running")

    desk.register("false")

    assert desk.first_call("false") == []
    desk.state_is("succeeded")
    assert desk.first_call("false") == [("run_ended", "succeeded")]


@pytest.mark.parametrize("type_, fields, brought", [
    ("task", {"taskId": "002", "newStatus": "failed"}, ("task_failed", "002")),
    ("input.parked", PARK, ASKS),
])
def test_a_half_line_is_left_for_later(desk, type_, fields, brought):
    desk.failed("001")
    size = desk.record.stat().st_size
    line = desk.line(type_, **fields)
    desk.write(line[:20])

    registration = desk.register()

    assert registration["start"]["offset"] == size
    assert registration["park"] is None
    assert desk.first_call() == []
    desk.write(line[20:] + "\n")
    assert desk.first_call() == [brought]


def test_a_park_beside_a_half_answer_is_open(desk):
    desk.append("input.parked", **PARK)
    desk.write(desk.line("input.answered")[:20])

    desk.register()

    assert desk.first_call() == [ASKS]


def test_a_run_without_a_record_starts_at_the_beginning(desk):
    desk.record.unlink()

    assert desk.register()["start"] == {"offset": 0, "line": None, "first": None,
                                        "endings": 0}
    assert desk.first_call() == []
    desk.state_is("succeeded")
    assert desk.first_call() == [("run_ended", "succeeded")]
