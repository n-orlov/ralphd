"""The launcher's records, socket and never-started decisions (PRD P.1, P.5).

The launcher runs in process on a real temporary run root, with a spawn that records what it was
asked to start; the last test runs it as a child process with the fake engine as its engine command.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from ralphd.dist.launcher.launcher import (
    MAX_ARGUMENT_BYTES,
    REFUSAL_REASONS,
    Launcher,
    LauncherRefused,
    state_path,
)
from ralphd.dist.launcher.server import BadConfig, load_config, serve
from ralphd.dist.lock import LockState, read_lock, try_lock
from ralphd.dist.protocol import codec, engine_records, launcher_wire, upgrade
from ralphd.dist.protocol.durable import write_record
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.engine import read_oracle
from tests.event_wait import wait_bound, wait_for_event

pytestmark = pytest.mark.component

LAUNCHER = [sys.executable, "-m", "ralphd.dist.launcher"]
ENGINE = [sys.executable, "-m", "ralphd.testing.distfake.engine"]
PAYLOAD = '{"events":2}'


class Child:
    """A spawned process that is still running."""

    pid = os.getpid()

    def poll(self) -> None:
        return None


class Spawns:
    """The launcher's spawn: what it was asked to start, and what stood on disk at that moment."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.argvs: list[list[str]] = []
        self.seen: list[tuple[str, LockState]] = []

    def __call__(self, argv):
        launch = engine_records.read_launch_argument(argv[-1])
        state = json.loads(Path(state_path(self.root, launch["assignment"])).read_bytes())["state"] \
            if os.path.exists(state_path(self.root, launch["assignment"])) else "none"
        self.seen.append((state, read_lock(launch["run_dir"])))
        self.argvs.append(list(argv))
        return Child()


def provision(root: Path) -> None:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_record(engine_records.run_root_marker_path(root), {"identity": "install-1"})
    upgrade.write_mark(str(root / upgrade.RUN_ROOT_MARK))


def open_launcher(root: Path, **kwargs) -> Launcher:
    kwargs.setdefault("spawn", Spawns(root))
    launcher = Launcher(
        run_root=root, engine_command=["engine", "-x"], launch_timeout=10, clock=FakeClock(), **kwargs
    )
    launcher.open()
    return launcher


@pytest.fixture
def root(tmp_path) -> Path:
    provision(tmp_path / "runs")
    return tmp_path / "runs"


def start(run="run-1", assignment="a-1", epoch=1, payload=PAYLOAD) -> dict:
    return {"verb": "start", "run": run, "assignment": assignment, "epoch": epoch, "payload": payload}


def end(verb="cancel", run="run-1", assignment="a-1", epoch=1, command="c-1") -> dict:
    return {"verb": verb, "run": run, "assignment": assignment, "epoch": epoch, "command": command}


def query(run="run-1", assignment="a-1") -> dict:
    return {"verb": "query", "run": run, "assignment": assignment}


QUERY_ONLY = ("outcome", "evidence", "mark", "lock", "holder")


EFFECT_ONLY = ("effect", "acting")


def stated(answer: dict) -> dict:
    """A reply without what `cancel` and `stop` add (test_dist_launcher_effects.py)."""
    return {name: value for name, value in answer.items() if name not in EFFECT_ONLY}


def plain(answer: dict) -> dict:
    """`stated`, without what `query` adds (test_dist_launcher_evidence.py)."""
    return {name: value for name, value in stated(answer).items() if name not in QUERY_ONLY}


def reply(state: str, reason: str | None = None) -> dict:
    return {"ok": True, "state": state, "reason": reason}


def refused(reason: str) -> dict:
    return {"ok": False, "reason": reason}


# ---- the lock and the records ---------------------------------------------------------------------


def test_a_second_launcher_of_the_run_root_is_refused(root) -> None:
    first = open_launcher(root)
    with pytest.raises(LauncherRefused) as refusal:
        open_launcher(root)
    assert refusal.value.reason == "launcher_locked"
    first.close()
    open_launcher(root).close()


def test_each_assignment_has_one_durable_state_that_survives_a_restart(root) -> None:
    launcher = open_launcher(root)
    assert plain(launcher.handle(query())) == reply("none")
    assert launcher.handle(start()) == reply("starting")
    assert stated(launcher.handle(end(run="run-2", assignment="a-2"))) == reply("cancelled")
    launcher.close()

    again = open_launcher(root)
    # no engine holds the run's lock or left an exit record: the restart settled the `starting`
    assert plain(again.handle(query())) == reply("ambiguous", "no_exit_record")
    assert plain(again.handle(query(run="run-2", assignment="a-2"))) == reply("cancelled")
    assert plain(again.handle(query(run="run-3", assignment="a-3"))) == reply("none")
    assert len(list((root / ".launcher" / "state").iterdir())) == 2


@pytest.mark.parametrize("content", [b"", b"{", b'{"state":"cancelled"}', b"other", b"unconfirmed"])
def test_an_unreadable_state_is_reported_and_never_written_over(root, content: bytes) -> None:
    spawns = Spawns(root)
    launcher = open_launcher(root, spawn=spawns)
    if content == b"other":  # a sound record of another assignment
        content = codec.canonical_dumps(
            {"assignment": "a-9", "run": "run-1", "epoch": 1, "state": "cancelled", "reason": None,
             "confirmed": True, "outcome": None, "evidence": None, "mark": None}
        )
    if content == b"unconfirmed":  # only a never-started decision is ever written unconfirmed
        content = codec.canonical_dumps(
            {"assignment": "a-1", "run": "run-1", "epoch": 1, "state": "starting", "reason": None,
             "confirmed": False, "outcome": None, "evidence": None, "mark": None}
        )
    Path(state_path(root, "a-1")).write_bytes(content)

    for request in (query(), start(), end("cancel"), end("stop")):
        assert plain(launcher.handle(request)) == reply("unreadable")

    assert Path(state_path(root, "a-1")).read_bytes() == content
    assert spawns.argvs == []


@pytest.mark.parametrize(
    "request_, reason",
    [
        (start(run=""), "bad_run"),
        (start(run=".launcher"), "bad_run"),
        (start(run=".."), "bad_run"),
        (start(run="a/b"), "bad_run"),
        (start(run="x" * 256), "bad_run"),
        (start(epoch=0), "bad_request"),
        ({"verb": "kill", "run": "run-1", "assignment": "a-1"}, "bad_request"),
        ({**query(), "extra": 1}, "bad_request"),
        (b"not json\n", "bad_request"),
        (b"[1]\n", "bad_request"),
    ],
)
def test_a_request_that_is_no_request_changes_nothing(root, request_, reason: str) -> None:
    launcher = open_launcher(root)
    assert launcher.handle(request_) == refused(reason)
    assert reason in REFUSAL_REASONS
    assert list((root / ".launcher" / "state").iterdir()) == []
    assert sorted(p.name for p in root.iterdir()) == [".format.json", ".installation", ".launcher", ".launcher.lock"]
    assert (root / ".format.json").read_bytes() == b'{"format":3}'


@pytest.mark.parametrize(
    "other", [start(run="run-2"), start(epoch=2), end(run="run-2"), end(epoch=2), query(run="run-2")]
)
def test_an_assignment_id_stays_with_its_run_and_epoch(root, other: dict) -> None:
    spawns = Spawns(root)
    launcher = open_launcher(root, spawn=spawns)
    assert launcher.handle(start()) == reply("starting")

    assert launcher.handle(other) == refused("assignment_mismatch")
    assert len(spawns.argvs) == 1 and plain(launcher.handle(query())) == reply("starting")


@pytest.mark.parametrize("marker", [None, b"{", b'{"other":"x"}'])
def test_without_a_marker_nothing_starts(tmp_path, marker: bytes | None) -> None:
    root = tmp_path / "runs"
    root.mkdir()
    if marker is not None:
        (root / ".installation").write_bytes(marker)
    spawns = Spawns(root)
    launcher = open_launcher(root, spawn=spawns)

    assert launcher.handle(start()) == refused("marker_missing")

    assert spawns.argvs == [] and plain(launcher.handle(query())) == reply("none")


# ---- start ----------------------------------------------------------------------------------------


def test_starting_is_written_before_the_spawn_and_the_lock_is_the_engines(root) -> None:
    spawns = Spawns(root)
    launcher = open_launcher(root, spawn=spawns)

    assert launcher.handle(start(epoch=3)) == reply("starting")

    assert spawns.seen == [("starting", LockState.FREE)]
    command, argument = spawns.argvs[0][:-1], spawns.argvs[0][-1]
    assert command == ["engine", "-x"]
    assert engine_records.read_launch_argument(argument) == {
        "run_dir": str(root / "run-1"), "assignment": "a-1", "epoch": 3, "marker": "install-1",
        "payload": PAYLOAD,
    }


def test_start_at_starting_never_spawns_twice(root) -> None:
    spawns = Spawns(root)
    launcher = open_launcher(root, spawn=spawns)
    for _ in range(3):
        assert launcher.handle(start()) == reply("starting")
    launcher.close()
    again = open_launcher(root, spawn=spawns)
    assert again.handle(start()) == reply("ambiguous", "no_exit_record")
    assert len(spawns.argvs) == 1


@pytest.mark.parametrize(
    "payload",
    ["", "x", "[1]", "1", '{"events":1.5}', '{"events":1,"events":2}', '{"a":"%s"}' % ("x" * MAX_ARGUMENT_BYTES)],
    ids=["empty", "word", "array", "number", "float", "duplicate", "too-long"],
)
def test_a_payload_no_engine_can_be_handed_is_refused(root, payload: str) -> None:
    spawns = Spawns(root)
    launcher = open_launcher(root, spawn=spawns)

    assert launcher.handle(start(payload=payload)) == reply("refused", "invalid_payload")
    assert launcher.handle(start()) == reply("refused", "invalid_payload")
    assert stated(launcher.handle(end())) == reply("refused", "invalid_payload")

    assert spawns.argvs == [] and read_lock(root / "run-1") is LockState.FREE


def test_a_spawn_that_fails_is_ambiguous(root) -> None:
    def fail(argv):
        raise FileNotFoundError(argv[0])

    launcher = open_launcher(root, spawn=fail)
    assert launcher.handle(start()) == reply("ambiguous", "spawn_failed")
    assert launcher.handle(start()) == reply("ambiguous", "spawn_failed")


# ---- never-started decisions ----------------------------------------------------------------------


@pytest.mark.parametrize("request_", [start(), start(payload="x"), end("cancel"), end("stop")],
                         ids=["start", "invalid", "cancel", "stop"])
def test_a_lock_another_holds_is_ambiguous_for_good(root, request_: dict) -> None:
    spawns = Spawns(root)
    launcher = open_launcher(root, spawn=spawns)
    holder = try_lock(root / "run-1")

    assert stated(launcher.handle(request_)) == reply("ambiguous", "lock_held")
    holder.release()

    for later in (start(), end("cancel"), end("stop"), query()):
        assert plain(launcher.handle(later)) == reply("ambiguous", "lock_held")
    assert spawns.argvs == []


@pytest.mark.parametrize("verb", ["cancel", "stop"])
def test_an_end_before_any_start_cancels_and_nothing_ever_spawns(root, verb: str) -> None:
    spawns = Spawns(root)
    launcher = open_launcher(root, spawn=spawns)

    assert stated(launcher.handle(end(verb))) == reply("cancelled")

    assert read_lock(root / "run-1") is LockState.FREE
    for later in (start(), end("cancel", command="c-2"), end("stop"), query()):
        assert plain(launcher.handle(later)) == reply("cancelled")
    assert spawns.argvs == []


@pytest.mark.parametrize("verb", ["cancel", "stop"])
def test_an_end_at_starting_is_not_acted_on(root, verb: str) -> None:
    launcher = open_launcher(root)
    assert launcher.handle(start()) == reply("starting")
    before = Path(state_path(root, "a-1")).read_bytes()

    assert stated(launcher.handle(end(verb))) == reply("starting")

    assert Path(state_path(root, "a-1")).read_bytes() == before


# ---- the durable write of a state -----------------------------------------------------------------


class Died(BaseException):
    """The launcher process ends here; nothing in it handles this."""


def written(path: str) -> str:
    """The state a record file holds, told apart while it is not confirmed."""
    record = json.loads(Path(path).read_bytes())
    return record["state"] if record["confirmed"] else f"unconfirmed {record['state']}"


class Disk:
    """What reaches the kernel for the state records, in order, and the run's lock after each step.

    It watches the real `os` calls, so a sync or a rename left out anywhere above them is missing.
    """

    def __init__(self, root: Path, monkeypatch) -> None:
        self.states = os.path.dirname(state_path(root, "a-1"))
        self.run_dir = root / "run-1"
        self.steps: list[tuple[str, str | None, LockState]] = []
        self.synced: list[tuple[str, list[str]]] = []  # each directory synced, and its entries then
        self.failing: str | None = None  # the step that fails instead of happening
        self.passes = 0  # how often that step still happens before it starts to fail
        self.dying: str | None = None  # the step at which the launcher's process ends
        self.kept = False  # whether a file that is to be unlinked stays, the unlink failing
        self._fsync, self._rename, self._unlink = os.fsync, os.rename, os.unlink
        monkeypatch.setattr(os, "fsync", self.fsync)
        monkeypatch.setattr(os, "rename", self.rename)
        monkeypatch.setattr(os, "unlink", self.unlink)

    def note(self, step: str, state: str | None = None) -> None:
        self.steps.append((step, state, read_lock(self.run_dir)))

    def _fail(self, step: str) -> None:
        if step not in (self.failing, self.dying):
            return
        if self.passes:
            self.passes -= 1
        elif step == self.dying:
            raise Died(step)
        else:
            raise OSError(errno.EIO, step)

    def fsync(self, fd: int) -> None:
        path = os.readlink(f"/proc/self/fd/{fd}")
        if path == self.states:
            self._fail("sync directory")
            self._fsync(fd)
            self.note("sync directory")
        elif os.path.dirname(path) == self.states:
            self._fail("sync record")
            state = written(path)  # whole when it is synced
            self._fsync(fd)
            self.note("sync record", state)
        else:
            self._fsync(fd)
        if os.path.isdir(path):
            self.synced.append((path, os.listdir(path)))

    def unlink(self, path: str, **kwargs) -> None:
        if self.kept:
            raise OSError(errno.EROFS, "unlink")
        self._unlink(path, **kwargs)

    def rename(self, source: str, target: str) -> None:
        self._rename(source, target)
        if target == state_path(self.run_dir.parent, "a-1"):
            self.note("rename", written(target))


def durable_write(state: str, lock: LockState) -> list[tuple[str, str | None, LockState]]:
    return [("sync record", state, lock), ("rename", state, lock), ("sync directory", None, lock)]


def writes(state: str, lock: LockState) -> list[tuple[str, str | None, LockState]]:
    """Every write of a state: a never-started decision is first written unconfirmed."""
    first = durable_write(f"unconfirmed {state}", lock) if state in ("cancelled", "refused") else []
    return [*first, *durable_write(state, lock)]


@pytest.mark.parametrize(
    "request_, state",
    [(end("cancel"), "cancelled"), (end("stop"), "cancelled"), (start(payload="x"), "refused")],
    ids=["cancel", "stop", "invalid"],
)
def test_a_never_started_decision_holds_the_run_lock_until_it_is_durable(
    root, monkeypatch, request_: dict, state: str
) -> None:
    launcher = open_launcher(root)
    disk = Disk(root, monkeypatch)

    assert launcher.handle(request_)["state"] == state

    # every sync happens, and the lock is still held when the last of them has returned
    assert disk.steps == writes(state, LockState.HELD)
    assert read_lock(root / "run-1") is LockState.FREE


def test_starting_is_durable_before_the_lock_is_released_and_the_engine_spawned(root, monkeypatch) -> None:
    disk = Disk(root, monkeypatch)
    launcher = open_launcher(root, spawn=lambda argv: disk.note("spawn") or Child())
    disk.steps.clear()

    assert launcher.handle(start()) == reply("starting")

    assert disk.steps == [*durable_write("starting", LockState.HELD), ("spawn", None, LockState.FREE)]


@pytest.mark.parametrize("request_", [start(), end("cancel"), end("stop")], ids=["start", "cancel", "stop"])
def test_ambiguous_is_durable_when_it_is_answered(root, monkeypatch, request_: dict) -> None:
    launcher = open_launcher(root)
    with try_lock(root / "run-1"):
        disk = Disk(root, monkeypatch)
        assert stated(launcher.handle(request_)) == reply("ambiguous", "lock_held")
        assert disk.steps == durable_write("ambiguous", LockState.HELD)


@pytest.mark.parametrize("kept", [False, True], ids=["taken-back", "left-in-place"])
@pytest.mark.parametrize("step", ["sync record", "sync directory"])
@pytest.mark.parametrize(
    "request_, state, lock",
    [
        (start(), "starting", LockState.FREE),
        (start(payload="x"), "refused", LockState.FREE),
        (end("cancel"), "cancelled", LockState.FREE),
        (end("stop"), "cancelled", LockState.FREE),
        (start(), "ambiguous", LockState.HELD),
        (end("cancel"), "ambiguous", LockState.HELD),
    ],
    ids=["start", "invalid", "cancel", "stop", "start-held", "cancel-held"],
)
def test_a_state_that_could_not_be_synced_is_never_answered(
    root, monkeypatch, request_: dict, state: str, lock: LockState, step: str, kept: bool
) -> None:
    spawns = Spawns(root)
    launcher = open_launcher(root, spawn=spawns)
    holder = try_lock(root / "run-1") if lock is LockState.HELD else None
    disk = Disk(root, monkeypatch)
    disk.failing, disk.kept = step, kept

    # while the disk fails, no retry and no query finds the state the first request left behind
    for _ in range(2):
        assert launcher.handle(request_) == refused("io_error")
        assert plain(launcher.handle(query())) == reply("none")
        assert spawns.argvs == [] and read_lock(root / "run-1") is lock

    # once it works, the retry decides again and answers with a record it made durable itself
    disk.failing = None
    disk.steps.clear()
    assert launcher.handle(request_)["state"] == state
    assert disk.steps == writes(state, LockState.HELD)
    assert launcher.handle(query())["state"] == state
    assert len(spawns.argvs) == (state == "starting")
    if holder is not None:
        holder.release()


def test_another_request_decides_after_a_state_that_could_not_be_synced(root, monkeypatch) -> None:
    spawns = Spawns(root)
    launcher = open_launcher(root, spawn=spawns)
    disk = Disk(root, monkeypatch)
    disk.failing, disk.kept = "sync directory", True
    assert launcher.handle(start()) == refused("io_error")

    disk.failing = None
    assert stated(launcher.handle(end())) == reply("cancelled")
    assert launcher.handle(start()) == reply("cancelled")
    launcher.close()
    assert open_launcher(root, spawn=spawns).handle(start()) == reply("cancelled")
    assert spawns.argvs == []


@pytest.mark.parametrize("kept", [False, True], ids=["taken-back", "left-in-place"])
@pytest.mark.parametrize(
    "request_, passes, left",
    [
        (end("cancel"), 0, "none"),  # the unconfirmed write failed: no decision
        (start(payload="x"), 0, "none"),
        (end("cancel"), 1, "cancelled"),  # the confirming one did, after a durable unconfirmed one
        (start(payload="x"), 1, "refused"),
        (start(), 0, "starting"),
    ],
    ids=["cancel", "invalid", "cancel-confirming", "invalid-confirming", "start"],
)
def test_a_later_launcher_answers_only_with_a_record_it_synced(
    root, monkeypatch, request_: dict, passes: int, left: str, kept: bool
) -> None:
    launcher = open_launcher(root)
    disk = Disk(root, monkeypatch)
    disk.failing, disk.passes, disk.kept = "sync directory", passes, kept
    assert launcher.handle(request_) == refused("io_error")
    launcher.close()

    with pytest.raises(OSError):
        open_launcher(root)
    assert disk.steps[-1][0] == "rename"  # the last record's directory was never synced

    disk.failing = None  # and the failed open left the run root to be taken
    if kept and left in ("cancelled", "refused"):
        expected = left
    elif request_["verb"] == "cancel" or (kept and left == "starting"):
        expected = "ambiguous"  # the launcher's start settles it, and the lock is held
    else:
        expected = "none"
    with try_lock(root / "run-1"):
        assert open_launcher(root).handle(query())["state"] == expected
    assert disk.steps[-1][0] == "sync directory"


@pytest.mark.parametrize(
    "request_, state",
    [(end("cancel"), "cancelled"), (start(payload="x"), "refused")],
    ids=["cancel", "invalid"],
)
@pytest.mark.parametrize(
    "how, step, passes",
    [
        ("dying", "sync directory", 0),  # the unconfirmed record renamed, never synced
        ("dying", "sync record", 1),  # it is durable, the confirming write never happened
        ("failing", "sync record", 1),  # the same, the confirming write failing and no rollback
    ],
    ids=["died-unsynced", "died-unconfirmed", "confirm-failed"],
)
@pytest.mark.parametrize("held", [False, True], ids=["lock-free", "lock-held"])
def test_an_unconfirmed_decision_is_decided_again_under_the_lock(
    root, monkeypatch, request_: dict, state: str, how: str, step: str, passes: int, held: bool
) -> None:
    spawns = Spawns(root)
    launcher = open_launcher(root, spawn=spawns)
    disk = Disk(root, monkeypatch)
    setattr(disk, how, step)
    disk.passes, disk.kept = passes, True
    if how == "dying":
        with pytest.raises(Died):
            launcher.handle(request_)
    else:
        assert launcher.handle(request_) == refused("io_error")
    launcher.close()
    assert written(state_path(root, "a-1")) == f"unconfirmed {state}"

    disk.failing = disk.dying = None
    holder = try_lock(root / "run-1") if held else None
    again = open_launcher(root, spawn=spawns)
    disk.steps.clear()
    begun = request_["verb"] == "cancel"  # its `begin` stands: the launcher's start decides
    decided = (("ambiguous", "lock_held") if held else (state,)) if begun else ("none",)
    assert plain(again.handle(query())) == reply(*decided)
    assert disk.steps == []  # the query decides nothing

    if holder is not None:
        assert stated(again.handle(request_)) == reply("ambiguous", "lock_held")
        holder.release()
        assert stated(again.handle(request_)) == reply("ambiguous", "lock_held")
    else:
        assert again.handle(request_)["state"] == state
        assert disk.steps == ([] if begun else writes(state, LockState.HELD))
    assert spawns.argvs == []


def test_a_failed_spawn_whose_record_could_not_be_synced_stays_starting(root, monkeypatch) -> None:
    disk = Disk(root, monkeypatch)
    calls = []

    def fail(argv):
        calls.append(argv)
        disk.failing = "sync directory"
        raise FileNotFoundError(argv[0])

    launcher = open_launcher(root, spawn=fail)
    assert launcher.handle(start()) == refused("io_error")
    assert plain(launcher.handle(query())) == launcher.handle(start()) == reply("starting")

    disk.failing = None
    launcher.close()
    assert open_launcher(root, spawn=fail).handle(start()) == reply("ambiguous", "no_exit_record")
    assert len(calls) == 1


def test_the_directories_of_the_records_are_durable_once_the_launcher_is_open(root, monkeypatch) -> None:
    disk = Disk(root, monkeypatch)
    open_launcher(root)
    synced = dict(disk.synced)
    for directory in (root / ".launcher" / "state", root / ".launcher" / "effects", root / ".launcher", root):
        assert directory.name in synced[str(directory.parent)]


# ---- the configuration, the socket and the process ------------------------------------------------


def write_config(directory: Path, **overrides) -> str:
    config = {
        "socket": str(directory / "s"),
        "run_root": str(directory / "runs"),
        "engine_command": ENGINE,
        "launch_timeout": 30,
        **overrides,
    }
    path = directory / "launcher.json"
    path.write_text(json.dumps(config))
    return str(path)


@pytest.mark.parametrize(
    "overrides",
    [
        {"socket": "s"},
        {"run_root": "runs"},
        {"engine_command": []},
        {"engine_command": "engine"},
        {"launch_timeout": 0},
        {"launch_timeout": 1.5},
        {"extra": 1},
    ],
)
def test_a_configuration_that_cannot_be_used_is_refused(tmp_path, overrides: dict) -> None:
    with pytest.raises(BadConfig):
        load_config(write_config(tmp_path, **overrides))


@pytest.fixture
def short_dir():
    """A directory whose path leaves room for a Unix socket's."""
    with tempfile.TemporaryDirectory(prefix="dl-") as directory:
        yield Path(directory)


async def ask(path: Path, *requests: dict) -> list[dict]:
    reader, writer = await asyncio.open_unix_connection(str(path))
    try:
        writer.write(b"".join(launcher_wire.line_of(r) for r in requests))
        await writer.drain()
        return [
            plain(launcher_wire.message_of(await asyncio.wait_for(reader.readline(), wait_bound()))) for _ in requests
        ]
    finally:
        writer.close()


async def test_the_socket_serves_idempotent_requests(short_dir) -> None:
    root = short_dir / "runs"
    provision(root)
    spawns = Spawns(root)
    launcher = open_launcher(root, spawn=spawns)
    server = await serve(launcher, str(short_dir / "s"))
    try:
        assert stat.S_IMODE(os.stat(short_dir / "s").st_mode) == 0o600
        first, second = await asyncio.gather(
            ask(short_dir / "s", start(), start(), query()), ask(short_dir / "s", start())
        )
        assert first == [reply("starting")] * 3 and second == [reply("starting")]
        assert len(spawns.argvs) == 1
        other = {"run": "run-2", "assignment": "a-2"}
        assert await ask(short_dir / "s", end("stop", **other), end("cancel", **other), query(**other)) == [
            reply("cancelled")
        ] * 3
        # a line cut off at the end of a connection is no request
        reader, writer = await asyncio.open_unix_connection(str(short_dir / "s"))
        writer.write(launcher_wire.line_of(start(run="run-3", assignment="a-3"))[:-1])
        writer.write_eof()
        assert await asyncio.wait_for(reader.read(), wait_bound()) == b""
        writer.close()
        assert await ask(short_dir / "s", query(run="run-3", assignment="a-3")) == [reply("none")]
    finally:
        server.close()
        launcher.close()


async def test_the_socket_answers_a_payload_of_any_size(short_dir) -> None:
    """One no engine can be started with is refused with evidence, however long: never cut off."""
    root = short_dir / "runs"
    provision(root)
    spawns = Spawns(root)
    launcher = open_launcher(root, spawn=spawns)
    server = await serve(launcher, str(short_dir / "s"))
    try:
        payload = '{"a":"%s"}' % ("x" * (5 << 20))
        assert await ask(short_dir / "s", start(payload=payload), query()) == [
            reply("refused", "invalid_payload")
        ] * 2
        assert spawns.argvs == []
    finally:
        server.close()
        launcher.close()


@pytest.mark.parametrize(
    "request_, state",
    [(end("cancel"), "cancelled"), (end("stop"), "cancelled"), (start(payload="x"), "refused")],
    ids=["cancel", "stop", "invalid"],
)
async def test_the_socket_after_a_restart_promotes_no_decision_that_was_never_synced(
    short_dir, monkeypatch, request_: dict, state: str
) -> None:
    root, path = short_dir / "runs", short_dir / "s"
    provision(root)
    spawns = Spawns(root)
    launcher = open_launcher(root, spawn=spawns)
    server = await serve(launcher, str(path))
    # the control: states committed before the disk fails
    committed = {
        "cancelled": {"run": "run-2", "assignment": "a-2"},
        "refused": {"run": "run-3", "assignment": "a-3"},
        "starting": {"run": "run-4", "assignment": "a-4"},
    }
    try:
        answers = await ask(
            path,
            end(**committed["cancelled"]),
            start(payload="x", **committed["refused"]),
            start(**committed["starting"]),
        )
        assert [a["state"] for a in answers] == list(committed)

        disk = Disk(root, monkeypatch)
        disk.failing, disk.kept = "sync directory", True  # the write, and its rollback
        assert await ask(path, request_, query(), request_) == [
            refused("io_error"), reply("none"), refused("io_error")
        ]
        assert written(state_path(root, "a-1")) == f"unconfirmed {state}"  # left in place
    finally:
        server.close()
        launcher.close()

    disk.failing, disk.kept = None, False
    holders = [try_lock(root / run) for run in ("run-1", "run-2", "run-3", "run-4")]
    launcher = open_launcher(root, spawn=spawns)
    server = await serve(launcher, str(path))
    try:
        queries = [query(**about) for about in committed.values()]
        # the decisions stand; the `starting` is settled by the restart, its run's lock being held
        assert [a["state"] for a in await ask(path, *queries)] == ["cancelled", "refused", "ambiguous"]
        # a `cancel` or `stop` left its `begin`, which the restart finished against the held lock
        left = reply("none") if request_["verb"] == "start" else reply("ambiguous", "lock_held")
        assert await ask(path, query(), request_, query()) == [
            left, reply("ambiguous", "lock_held"), reply("ambiguous", "lock_held")
        ]
        for holder in holders:
            holder.release()
        assert await ask(path, request_) == [reply("ambiguous", "lock_held")]
        assert len(spawns.argvs) == 1  # the control's
    finally:
        server.close()
        launcher.close()


def spawn_launcher(config: str, log: Path) -> subprocess.Popen:
    with open(log, "wb") as stderr:
        return subprocess.Popen([*LAUNCHER, config], stderr=stderr)


def listening(path: Path, process: subprocess.Popen) -> bool | None:
    assert process.poll() is None, "the launcher ended"
    with socket.socket(socket.AF_UNIX) as client:
        try:
            client.connect(str(path))
        except (FileNotFoundError, ConnectionRefusedError):
            return None
    return True


async def test_the_launcher_process_starts_an_engine_and_refuses_a_second(short_dir) -> None:
    provision(short_dir / "runs")
    config = write_config(short_dir)
    launcher = spawn_launcher(config, short_dir / "first.log")
    try:
        wait_for_event(lambda: listening(short_dir / "s", launcher), what="the launcher to listen")

        second = await asyncio.to_thread(
            subprocess.run, [*LAUNCHER, config], capture_output=True, timeout=wait_bound()
        )
        assert second.returncode != 0 and b"launcher_locked" in second.stderr

        assert await ask(short_dir / "s", start()) == [reply("starting")]
        run_dir = short_dir / "runs" / "run-1"
        wait_for_event(
            lambda: any(r["record"] == "exit" for r in read_oracle(run_dir)) or None,
            what="the engine to exit",
        )
        assert [r["record"] for r in read_oracle(run_dir)] == ["start", "lock", "event", "event", "exit"]
    finally:
        launcher.kill()
        launcher.wait(wait_bound())


def test_the_launcher_process_refuses_a_bad_configuration(tmp_path) -> None:
    done = subprocess.run(
        [*LAUNCHER, write_config(tmp_path, engine_command=[])], capture_output=True, timeout=wait_bound()
    )
    assert done.returncode != 0 and b"bad config" in done.stderr
    assert not (tmp_path / "runs").exists()
