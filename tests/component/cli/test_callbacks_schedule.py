"""PRD D.3: when calls are made, what is saved, and the pauses.

`ralphd.cli.callbacks_schedule` over a temporary callbacks directory and run
records written by the test. The clock is the test's own, and the command is a
shell script that notes what it reads and exits as the test tells it to. Its
calls are made by the caller's own code, in this process.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import shlex
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ralphd.cli.callbacks_caller import Call, caller_environment, make_call
from ralphd.cli.callbacks_launches import add_launch
from ralphd.cli.callbacks_reader import Position, read_run, record_size
from ralphd.cli.callbacks_schedule import Scheduler, standing
from ralphd.cli.callbacks_store import Run, Store
from tests.conftest import with_ralphd_importable
from tests.event_wait import wait_bound

NOW = datetime(2026, 1, 2, 3, 0, 0, tzinfo=UTC)
AT_START = {"offset": 0, "line": None, "first": None, "endings": 0}


def stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


class Held:
    """A caller whose call is under way until the test ends it."""

    def __init__(self, call: Call) -> None:
        self.call = call
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode


class Desk:
    def __init__(self, tmp_path: Path) -> None:
        self.state = tmp_path / "state"
        self.dir = tmp_path / "marks"
        self.dir.mkdir()
        self.store = Store(tmp_path / "callbacks")
        self.command = (f"cat >> {shlex.quote(str(self.dir / 'calls'))}; "
                        f"eval \"$(cat {shlex.quote(str(self.dir / 'then'))})\"")
        self.seconds = 0.0
        self.hold = False
        self.held: list[Held] = []
        self.lines: dict[str, int] = {}
        self.command_ends("exit 0")
        self.scheduler = self.new_scheduler()

    def now(self) -> datetime:
        return NOW + timedelta(seconds=self.seconds)

    def command_ends(self, how: str) -> None:
        (self.dir / "then").write_text(how)

    def start(self, call: Call) -> Held:
        caller = Held(call)
        if self.hold:
            self.held.append(caller)
        else:
            self.finish(caller)
        return caller

    def finish(self, caller: Held) -> None:
        make_call(self.store, caller.call, clock=self.now)
        caller.returncode = 0

    def new_scheduler(self) -> Scheduler:
        """As after a restart of the process: nothing is remembered."""
        return Scheduler(self.store, clock=self.now, start=self.start)

    def restart(self) -> None:
        self.scheduler = self.new_scheduler()

    def run(self, run_id: str = "my-run") -> Run:
        return Run.at(self.state, run_id)

    def record(self, run_id: str = "my-run") -> Path:
        return self.state / "runs" / run_id / "events.jsonl"

    def append(self, type_: str, run_id: str = "my-run", **fields) -> None:
        record = self.record(run_id)
        record.parent.mkdir(parents=True, exist_ok=True)
        self.lines[run_id] = number = self.lines.get(run_id, 0) + 1
        line = {"id": number, "ts": stamp(self.now()), "type": type_, **fields}
        with record.open("a") as handle:
            handle.write(json.dumps(line) + "\n")

    def failed(self, task: str, run_id: str = "my-run") -> None:
        self.append("task", run_id, taskId=task, newStatus="failed")

    def register(self, run_id: str = "my-run", number: int = 1, *,
                 command: str | None = None, start: dict = AT_START,
                 park: dict | None = None) -> str:
        key = f"cb-{number:08x}"
        run = self.run(run_id)
        self.record(run_id).parent.mkdir(parents=True, exist_ok=True)
        with self.store.registry() as reg:
            if self.store.run_file(run) is None:
                reg.write_run(run, {"launches": [
                    {"id": f"launch-{run_id}", "offset": 0, "container": None,
                     "startedAt": stamp(NOW)}]})
            reg.write_registration({
                "id": key, "command": command or self.command,
                "stateDir": run.state_dir, "run": run.run_id,
                "createdAt": stamp(NOW), "start": start, "park": park,
                "env": {"PATH": os.environ["PATH"], "HOME": str(self.dir)}})
        return key

    def look(self, at: float | None = None):
        if at is not None:
            self.seconds = at
        return self.scheduler.look()

    def calls(self) -> list[dict]:
        try:
            text = (self.dir / "calls").read_text()
        except FileNotFoundError:
            return []
        return [json.loads(line) for line in text.splitlines()]

    def delivered(self, call: int = -1) -> list[tuple[str, str]]:
        return [(e["run"], e.get("task") or e["type"])
                for e in self.calls()[call]["events"]]

    def inbox(self) -> dict:
        return self.store.inbox(self.command) or {}

    def log(self) -> str:
        return (self.store.root / "log").read_text()


@pytest.fixture
def desk(tmp_path):
    return Desk(tmp_path)


# -- when ----------------------------------------------------------------------

def test_a_burst_is_one_call_45_seconds_after_its_earliest_event(desk):
    desk.register()
    desk.failed("001")
    desk.seconds = 30
    desk.failed("002")
    assert desk.look(at=44).started == []
    assert desk.calls() == []
    desk.look(at=45)
    assert desk.delivered() == [("my-run", "001"), ("my-run", "002")]
    assert desk.look(at=200).started == []
    assert len(desk.calls()) == 1


def test_a_run_ended_goes_at_once_with_everything_that_waits(desk):
    desk.register("one", 1)
    desk.register("two", 2)
    desk.failed("001", "one")
    assert desk.look(at=1).started == []
    desk.append("state", "two", state="failed")
    desk.look(at=2)
    assert desk.delivered() == [("one", "001"), ("two", "run_ended")]


def test_a_backlog_is_one_call_over_all_runs_of_the_inbox(desk):
    for number, run_id in enumerate(("one", "two"), 1):
        desk.register(run_id, number)
    desk.failed("001", "one")
    desk.seconds = 100
    desk.failed("002", "two")
    desk.seconds = 200
    desk.failed("003", "one")
    desk.restart()
    look = desk.look(at=90_000)
    assert len(look.started) == 1
    assert desk.delivered() == [("one", "001"), ("two", "002"), ("one", "003")]
    ends = {key: saved["offset"] for key, saved in desk.inbox()["positions"].items()}
    assert ends == {"cb-00000001": record_size(desk.record("one").parent),
                    "cb-00000002": record_size(desk.record("two").parent)}
    assert desk.look(at=90_100).started == []


def test_two_commands_are_two_inboxes(desk):
    desk.register(number=1)
    desk.register(number=2, command=desk.command + " # other")
    desk.failed("001")
    assert len(desk.look(at=45).started) == 2
    assert len(desk.calls()) == 2


def test_events_that_arrive_during_a_call_wait_for_the_next_one(desk):
    desk.register()
    desk.hold = True
    desk.failed("001")
    desk.look(at=45)
    desk.failed("002")
    desk.append("state", state="succeeded")
    assert desk.look(at=300).started == []
    desk.finish(desk.held[0])
    assert desk.delivered() == [("my-run", "001")]
    desk.hold = False
    desk.look(at=301)
    assert desk.delivered() == [("my-run", "002"), ("my-run", "run_ended")]


def test_no_call_is_started_while_another_holder_has_the_inbox(desk):
    desk.register()
    desk.failed("001")
    lock = desk.store.try_lock_inbox(desk.command)
    with lock:
        assert desk.look(at=45).started == []
    assert len(desk.look().started) == 1


# -- failures ------------------------------------------------------------------

def test_the_pauses_double_up_to_ten_minutes_and_a_restart_keeps_them(desk):
    desk.register()
    desk.command_ends("exit 3")
    desk.failed("001")
    due = 45.0
    for tries, pause in enumerate((30, 60, 120, 240, 480, 600, 600), 1):
        desk.restart()
        assert desk.look(at=due - 1).started == []
        assert len(desk.look(at=due).started) == 1
        assert desk.inbox()["failure"] == {
            "since": stamp(NOW + timedelta(seconds=45)), "tries": tries,
            "last": "exit 3", "nextTryAt": stamp(NOW + timedelta(seconds=due + pause))}
        assert desk.inbox()["positions"] == {}
        due += pause
    assert len(desk.calls()) == 7
    assert len({call["id"] for call in desk.calls()}) == 1
    assert len({call["events"][0]["id"] for call in desk.calls()}) == 1


def test_what_arrives_while_failing_goes_out_with_the_next_try(desk):
    desk.register("one", 1)
    desk.command_ends("exit 1")
    desk.failed("001", "one")
    desk.look(at=45)
    desk.seconds = 50
    desk.failed("002", "one")
    desk.register("two", 2)
    desk.failed("003", "two")
    assert desk.look(at=74).started == []
    desk.command_ends("exit 0")
    # the pause over, what came 25 s ago does not wait out a burst of its own
    desk.look(at=75)
    assert desk.delivered() == [("one", "001"), ("one", "002"), ("two", "003")]
    assert desk.calls()[1]["id"] != desk.calls()[0]["id"]


def test_a_restart_does_not_put_a_new_burst_before_the_next_try(desk):
    desk.register()
    desk.command_ends("exit 1")
    desk.append("task", taskId="001", newStatus="failed", ts="soon")
    desk.look(at=0)
    desk.look(at=45)
    desk.restart()  # the event's time is read anew
    desk.look(at=75)
    assert len(desk.calls()) == 2


def test_a_run_ended_during_a_pause_does_not_shorten_it(desk):
    desk.register()
    desk.command_ends("kill -9 $$")
    desk.failed("001")
    desk.look(at=45)
    assert desk.inbox()["failure"]["last"] == "signal 9"
    desk.seconds = 46
    desk.append("state", state="aborted")
    look = desk.look()
    assert look.started == [] and look.live
    desk.command_ends("exit 0")
    assert desk.look(at=74).started == []
    desk.look(at=75)
    assert desk.delivered() == [("my-run", "001"), ("my-run", "run_ended")]


def test_a_success_resets_the_pause(desk):
    desk.register()
    desk.command_ends("exit 1")
    desk.failed("001")
    for at in (45, 75):
        desk.look(at=at)
    assert desk.inbox()["failure"]["tries"] == 2
    desk.command_ends("exit 0")
    desk.look(at=135)
    assert desk.inbox()["failure"] is None
    desk.command_ends("exit 1")
    desk.failed("002")
    desk.look(at=180)
    assert desk.delivered() == [("my-run", "002")]
    assert desk.inbox()["failure"] == {
        "since": stamp(desk.now()), "tries": 1, "last": "exit 1",
        "nextTryAt": stamp(desk.now() + timedelta(seconds=30))}


def test_an_attempt_without_a_result_is_interrupted_and_pauses(desk):
    desk.register()
    desk.failed("001")
    with desk.store.try_lock_inbox(desk.command) as lock:
        lock.write({"positions": {}, "failure": None,
                    "attempt": {"callId": "call-x", "startedAt": stamp(NOW)}})
    desk.look(at=45)
    assert desk.calls() == []
    assert desk.inbox()["failure"]["last"] == "interrupted"
    desk.look(at=75)
    assert desk.delivered() == [("my-run", "001")]


def test_a_resume_while_a_death_is_being_retried_keeps_the_death(desk):
    desk.register()
    run = desk.run()
    desk.failed("001")
    with desk.store.registry() as reg:
        record = desk.store.run_file(run)
        record["launches"][0]["ending"] = {"reason": "container_died",
                                           "time": stamp(desk.now())}
        reg.write_run(run, record)
    desk.command_ends("exit 1")
    desk.look(at=0)
    death = desk.calls()[0]["events"][-1]
    assert (death["type"], death["reason"]) == ("run_ended", "container_died")

    with desk.store.launch_lock(run), desk.store.registry() as reg:
        add_launch(desk.store, reg, run, record_size(desk.record().parent),
                   now=desk.now())
    desk.seconds = 10
    desk.failed("002")
    assert desk.look(at=29).started == []
    desk.command_ends("exit 0")
    assert desk.look(at=30).live
    events = desk.calls()[1]["events"]
    assert [e["type"] for e in events] == ["task_failed", "run_ended", "task_failed"]
    assert events[1] == death

    assert desk.look(at=100).started == []
    desk.append("state", state="succeeded")
    desk.look(at=101)
    (last,) = desk.calls()[2]["events"]
    assert last["reason"] == "succeeded" and last["id"] != death["id"]


# -- the launch lock ----------------------------------------------------------

def resume_would_wait(desk: Desk) -> bool:
    """Whether a `resume` would wait for the run's launch lock now."""
    path = desk.store.root / "runs" / f"{desk.run().key}.lock"
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def ending_of_the_last_launch(desk: Desk) -> str:
    launches = desk.store.run_file(desk.run())["launches"]
    events = read_run(desk.run(), Position(), launches=launches).events
    return [event.id for event in events if event.type == "run_ended"][-1]


def test_an_ending_waits_for_the_launch_lock_and_nothing_else_does(desk):
    desk.register()
    desk.append("state", state="succeeded")
    desk.failed("001")
    ending = ending_of_the_last_launch(desk)
    with desk.store.launch_lock(desk.run()):
        assert desk.look(at=45).live
        assert desk.delivered() == [("my-run", "001")]
        assert desk.inbox()["failure"] is None
    with desk.store.registry() as reg:  # what that `resume` added
        add_launch(desk.store, reg, desk.run(), record_size(desk.record().parent))
    desk.look(at=46)
    (event,) = desk.calls()[1]["events"]
    assert (event["type"], event["id"]) == ("run_ended", ending)


@pytest.mark.parametrize("earlier", [1, 2])
def test_a_resume_that_has_added_no_launch_holds_back_no_other_event(desk, earlier):
    """A registration of a run that was resumed before counts the earlier endings
    as covered and has no position of its own yet."""
    desk.register(start={**AT_START, "endings": earlier})
    run = desk.run()
    for _resume in range(earlier):
        desk.append("state", state="failed")
        with desk.store.launch_lock(run), desk.store.registry() as reg:
            add_launch(desk.store, reg, run, record_size(desk.record().parent))
    desk.append("state", state="succeeded")
    desk.failed("001")
    ending = ending_of_the_last_launch(desk)
    with desk.store.launch_lock(run):
        desk.look(at=45)
        assert desk.delivered() == [("my-run", "001")]
    desk.look(at=46)
    assert [event["id"] for event in desk.calls()[1]["events"]] == [ending]


def test_a_call_with_an_ending_holds_the_launch_lock_until_its_command_runs(desk):
    """Also with two commands: each call has a hold of its own."""
    desk.register()
    desk.register(number=2, command="true")
    desk.append("state", state="succeeded")
    desk.hold = True
    assert len(desk.look(at=0).started) == 2
    for caller in desk.held:
        assert resume_would_wait(desk)
        desk.finish(caller)
    assert not resume_would_wait(desk)


def test_the_launch_lock_is_kept_until_the_attempt_is_written_and_the_command_is_started(
        desk, monkeypatch):
    desk.register()
    desk.append("state", state="succeeded")
    seen = []
    popen = subprocess.Popen

    def probe(*args, **kwargs):
        shell = popen(*args, **kwargs)  # running, and the lock still held
        seen.append((resume_would_wait(desk), bool(desk.inbox().get("attempt"))))
        return shell

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "Popen", probe)
        desk.look(at=0)
    assert seen == [(True, True)]


def test_a_call_without_an_ending_does_not_hold_the_launch_lock(desk):
    desk.register()
    desk.failed("001")
    desk.hold = True
    assert desk.look(at=45).started
    assert not resume_would_wait(desk)


@pytest.mark.parametrize("why", ["inbox held", "paused", "out of date",
                                 "no script", "no caller"])
def test_a_call_that_is_not_made_gives_the_launch_lock_up(desk, why):
    key = desk.register()
    desk.append("state", state="succeeded")
    held = []
    if why == "no caller":
        def no_start(call):
            raise OSError("no more processes")
        scheduler = Scheduler(desk.store, clock=desk.now, start=no_start)
        assert scheduler.look().started == []
    else:
        desk.hold = True
        assert desk.look(at=0).started
        if why == "inbox held":
            held.append(desk.store.try_lock_inbox(desk.command))
        elif why == "paused":
            with desk.store.try_lock_inbox(desk.command) as lock:
                lock.write({"positions": {}, "attempt": None, "failure": {
                    "since": stamp(NOW), "tries": 1, "last": "exit 1",
                    "nextTryAt": stamp(NOW + timedelta(hours=1))}})
        elif why == "out of date":
            with desk.store.registry() as reg:
                reg.remove_registration(key)
        else:  # the command does not start
            desk.store.script_path(desk.command).mkdir(parents=True)
        desk.finish(desk.held[0])
    assert desk.calls() == []
    assert not resume_would_wait(desk)
    for lock in held:
        lock.release()


def test_a_start_that_a_failed_resume_rewrote_is_read_under_the_lock(
        desk, monkeypatch):
    """The look listed the registration while it covered the ending of the launch
    before; the `resume` failed and took that back before the look had the lock."""
    desk.register()
    desk.append("state", state="succeeded")
    run = desk.run()
    ending = ending_of_the_last_launch(desk)
    with desk.store.registry() as reg:
        add_launch(desk.store, reg, run, record_size(desk.record().parent))
    [registration] = desk.store.registrations()
    with desk.store.registry() as reg:
        reg.write_registration({**registration,
                                "start": {**AT_START, "endings": 1}})
    share = desk.store.try_share_launch_lock

    def after_it_failed(which):
        monkeypatch.setattr(desk.store, "try_share_launch_lock", share)
        with desk.store.registry() as reg:
            record = desk.store.run_file(run)
            reg.write_run(run, {**record, "launches": record["launches"][:1]})
            reg.write_registration(registration)
        return share(which)

    monkeypatch.setattr(desk.store, "try_share_launch_lock", after_it_failed)
    desk.look(at=0)
    assert [event["id"] for event in desk.calls()[0]["events"]] == [ending]


# -- what a registration began with, and its end ------------------------------

def test_the_park_a_registration_began_with_is_delivered_once(desk):
    desk.append("input.parked", kind="secret")
    size = record_size(desk.record().parent)
    park = {"id": "ev-000000000000000000000000", "time": stamp(NOW), "reason": "secret"}
    desk.register(start={"offset": size, "line": _digest(desk.record()),
                         "first": _digest(desk.record()), "endings": 0}, park=park)
    desk.look(at=45)
    assert desk.calls()[0]["events"] == [
        {"id": park["id"], "run": "my-run", "time": park["time"],
         "type": "input_needed", "reason": "secret",
         "stateDir": desk.run().state_dir}]
    assert desk.look(at=500).started == []


def test_a_park_is_kept_while_the_record_is_empty(desk):
    """It is not called then, and a call of another run does not cover it."""
    desk.append("input.parked", kind="secret")
    first = _digest(desk.record())
    line = desk.record().read_bytes()
    desk.register(start={"offset": len(line), "line": first, "first": first,
                         "endings": 0},
                  park={"id": "ev-000000000000000000000000", "time": stamp(NOW),
                        "reason": "secret"})
    desk.register("other", 2)
    desk.failed("001", "other")
    desk.record().write_bytes(b"")
    assert standing(desk.store, desk.store.registration("cb-00000001")) == (True, 0)
    assert desk.look(at=45).live
    assert [desk.delivered(call) for call in range(len(desk.calls()))] == [
        [("other", "001")]]

    desk.record().write_bytes(line)
    desk.look(at=50)
    assert desk.delivered() == [("my-run", "input_needed")]


def _digest(record: Path) -> str:
    return hashlib.sha256(record.read_bytes().rstrip(b"\n")).hexdigest()


def test_a_registration_is_idle_once_its_ending_is_delivered(desk):
    key = desk.register()
    desk.command_ends("exit 1")
    desk.append("state", state="succeeded")
    look = desk.look(at=0)
    assert look.live and look.idle == frozenset()
    assert desk.look(at=1).live
    desk.command_ends("exit 0")
    desk.look(at=30)
    look = desk.look(at=31)
    assert not look.live and look.idle == {key}


def test_an_event_of_no_usable_time_keeps_the_time_it_was_first_read(desk):
    desk.register()
    desk.command_ends("exit 1")
    desk.append("task", taskId="001", newStatus="failed", ts="soon")
    desk.seconds = 5
    assert desk.look().started == []
    desk.look(at=50)
    desk.look(at=80)
    assert [c["events"][0]["time"] for c in desk.calls()] == [
        stamp(NOW + timedelta(seconds=5))] * 2


def test_the_files_of_a_deleted_run_are_removed(desk):
    kept = desk.register("kept", 2)
    desk.register("gone", 1)
    desk.register("reused", 3)
    desk.failed("001", "gone")
    desk.failed("002", "kept")
    desk.failed("003", "reused")
    assert desk.look(at=1).started == []
    shutil.rmtree(desk.record("gone").parent)
    desk.record("reused").write_text('{"id": 1, "type": "another run"}\n')
    desk.look(at=45)
    assert desk.delivered() == [("kept", "002")]
    assert [r["id"] for r in desk.store.registrations()] == [kept]
    assert desk.store.run_file(desk.run("gone")) is None
    assert desk.store.run_file(desk.run("reused")) is None
    assert desk.store.run_file(desk.run("kept")) is not None


@contextlib.contextmanager
def _nothing_can_be_removed(monkeypatch):
    """No callback file: they go by `os.unlink`."""
    def refused(path, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(path))

    with monkeypatch.context() as patched:
        patched.setattr(os, "unlink", refused)
        yield


def test_a_registration_that_cannot_be_removed_holds_no_other_run_back(
        desk, monkeypatch):
    left = desk.register("gone", 1)
    kept = desk.register("kept", 2)
    desk.failed("001", "gone")
    desk.failed("002", "kept")
    shutil.rmtree(desk.record("gone").parent)
    with _nothing_can_be_removed(monkeypatch):
        desk.look(at=45)
        assert desk.store.registration(left) is not None
        assert desk.delivered() == [("kept", "002")]
    desk.look(at=50)
    assert [r["id"] for r in desk.store.registrations()] == [kept]


def test_the_first_line_a_look_read_outlasts_a_failed_removal(desk, monkeypatch):
    """Registered before the record had a line, and never called: only the
    process knows the first line when the id is used again."""
    desk.register()
    desk.append("state", state="running")
    assert desk.look(at=0).started == []
    shutil.rmtree(desk.record().parent)
    with _nothing_can_be_removed(monkeypatch):
        desk.look(at=1)
        desk.look(at=2)
        assert len(desk.store.registrations()) == 1
    desk.failed("001")  # the record of a new run with the id
    desk.look(at=100)
    assert desk.calls() == []
    assert desk.store.registrations() == []


def test_a_run_that_is_there_again_keeps_its_callbacks(desk, monkeypatch):
    """A look found the run directory gone, and it is back before the registry
    lock is had: the second look under the lock sees it."""
    key = desk.register()
    desk.failed("001")
    directory = desk.record().parent
    aside = directory.with_name("aside")
    directory.rename(aside)
    registry = desk.store.registry

    def once_it_is_back():
        if aside.exists():
            aside.rename(directory)
        return registry()

    with monkeypatch.context() as patched:
        patched.setattr(desk.store, "registry", once_it_is_back)
        desk.look(at=1)
    assert directory.exists()
    assert [r["id"] for r in desk.store.registrations()] == [key]
    assert desk.store.run_file(desk.run()) is not None
    desk.look(at=45)
    assert desk.delivered() == [("my-run", "001")]


def test_a_run_file_without_a_registration_goes_only_with_its_run(desk):
    desk.register()
    with desk.store.registry() as reg:
        for run_id in ("deleted", "there"):
            reg.write_run(desk.run(run_id), {"launches": []})
    desk.record("there").parent.mkdir(parents=True)

    desk.look(at=1)

    assert desk.store.run_file(desk.run("deleted")) is None
    assert desk.store.run_file(desk.run("there")) is not None
    assert desk.store.run_file(desk.run()) is not None


def test_bad_lines_and_a_broken_registration_are_logged_once_and_hold_nothing_back(desk):
    desk.register()
    desk.register("other", 2, start={"offset": 0})
    desk.failed("001")
    with desk.record().open("a") as handle:
        handle.write("not json\n")
    for at in (1, 2, 45):
        desk.look(at=at)
    assert desk.delivered() == [("my-run", "001")]
    assert desk.log().count("1 bad lines") == 1
    assert desk.log().count("cb-00000002 cannot be read") == 1
    assert desk.command not in desk.log()


def test_an_inbox_file_of_a_newer_schema_is_left_alone(desk):
    desk.register()
    desk.failed("001")
    with desk.store.try_lock_inbox(desk.command) as lock:
        lock.write({})
    (path,) = (desk.store.root / "inboxes").glob("*.json")
    path.write_text('{"schema": 2}')
    assert desk.look(at=45).started == []
    assert path.read_text() == '{"schema": 2}'


def test_the_call_is_made_by_a_caller_process_of_its_own(desk):
    desk.register()
    desk.failed("001")
    env = with_ralphd_importable({**caller_environment(os.environ),
                                  "RALPHD_CALLBACKS_DIR": str(desk.store.root)})
    scheduler = Scheduler(desk.store, env=env, clock=desk.now)
    desk.seconds = 45
    (call,) = scheduler.look().started
    (caller,) = scheduler._callers.values()
    assert caller.wait(timeout=wait_bound()) == 0
    assert [c["id"] for c in desk.calls()] == [call.id]
    assert scheduler.look().started == []
