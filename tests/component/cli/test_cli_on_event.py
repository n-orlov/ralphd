"""PRD C.1: `ralphctl on-event`, registering for an existing run, listing and
removing, with both outputs and the exit codes.

The background process is not started: a recorder stands for `start_process`.
Every command registered here holds a planted secret, and no output or error
may show it.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from ralphd.cli import callbacks_process, callbacks_reader
from ralphd.cli.callbacks_caller import make_call
from ralphd.cli.callbacks_schedule import Scheduler
from ralphd.cli.callbacks_store import ENV_DIR, Registry, Run, Store
from tests.conftest import call_ralphctl_in_process

SECRET = "planted-secret-4711"
COMMAND = f"true {SECRET}"
ID = re.compile(r"cb-[0-9a-f]{8}")


class Desk:
    def __init__(self, tmp_path: Path, capsys) -> None:
        self.state = tmp_path / "state"
        self.store = Store(tmp_path / "callbacks")
        self.capsys = capsys
        self.started: list[Store] = []

    def record(self, run_id: str = "my-run", state: Path | None = None) -> Path:
        return (state or self.state) / "runs" / run_id / "events.jsonl"

    def run(self, run_id: str = "my-run", state: Path | None = None) -> Run:
        return Run.at(state or self.state, run_id)

    def append(self, type_: str, run_id: str = "my-run",
               state_dir: Path | None = None, **fields) -> None:
        record = self.record(run_id, state_dir)
        record.parent.mkdir(parents=True, exist_ok=True)
        number = len(record.read_text().splitlines()) + 1 if record.exists() else 1
        line = {"id": number, "ts": "2026-01-02T03:04:05Z", "type": type_, **fields}
        with record.open("a") as handle:
            handle.write(json.dumps(line) + "\n")

    def cli(self, *argv: str, state: Path | None = None, root: Path | None = None):
        env = {**os.environ, ENV_DIR: str(root or self.store.root),
               "RALPHD_REGISTRY": str(state or self.state)}
        result = call_ralphctl_in_process(list(argv), env=env, capsys=self.capsys)
        assert SECRET not in result.stdout + result.stderr
        return result

    def json(self, *argv: str, **where) -> dict:
        result = self.cli("--json", *argv, **where)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    def register(self, command: str = COMMAND, run_id: str = "my-run", **where) -> str:
        return self.json("on-event", run_id, "--exec", command, **where)["id"]

    def deliver(self) -> None:
        """Call whatever waits, and save the positions."""
        Scheduler(self.store, burst=0.0,
                  start=lambda call: make_call(self.store, call)).look()


@pytest.fixture
def desk(tmp_path, monkeypatch, capsys):
    desk = Desk(tmp_path, capsys)
    monkeypatch.setattr(callbacks_process, "start_process", desk.started.append)
    desk.append("state", state="running")
    return desk


# -- registering --------------------------------------------------------------

def test_exec_registers_and_says_so_in_both_outputs(desk):
    obj = desk.json("on-event", "my-run", "--exec", COMMAND)

    assert ID.fullmatch(obj["id"])
    assert obj == {"id": obj["id"], "run": "my-run",
                   "stateDir": os.path.realpath(desk.state), "created": True,
                   "process": "restarted"}
    assert len(desk.started) == 1
    record = desk.store.registration(obj["id"])
    assert record["command"] == COMMAND
    assert record["env"]["HOME"] == os.environ["HOME"]
    assert "RALPHD_REGISTRY" not in record["env"]

    text = desk.cli("on-event", "my-run", "--exec", f"{COMMAND} again")
    assert text.returncode == 0 and text.stderr == ""
    assert re.fullmatch(r"cb-[0-9a-f]{8} registered for my-run\nprocess: restarted\n",
                        text.stdout)


def test_the_run_may_follow_the_command(desk):
    result = desk.cli("on-event", "--exec", COMMAND, "my-run")

    assert result.returncode == 0, result.stderr
    assert [r["run"] for r in desk.store.registrations()] == ["my-run"]


def test_a_repeat_keeps_its_id_and_changes_nothing(desk, monkeypatch):
    first = desk.register()
    path = desk.store.root / "registrations" / f"{first}.json"
    before = path.read_bytes()
    desk.append("task", taskId="001", newStatus="failed")
    monkeypatch.setenv("TZ", "Etc/GMT-3")

    repeat = desk.json("on-event", "my-run", "--exec", COMMAND)

    assert (repeat["id"], repeat["created"]) == (first, False)
    assert path.read_bytes() == before
    assert len(desk.store.registrations()) == 1
    text = desk.cli("on-event", "my-run", "--exec", COMMAND)
    assert text.stdout.startswith(f"{first} is already registered for my-run\n")


def test_each_command_and_each_run_has_its_own_id_and_a_removal_ends_it(desk):
    desk.append("state", "other-run", state="running")
    ids = {desk.register(), desk.register(f"{COMMAND} "), desk.register(run_id="other-run")}
    assert len(ids) == 3

    first = desk.register()
    desk.json("on-event", "my-run", "--remove", first)

    assert desk.register() not in ids


def test_the_longest_command_is_8_kib_of_bytes(desk):
    longest = COMMAND + " " + "é" * ((8 * 1024 - len(COMMAND) - 1) // 2)
    longest += "x" * (8 * 1024 - len(longest.encode()))

    assert desk.cli("on-event", "my-run", "--exec", longest).returncode == 0
    for refused in (longest + "x", ""):
        result = desk.cli("on-event", "my-run", "--exec", refused)
        assert result.returncode == 2 and result.stdout == ""
    assert "empty" in desk.cli("on-event", "my-run", "--exec", "").stderr
    assert len(desk.store.registrations()) == 1


def test_registrations_of_a_deleted_run_with_the_same_id_are_not_kept(desk):
    old = desk.register()
    desk.record().write_text("")
    desk.append("state", state="running", resumed=True)

    new = desk.json("on-event", "my-run", "--exec", COMMAND)

    assert new["created"] and new["id"] != old
    assert [r["id"] for r in desk.store.registrations()] == [new["id"]]


# -- listing ------------------------------------------------------------------

def test_the_listing_covers_all_state_directories_or_one_run(desk, tmp_path):
    other = tmp_path / "second"
    desk.append("state", state_dir=other, state="running")
    desk.append("state", "other-run", state="running")
    first = desk.register()
    second = desk.register(state=other)
    third = desk.register(run_id="other-run")
    desk.append("task", taskId="001", newStatus="failed")
    desk.append("task", taskId="002", newStatus="failed")

    listed = desk.json("on-event")

    assert listed["process"] == "restarted"
    rows = {row["id"]: row for row in listed["callbacks"]}
    assert set(rows) == {first, second, third}
    assert rows[first] == {
        "id": first, "run": "my-run", "stateDir": os.path.realpath(desk.state),
        "state": "live", "createdAt": desk.store.registration(first)["createdAt"],
        "waiting": 2, "failing": None}
    assert (rows[second]["stateDir"], rows[second]["waiting"]) == (
        os.path.realpath(other), 0)
    assert [row["id"] for row in desk.json("on-event", "my-run")["callbacks"]] == [first]
    assert [row["id"] for row in
            desk.json("on-event", "my-run", state=other)["callbacks"]] == [second]

    text = desk.cli("on-event", "my-run").stdout.splitlines()
    assert text[0] == "process: restarted"
    assert text[1].startswith(f"{first}  my-run  live  waiting 2  created ")
    assert len(text) == 2 and "failing" not in text[1]


def test_nothing_registered_lists_nothing_and_creates_nothing(desk):
    assert desk.json("on-event") == {"process": "not needed", "callbacks": []}
    assert desk.cli("on-event", "my-run").stdout == (
        "process: not needed\nno callbacks registered\n")
    assert desk.json("on-event", "my-run", "--remove") == {"removed": []}
    assert desk.cli("on-event", "my-run", "--remove").stdout == "nothing to remove\n"
    assert not desk.store.root.exists() and desk.started == []


def test_a_failing_command_is_shown(desk):
    command = f"false {SECRET}"
    desk.register(command)
    desk.append("state", state="succeeded")
    desk.deliver()

    row, = desk.json("on-event")["callbacks"]

    assert row["failing"] == desk.store.inbox(command)["failure"]
    assert set(row["failing"]) == {"since", "tries", "last", "nextTryAt"}
    assert (row["failing"]["last"], row["failing"]["tries"], row["waiting"]) == (
        "exit 1", 1, 1)
    assert "failing: exit 1, 1 tries since " in desk.cli("on-event").stdout


def test_a_registration_with_everything_delivered_is_idle(desk):
    key = desk.register()
    desk.append("state", state="succeeded")
    desk.deliver()

    listed = desk.json("on-event", "my-run")

    assert listed["process"] == "not needed"
    assert [(r["id"], r["state"], r["waiting"]) for r in listed["callbacks"]] == [
        (key, "idle", 0)]
    assert desk.json("on-event", "my-run", "--exec", COMMAND)["process"] == "not needed"


def test_a_running_process_is_told_as_running(desk):
    lock = desk.store.try_lock_process()
    try:
        assert desk.json("on-event", "my-run", "--exec", COMMAND)["process"] == "running"
        assert desk.json("on-event")["process"] == "running"
    finally:
        lock.release()
    assert desk.started == []


@pytest.mark.parametrize("as_json", [True, False])
def test_a_process_that_cannot_be_started_leaves_the_registration(
        desk, monkeypatch, as_json):
    def cannot(store):
        raise OSError(12, "Cannot allocate memory")

    monkeypatch.setattr(callbacks_process, "start_process", cannot)
    reason = "the callback process cannot be started: Cannot allocate memory"
    flags = ["--json"] if as_json else []

    registered = desk.cli(*flags, "on-event", "my-run", "--exec", COMMAND)
    listed = desk.cli(*flags, "on-event", "my-run")

    assert len(desk.store.registrations()) == 1
    for result in (registered, listed):
        assert result.returncode == 0
        assert result.stderr == f"ralphctl: {reason}\n"
        if as_json:
            obj = json.loads(result.stdout)
            assert (obj["process"], obj["error"]) == ("down", reason)
        else:
            assert f"process: down ({reason})" in result.stdout


# -- removing -----------------------------------------------------------------

def test_remove_takes_one_or_all_and_the_last_one_takes_the_run_file(desk):
    first, second, third = (desk.register(f"{COMMAND} {n}") for n in range(3))

    assert desk.json("on-event", "my-run", "--remove", second) == {"removed": [second]}
    assert desk.store.run_file(desk.run()) is not None
    text = desk.cli("on-event", "my-run", "--remove")

    assert sorted(text.stdout.splitlines()) == sorted(
        [f"removed {first}", f"removed {third}"])
    assert desk.store.registrations() == []
    assert desk.store.run_file(desk.run()) is None


def test_a_run_whose_directory_is_gone_can_still_be_listed_and_removed(desk):
    key = desk.register()
    desk.record().unlink()
    desk.record().parent.rmdir()

    assert [r["id"] for r in desk.json("on-event", "my-run")["callbacks"]] == [key]
    assert desk.json("on-event", "my-run", "--remove") == {"removed": [key]}
    assert desk.cli("on-event", "my-run").returncode == 3


# -- exit codes ---------------------------------------------------------------

@pytest.mark.parametrize("argv", [
    ("--exec", COMMAND),
    ("--remove",),
    ("my-run", "--exec", COMMAND, "--remove"),
    ("my-run", "--exec"),
    # a command that was not quoted
    ("my-run", "--exec", "true", SECRET),
    ("my-run", "--exec", "true", f"--token={SECRET}"),
    ("my-run", "--exce", COMMAND),
    # an unknown option where a run could stand
    ("--not-a-real-option",),
    (f"--exce={SECRET}",),
    ("--exec", "true", f"--token={SECRET}"),
    ("--remove", f"-x{SECRET}"),
    # argparse quotes these two in its own messages
    ("my-run", f"--={SECRET}"),
    ("my-run", f"--help={SECRET}"),
    ("my-run", "--exec", "true", f"--={SECRET}"),
])
def test_a_usage_error_exits_2_and_registers_nothing(desk, argv):
    result = desk.cli("on-event", *argv)

    assert result.returncode == 2 and result.stdout == ""
    assert not desk.store.root.exists()


@pytest.mark.parametrize("argv", [
    ("--exec", SECRET, "on-event", "my-run"),
    (f"--={SECRET}", "on-event", "my-run"),
    (f"--json={SECRET}", "on-event", "my-run"),
    # the value of an option put before the verb is read as the command
    ("--token", SECRET, "on-event", "my-run"),
    ("--exec", SECRET, "on-event", "stop"),
    ("--exec", "echo", "on-event", "my-run", f"--token={SECRET}"),
    (f"--exec=echo {SECRET}", "on-event", "stop", f"--token={SECRET}"),
    # a command line put before the verb
    (f"notify --token={SECRET}", "on-event", "my-run"),
])
def test_an_option_before_the_command_is_refused_without_its_value(desk, argv):
    """ralphctl's own parser refuses it, not that of `on-event`."""
    result = desk.cli(*argv)

    assert result.returncode == 2 and "not shown" in result.stderr
    assert not desk.store.root.exists()


@pytest.mark.parametrize("argv, message", [
    (("status", "on-event", "--unrecognized-option"),
     "unrecognized arguments: --unrecognized-option"),
    (("--bogus", "status", "on-event"), "unrecognized arguments: --bogus"),
    (("--json=many", "status", "on-event"),
     "argument --json: ignored explicit argument 'many'"),
    (("status", "my-run", "--on-event", "data"),
     "unrecognized arguments: --on-event data"),
    (("status", "my-run", "on-event"), "unrecognized arguments: on-event"),
    (("abort", "my-run", "--exec", "on-event"),
     "unrecognized arguments: --exec on-event"),
    # the option before the command: the first word that is a command counts
    (("--remove", "status", "on-event"), "unrecognized arguments: --remove"),
    (("--on-event", "status", "my-run"), "unrecognized arguments: --on-event"),
    (("--on-event=data", "abort", "on-event"),
     "unrecognized arguments: --on-event=data"),
    (("--exec", "stop", "on-event", "my-run", "--bogus=1"),
     "unrecognized arguments: --exec my-run --bogus=1"),
    (("--on-event", "status", "start"), "unrecognized arguments: --on-event"),
    (("--remove", "logsf", "on-event"), "unrecognized arguments: --remove"),
])
def test_another_commands_usage_error_says_what_it_refuses(desk, argv, message):
    """The verb or the option as the data of another command."""
    result = desk.cli(*argv)

    assert result.returncode == 2 and result.stdout == ""
    assert result.stderr.endswith(f"error: {message}\n")


@pytest.mark.parametrize("argv", [
    ("stautus", "on-event"),
    ("Status", "on-event"),
    ("stautus", "my-run", "--on-event", "data"),
    ("--bogus", "stautus", "my-run", "--on-event", "data"),
    ("--on-event", "stautus", "status", "on-event"),
])
def test_a_misspelled_command_is_named_beside_the_verb_or_the_option(desk, argv):
    result = desk.cli(*argv)

    refused = next(arg for arg in argv if arg.lower().startswith("sta"))
    assert result.returncode == 2 and f"invalid choice: '{refused}'" in result.stderr


@pytest.mark.parametrize("argv", [
    ("no-such-run",),
    ("no-such-run", "--exec", COMMAND),
    ("no-such-run", "--remove"),
    ("..", "--exec", COMMAND),
    ("../runs/my-run", "--exec", COMMAND),
    # a command that was not quoted, whose tail reads as the run
    ("--exec", "true", SECRET),
    ("my-run", "--remove", "cb-00000000"),
    ("my-run", "--remove", COMMAND),
    ("my-run", "--remove", ""),
])
def test_an_unknown_run_or_registration_exits_3(desk, argv):
    result = desk.cli("on-event", *argv)

    assert result.returncode == 3 and result.stdout == ""
    assert desk.store.registrations() == []


def test_another_runs_registration_id_is_unknown(desk):
    desk.append("state", "other-run", state="running")
    other = desk.register(run_id="other-run")
    desk.register()

    assert desk.cli("on-event", "my-run", "--remove", other).returncode == 3
    assert len(desk.store.registrations()) == 2


def forbid(monkeypatch, directory: Path) -> None:
    """Make `directory` one that this user may not read, for root too."""
    listdir = os.listdir

    def refuse(path="."):
        if str(path) == os.path.realpath(directory):
            raise PermissionError(13, "Permission denied")
        return listdir(path)

    monkeypatch.setattr(callbacks_reader.os, "listdir", refuse)


@pytest.mark.parametrize("registered", [True, False])
@pytest.mark.parametrize("form", [
    ("--exec", COMMAND), ("--exec", f"{COMMAND} again"), (), ("--remove",)])
def test_a_run_directory_that_cannot_be_read_exits_3(
        desk, monkeypatch, form, registered):
    if registered:
        desk.register()
    before = desk.store.registrations()
    forbid(monkeypatch, desk.record().parent)

    result = desk.cli("on-event", "my-run", *form)

    assert result.returncode == 3 and result.stdout == ""
    assert "the run directory cannot be read: Permission denied" in result.stderr
    assert desk.store.registrations() == before
    assert desk.store.root.exists() == registered


def test_an_unreadable_run_is_still_in_the_listing_of_all_which_exits_3(
        desk, monkeypatch):
    desk.append("state", "other-run", state="running")
    keys = {desk.register(), desk.register(run_id="other-run")}
    forbid(monkeypatch, desk.record().parent)

    result = desk.cli("--json", "on-event")

    assert result.returncode == 3
    assert {row["id"] for row in json.loads(result.stdout)["callbacks"]} == keys
    assert "the directory of run my-run cannot be read: Permission denied" in result.stderr
    assert "other-run" not in result.stderr


def test_a_callbacks_directory_that_cannot_be_read_exits_1(desk, tmp_path):
    blocked = tmp_path / "blocked"
    blocked.mkdir()
    (blocked / "registrations").write_text("")

    for argv in ((), ("my-run",), ("a-gone-run",), ("a-gone-run", "--remove")):
        result = desk.cli("on-event", *argv, root=blocked)
        assert result.returncode == 1 and result.stdout == "", argv


def test_a_callbacks_directory_that_cannot_be_written_exits_1(desk, tmp_path):
    blocked = tmp_path / "a-file"
    blocked.write_text("")

    result = desk.cli("on-event", "my-run", "--exec", COMMAND, root=blocked)

    assert result.returncode == 1 and result.stdout == ""
    assert "cannot be stored" in result.stderr
    assert desk.started == []


def test_a_registration_that_cannot_be_written_leaves_nothing(desk, monkeypatch):
    def full(self, record):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Registry, "write_registration", full)

    result = desk.cli("on-event", "my-run", "--exec", COMMAND)

    assert result.returncode == 1
    assert "No space left on device" in result.stderr
    assert desk.store.run_file(desk.run()) is None


def test_a_removal_that_cannot_be_stored_exits_1(desk, monkeypatch):
    desk.register()

    def refuse(self, key):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Registry, "remove_registration", refuse)

    result = desk.cli("on-event", "my-run", "--remove")

    assert result.returncode == 1 and "cannot be removed" in result.stderr
    assert len(desk.store.registrations()) == 1


def test_the_help_says_where_a_secret_belongs(desk):
    result = desk.cli("on-event", "--help")

    assert result.returncode == 0
    assert "keep a secret in a file" in " ".join(result.stdout.split())
