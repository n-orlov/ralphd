"""What the launcher sees become of an engine (PRD P.5): ``live``, ``exited`` and ``ambiguous``.

The launcher runs in process on a real temporary run root. In most tests its spawn gives a stand-in
process, which lends the engine a real pid and start time and holds its lock with it, and the test
drives a `FakeEngine` of that pid in process. The last tests start the fake engine as the launcher's real child.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pytest

from ralphd.dist.launcher import launcher as launcher_module
from ralphd.dist.launcher.launcher import (
    POLL_SECONDS,
    Launcher,
    effect_path,
    spawn_engine,
    state_path,
)
from ralphd.dist.launcher.server import serve_forever
from ralphd.dist.lock import LockState, process_holds_lock, read_lock, try_lock
from ralphd.dist.protocol import engine_records, seam
from ralphd.dist.protocol.durable import Filesystem, write_record
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.engine import FakeEngine
from ralphd.testing.distfake.fs import StandInLock
from tests.event_wait import wait_bound, wait_for_event, wait_for_event_async

pytestmark = pytest.mark.component

TIMEOUT = 10
MARKER = "install-1"
RELEASED = '{"events":2,"hold_at":1}'
NOTHING = {"outcome": None, "evidence": None, "mark": None}
FREE = {"lock": "free", "holder": None}


def stand_in(*descriptors: int) -> subprocess.Popen:
    """A process that runs, with those descriptors its own too, until it is ended."""
    return subprocess.Popen(
        ["cat"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, pass_fds=descriptors
    )


def end_process(process: subprocess.Popen) -> None:
    process.kill()
    process.wait(wait_bound())
    if process.stdin is not None:
        process.stdin.close()


class Spawned:
    """What the launcher's spawn returns: a real pid, and the status the test ends it with."""

    def __init__(self, argv, clock) -> None:
        self.argv = list(argv)
        self.status: int | None = None
        launch = engine_records.read_launch_argument(argv[-1])
        self.run_dir = Path(launch.pop("run_dir"))
        self.lock = StandInLock(self.run_dir)
        self.process = stand_in(self.lock.fd)
        self.pid = self.process.pid
        self.engine = FakeEngine(
            self.run_dir, clock=clock, fs=self.lock, pid=self.pid, argv=self.argv, **launch
        )

    def poll(self) -> int | None:
        return self.status

    def end(self, status: int) -> None:
        end_process(self.process)
        self.status = status

    def run(self) -> None:
        """The engine's whole run, to its exit record; the process still runs."""
        if not self.engine.done and self.engine._source is None:
            assert self.engine.start()
        self.engine.release()
        while not self.engine.done:
            self.engine.step()

    def die(self, status: int = -signal.SIGKILL) -> None:
        """Engine and process end with no exit record."""
        self.engine.kill()
        self.end(status)


class Node:
    """One run root, its clock and every process its launchers were given."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.run_dir = root / "run-1"
        self.clock = FakeClock()
        self.spawned: list[Spawned] = []
        self.launchers: list[Launcher] = []
        write_record(engine_records.run_root_marker_path(root), {"identity": MARKER})

    def spawn(self, argv) -> Spawned:
        self.spawned.append(Spawned(argv, self.clock))
        return self.spawned[-1]

    def open(self, **kwargs) -> Launcher:
        """A launcher of the run root, the one before it closed."""
        if self.launchers:
            self.launchers[-1].close()
        kwargs.setdefault("spawn", self.spawn)
        kwargs.setdefault("engine_command", ["engine"])
        launcher = Launcher(run_root=self.root, launch_timeout=TIMEOUT, clock=self.clock, **kwargs)
        launcher.open()
        self.launchers.append(launcher)
        return launcher

    def start(self, payload: str = RELEASED) -> tuple[Launcher, Spawned]:
        launcher = self.open()
        answer = launcher.handle(
            {"verb": "start", "run": "run-1", "assignment": "a-1", "epoch": 1, "payload": payload}
        )
        assert answer == {"ok": True, "state": "starting", "reason": None}
        return launcher, self.spawned[-1]

    def live(self, payload: str = RELEASED) -> tuple[Launcher, Spawned]:
        launcher, child = self.start(payload)
        assert child.engine.start()
        assert ask(launcher)["state"] == "live"
        return launcher, child

    def record(self) -> dict:
        return json.loads(Path(state_path(self.root, "a-1")).read_bytes())

    def identity(self) -> dict:
        return json.loads(Path(engine_records.identity_path(self.run_dir)).read_bytes())

    def close(self) -> None:
        for launcher in self.launchers:
            launcher.close()
        for child in self.spawned:
            child.engine.kill()
            end_process(child.process)
            child.lock.discard()


@pytest.fixture
def node(tmp_path):
    seam.reset_hits()
    (tmp_path / "runs").mkdir()
    node = Node(tmp_path / "runs")
    yield node
    node.close()


def ask(launcher: Launcher) -> dict:
    return launcher.handle({"verb": "query", "run": "run-1", "assignment": "a-1"})


def about(answer: dict) -> tuple:
    return answer["state"], answer["reason"]


def held(assignment: str = "a-1", epoch: int = 1, marker: str = MARKER) -> dict:
    return {"lock": "held", "holder": {"assignment": assignment, "epoch": epoch, "marker": marker}}


def exited(outcome: str, evidence: str, mark: dict | None, **lock) -> dict:
    return {
        "ok": True, "state": "exited", "reason": None, "outcome": outcome, "evidence": evidence,
        "mark": mark, **lock,
    }


def ambiguous(reason: str, **lock) -> dict:
    return {"ok": True, "state": "ambiguous", "reason": reason, **NOTHING, **(lock or FREE)}


def write_identity(node: Node, child: Spawned, **changes) -> None:
    identity = {
        "pid": child.pid,
        "start_time": engine_records.proc_start_time(child.pid),
        "argv": child.argv,
        "assignment": "a-1",
        "epoch": 1,
        "marker": MARKER,
        "exit": None,
        **changes,
    }
    node.run_dir.mkdir(exist_ok=True)
    write_record(engine_records.identity_path(node.run_dir), identity)


def write_effect(node: Node, effect: str, assignment: str = "a-1", command: str = "c-1") -> None:
    path = Path(effect_path(node.root, assignment, command))
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"assignment": assignment, "run": "run-1", "epoch": 1, "command": command}
    write_record(path, {**record, "effect": effect, "acting": None})


# ---- live -----------------------------------------------------------------------------------------


def test_live_is_written_when_the_identity_record_matches_the_spawn(node) -> None:
    launcher, child = node.start()
    assert ask(launcher) == {"ok": True, "state": "starting", "reason": None, **NOTHING, **FREE}

    assert child.engine.start()
    launcher.poll()

    assert node.record()["state"] == "live"  # durable with no request
    assert ask(launcher) == {"ok": True, "state": "live", "reason": None, **NOTHING, **held()}


@pytest.mark.parametrize(
    "changes",
    [
        {"pid": 1},
        {"start_time": 1},
        {"assignment": "a-9"},
        {"epoch": 2},
        {"marker": "install-9"},
        {"argv": ["engine"]},
        {"argv": []},
    ],
    ids=["pid", "start-time", "assignment", "epoch", "marker", "argument", "no-argv"],
)
def test_an_identity_record_of_anything_else_never_makes_it_live(node, changes: dict) -> None:
    launcher, child = node.start()
    write_identity(node, child, **changes)

    assert about(ask(launcher)) == ("starting", None)
    node.clock.advance(TIMEOUT)
    assert about(ask(launcher)) == ("ambiguous", "launch_timeout")

    write_identity(node, child)  # too late: never resolved here
    assert about(ask(launcher)) == ("ambiguous", "launch_timeout")


def test_an_unreadable_identity_record_is_no_match(node) -> None:
    launcher, _ = node.start()
    node.run_dir.mkdir(exist_ok=True)
    Path(engine_records.identity_path(node.run_dir)).write_bytes(b"{")

    assert about(ask(launcher)) == ("starting", None)
    node.clock.advance(TIMEOUT)
    assert about(ask(launcher)) == ("ambiguous", "launch_timeout")


def test_no_match_within_the_launch_timeout_is_ambiguous_and_nothing_is_killed(node) -> None:
    launcher, child = node.start()

    node.clock.advance(TIMEOUT - 0.001)
    launcher.poll()
    assert node.record()["state"] == "starting"
    node.clock.advance(0.001)
    launcher.poll()

    assert (node.record()["state"], node.record()["reason"]) == ("ambiguous", "launch_timeout")
    assert child.process.poll() is None
    assert child.engine.start(), "the engine still takes its lock and runs"
    assert about(ask(launcher)) == ("ambiguous", "launch_timeout")

    child.run()
    child.end(0)
    launcher.poll()
    assert launcher.children == {}, "the child is reaped"
    assert about(ask(launcher)) == ("ambiguous", "launch_timeout")


@pytest.mark.parametrize("late", [0, 1], ids=["at-the-deadline", "after-it"])
@pytest.mark.parametrize("looks", ["query", "poll"])
def test_an_engine_identified_after_the_launch_timeout_is_ambiguous(node, late: int, looks: str) -> None:
    launcher, child = node.start()

    node.clock.advance(TIMEOUT + late)  # no look since the spawn
    assert child.engine.start()
    if looks == "poll":
        launcher.poll()
        assert (node.record()["state"], node.record()["reason"]) == ("ambiguous", "launch_timeout")

    assert ask(launcher) == ambiguous("launch_timeout", **held())
    assert node.record()["state"] == "ambiguous"
    assert child.process.poll() is None


def test_a_match_just_within_the_launch_timeout_is_live(node) -> None:
    launcher, child = node.start()
    node.clock.advance(TIMEOUT - 0.001)
    assert child.engine.start()

    assert about(ask(launcher)) == ("live", None)
    node.clock.advance(TIMEOUT)
    assert about(ask(launcher)) == ("live", None)


def test_an_identity_written_while_the_timeout_passes_is_too_late(node, monkeypatch) -> None:
    launcher, child = node.start()
    assert child.engine.start()
    read = launcher._identity

    def slow(run_dir):
        node.clock.advance(TIMEOUT)  # the timeout passes during the look
        return read(run_dir)

    monkeypatch.setattr(launcher, "_identity", slow)
    launcher.poll()

    assert (node.record()["state"], node.record()["reason"]) == ("ambiguous", "launch_timeout")


@pytest.mark.parametrize("completed", [True, False], ids=["completed", "killed"])
def test_an_end_first_seen_after_the_launch_timeout_is_ambiguous(node, completed: bool) -> None:
    launcher, child = node.start()
    node.clock.advance(TIMEOUT)
    if completed:
        child.run()
        child.end(0)
    else:
        child.die()

    assert ask(launcher) == ambiguous("launch_timeout")
    assert launcher.children == {}, "the child is reaped"


@pytest.mark.parametrize("ended", [False, True], ids=["match", "completed-end"])
def test_what_was_seen_in_time_and_not_written_is_written_after_the_timeout(
    node, monkeypatch, ended: bool
) -> None:
    launcher, child = node.start()
    if ended:
        child.run()
        child.end(0)
    else:
        assert child.engine.start()

    def fail(self, directory):
        raise OSError(errno.EIO, "sync")

    with monkeypatch.context() as broken:
        broken.setattr(Filesystem, "fsync_dir", fail)
        assert ask(launcher) == {"ok": False, "reason": "io_error"}
    node.clock.advance(TIMEOUT + 1)

    assert about(ask(launcher)) == ("exited" if ended else "live", None)


@pytest.mark.parametrize("status", [0, 1, -signal.SIGKILL])
@pytest.mark.parametrize("identified", [False, True], ids=["no-identity", "no-exit-record"])
def test_a_child_that_ends_before_it_is_matched_is_ambiguous(node, status: int, identified: bool) -> None:
    launcher, child = node.start()
    if identified:  # written, but gone before the launcher looked
        assert child.engine.start()
    child.die(status)

    assert ask(launcher) == ambiguous("identity_unmatched")
    assert launcher.children == {} and seam.hits()["unmatched_exit_ambiguous"] == 1


@pytest.mark.parametrize("outcome", engine_records.OUTCOMES)
def test_a_completed_run_that_ends_before_it_is_matched_is_exited(node, outcome: str) -> None:
    launcher, child = node.start(json.dumps({"events": 2, "outcome": outcome}))
    child.run()
    child.end(0)

    mark = node.identity()["exit"]["mark"]
    assert mark["count"] == 2
    assert ask(launcher) == exited(outcome, "child", mark, **FREE)


@pytest.mark.parametrize("lacking", ["status", "lock", "exit-of-this-id"])
def test_a_completed_run_takes_the_status_the_exit_record_and_the_lock(node, lacking: str) -> None:
    launcher, child = node.start()
    child.run()
    holder = None
    if lacking == "lock":
        holder = try_lock(node.run_dir)
    if lacking == "exit-of-this-id":
        identity = node.identity()
        identity["exit"]["assignment"] = "a-9"
        write_record(engine_records.identity_path(node.run_dir), identity)
    child.end(1 if lacking == "status" else 0)

    answer = ask(launcher)

    assert about(answer) == ("ambiguous", "identity_unmatched")
    if holder is not None:
        holder.release()


# ---- a matched child ------------------------------------------------------------------------------


@pytest.mark.parametrize("status", [0, 1, -signal.SIGKILL])
@pytest.mark.parametrize("outcome", engine_records.OUTCOMES)
def test_a_matched_childs_outcome_is_its_exit_records(node, status: int, outcome: str) -> None:
    launcher, child = node.live(json.dumps({"events": 2, "outcome": outcome}))
    write_effect(node, "signalled")  # the exit record wins over it
    child.run()
    assert about(ask(launcher)) == ("live", None), "the process still runs"
    child.end(status)

    mark = node.identity()["exit"]["mark"]
    assert ask(launcher) == exited(outcome, "child", mark, **FREE)
    assert node.record()["evidence"] == "child"
    for verb in ("start", "cancel"):
        request = {"verb": verb, "run": "run-1", "assignment": "a-1", "epoch": 1}
        request.update({"payload": RELEASED} if verb == "start" else {"command": "c-9"})
        answer = launcher.handle(request)
        answer.pop("effect", None), answer.pop("acting", None)
        assert answer == exited(outcome, "child", mark)
    assert len(node.spawned) == 1
    assert about(node.open().handle({"verb": "query", "run": "run-1", "assignment": "a-1"})) == ("exited", None)


@pytest.mark.parametrize("status", [0, 1, -signal.SIGKILL, -signal.SIGTERM])
def test_without_an_exit_record_a_matched_child_failed(node, status: int) -> None:
    launcher, child = node.live()
    child.die(status)

    assert ask(launcher) == exited("failed", "child", None, **FREE)


@pytest.mark.parametrize(
    "effects, status, outcome",
    [
        (["signalled"], -signal.SIGKILL, "aborted"),
        (["signalled"], -signal.SIGTERM, "aborted"),
        (["none", "signalled"], -signal.SIGKILL, "aborted"),
        (["signalled"], 1, "failed"),
        (["begin"], -signal.SIGKILL, "failed"),
        (["uncertain"], -signal.SIGKILL, "failed"),
        (["cancelled"], -signal.SIGKILL, "failed"),
        (["not_acted", "none"], -signal.SIGKILL, "failed"),
    ],
)
def test_only_this_assignments_signalled_effect_makes_a_death_by_signal_aborted(
    node, effects: list, status: int, outcome: str
) -> None:
    launcher, child = node.live()
    write_effect(node, "signalled", assignment="a-2")
    for number, effect in enumerate(effects):
        write_effect(node, effect, command=f"c-{number}")
    child.die(status)

    assert ask(launcher) == exited(outcome, "child", None, **FREE)


@pytest.mark.parametrize("content", [b"{", b"other"])
def test_an_unreadable_effect_record_leaves_a_death_by_signal_unexplained(node, content: bytes) -> None:
    launcher, child = node.live()
    write_effect(node, "signalled", assignment="a-2")
    path = Path(effect_path(node.root, "a-1", "c-1"))
    path.parent.mkdir(parents=True)
    path.write_bytes(Path(effect_path(node.root, "a-2", "c-1")).read_bytes() if content == b"other" else content)
    (path.parent / ".left.tmp").write_bytes(b"{")  # a crashed write's leftover is no record
    child.die()

    assert ask(launcher) == ambiguous("effect_unreadable")


@pytest.mark.parametrize("what", ["lock_held", "identity_unreadable", "identity_replaced"])
def test_a_matched_childs_end_that_cannot_be_read_is_ambiguous(node, what: str) -> None:
    launcher, child = node.live()
    child.run()
    holder = None
    if what == "lock_held":
        holder = try_lock(node.run_dir)
    if what == "identity_unreadable":
        Path(engine_records.identity_path(node.run_dir)).write_bytes(b"{")
    if what == "identity_replaced":
        write_identity(node, child, assignment="a-9")
    child.end(0)

    answer = ask(launcher)

    assert about(answer) == ("ambiguous", what)
    if holder is not None:
        holder.release()
    assert about(ask(launcher)) == ("ambiguous", what)


def test_an_end_that_could_not_be_written_is_written_at_the_next_look(node, monkeypatch) -> None:
    launcher, child = node.live()
    child.run()
    child.end(0)

    def fail(self, directory):
        raise OSError(errno.EIO, "sync")

    with monkeypatch.context() as broken:
        broken.setattr(Filesystem, "fsync_dir", fail)
        launcher.poll()  # left for the next look
        assert ask(launcher) == {"ok": False, "reason": "io_error"}
    assert "a-1" in launcher.children

    launcher.poll()

    assert (node.record()["state"], node.record()["evidence"]) == ("exited", "child")
    assert launcher.children == {}


def test_a_poll_passes_over_a_record_it_cannot_read(node) -> None:
    launcher, _ = node.start()
    Path(state_path(node.root, "a-1")).write_bytes(b"{")

    launcher.poll()

    assert ask(launcher) == {"ok": True, "state": "unreadable", "reason": None, **NOTHING, **FREE}


@pytest.mark.parametrize("lacking", ["outcome", "evidence"])
def test_an_exited_record_without_its_evidence_is_unreadable(node, lacking: str) -> None:
    launcher, child = node.live()
    child.run()
    child.end(0)
    assert about(ask(launcher)) == ("exited", None)
    record = node.record()
    record[lacking] = None
    write_record(state_path(node.root, "a-1"), record)

    assert ask(launcher)["state"] == "unreadable"


# ---- an adopted engine ----------------------------------------------------------------------------


def test_an_adopted_engine_that_holds_its_lock_stays_live(node) -> None:
    _, child = node.live()
    launcher = node.open()

    assert ask(launcher) == {"ok": True, "state": "live", "reason": None, **NOTHING, **held()}

    child.run()  # the lock is free before the process is gone
    assert ask(launcher)["state"] == "exited"


def test_an_adopted_engine_that_runs_on_without_its_lock_is_not_its_holder(node) -> None:
    _, child = node.live()
    launcher = node.open()
    child.run()

    with try_lock(node.run_dir):
        assert ask(launcher) == ambiguous("lock_held", lock="held", holder=None)
    assert child.process.poll() is None


def test_an_adopted_engine_with_its_exit_record_still_holding_the_lock_is_waited_for(node) -> None:
    _, child = node.live()
    child.run()
    holder = child.lock.lock(node.run_dir)  # as it is between its exit record and its release
    launcher = node.open()

    assert about(ask(launcher)) == ("live", None)
    holder.release()
    assert about(ask(launcher)) == ("exited", None)


PF_EXITING = 0x4  # of /proc/<pid>/stat's flags, the seventh field from the state on


def exiting(monkeypatch, pid: int) -> None:
    """From now on `/proc` shows the process as one on its way out does: it says so, and it shows no
    descriptor, while the kernel may still hold the lock taken on one."""
    stat = engine_records._proc_stat

    def leaving(asked: int):
        fields = stat(asked)
        if asked == pid and fields is not None:
            fields[6] = b"%d" % (int(fields[6]) | PF_EXITING)
        return fields

    monkeypatch.setattr(engine_records, "_proc_stat", leaving)
    monkeypatch.setattr(launcher_module, "process_holds_lock", lambda asked, run_dir: False)


def test_an_adopted_engine_on_its_way_out_is_waited_for(node, monkeypatch) -> None:
    """A process that is exiting gives up its descriptors before the kernel releases their locks: the
    lock it still holds is not another's."""
    _, child = node.live()
    launcher = node.open()
    exiting(monkeypatch, child.pid)

    assert ask(launcher) == {"ok": True, "state": "live", "reason": None, **NOTHING, **held()}

    monkeypatch.undo()
    child.die()
    assert ask(launcher) == ambiguous("no_exit_record")


def test_a_process_reads_as_exiting_once_it_is_on_its_way_out() -> None:
    process = stand_in()
    try:
        assert not engine_records.proc_exiting(process.pid)
        process.kill()
        os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)  # ended, not yet reaped
        assert engine_records.proc_exiting(process.pid)
    finally:
        end_process(process)
    assert not engine_records.proc_exiting(process.pid)


@pytest.mark.parametrize("status", [0, -signal.SIGKILL])
def test_an_adopted_engines_end_is_its_exit_record(node, status: int) -> None:
    _, child = node.live()
    launcher = node.open()
    child.run()
    child.end(status)

    mark = node.identity()["exit"]["mark"]
    assert ask(launcher) == exited("succeeded", "record", mark, **FREE)
    assert node.record()["evidence"] == "record"


def test_an_adopted_engine_without_an_exit_record_is_ambiguous(node) -> None:
    _, child = node.live()
    launcher = node.open()
    write_effect(node, "signalled")  # a signal proves nothing about an engine that is no child
    child.die()

    assert ask(launcher) == ambiguous("no_exit_record")


@pytest.mark.parametrize("ran", [True, False], ids=["exit-record", "no-exit-record"])
def test_an_adopted_engine_whose_lock_another_holds_is_ambiguous(node, ran: bool) -> None:
    _, child = node.live()
    launcher = node.open()
    if ran:
        child.run()
    child.die()
    with try_lock(node.run_dir):
        assert ask(launcher) == ambiguous("lock_held", lock="held", holder=None)
    assert ask(launcher) == ambiguous("lock_held")


@pytest.mark.parametrize(
    "changes, holder",
    [
        ({"assignment": "a-9"}, held("a-9")),
        ({"epoch": 2}, held(epoch=2)),
        ({"marker": "install-9"}, held(marker="install-9")),
    ],
    ids=["assignment", "epoch", "other-root"],
)
def test_an_adopted_lock_held_by_another_identified_engine_is_ambiguous(node, changes, holder) -> None:
    _, child = node.live()
    launcher = node.open()
    write_identity(node, child, **changes)

    assert ask(launcher) == ambiguous("lock_held", **holder)


def test_an_identity_of_another_start_time_identifies_no_holder(node) -> None:
    _, child = node.live()
    launcher = node.open()
    write_identity(node, child, start_time=1)  # the pid was recycled

    assert ask(launcher) == ambiguous("lock_held", lock="held", holder=None)


@pytest.mark.parametrize("running", [True, False], ids=["lock-held", "lock-free"])
def test_an_adopted_engines_unreadable_identity_record_is_ambiguous(node, running: bool) -> None:
    _, child = node.live()
    launcher = node.open()
    if not running:
        child.die()
    Path(engine_records.identity_path(node.run_dir)).write_bytes(b"{")

    reason = "lock_held" if running else "identity_unreadable"
    lock = {"lock": "held", "holder": None} if running else FREE
    assert ask(launcher) == ambiguous(reason, **lock)


def test_without_the_marker_no_adopted_engine_is_taken_for_this_roots(node) -> None:
    node.live()
    launcher = node.open()
    Path(engine_records.run_root_marker_path(node.root)).unlink()

    assert ask(launcher) == ambiguous("lock_held", **held())


# ---- the worker-facing query ----------------------------------------------------------------------


def test_a_query_of_an_id_the_launcher_holds_nothing_for_still_reads_the_lock(node) -> None:
    launcher = node.open()
    assert ask(launcher) == {"ok": True, "state": "none", "reason": None, **NOTHING, **FREE}

    with try_lock(node.run_dir):
        assert ask(launcher) == {"ok": True, "state": "none", "reason": None, **NOTHING,
                                 "lock": "held", "holder": None}


def test_a_query_names_the_engine_as_holder_only_while_it_has_the_lock(node) -> None:
    launcher, child = node.live()
    child.run()  # its process, the launcher's child, runs on
    with try_lock(node.run_dir):
        assert ask(launcher) == {"ok": True, "state": "live", "reason": None, **NOTHING,
                                 "lock": "held", "holder": None}


def test_a_lock_the_engine_gives_up_during_the_query_reads_free(node, monkeypatch) -> None:
    launcher, child = node.live()

    def looked(pid: int, run_dir: str) -> bool:
        child.run()
        return process_holds_lock(pid, run_dir)

    monkeypatch.setattr(launcher_module, "process_holds_lock", looked)

    assert ask(launcher) == {"ok": True, "state": "live", "reason": None, **NOTHING, **FREE}


class Watched:
    """The launcher's serialization, saying when a request has to wait for it."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.waiting = threading.Event()

    def __enter__(self) -> None:
        if not self.lock.acquire(blocking=False):
            self.waiting.set()
            self.lock.acquire()

    def __exit__(self, *exc: object) -> None:
        self.lock.release()


class AsksDuringTheDecision(Filesystem):
    """Sends a query from another thread as the first state record is renamed into place."""

    def __init__(self) -> None:
        self.launcher: Launcher | None = None
        self.answers: list[dict] = []
        self.thread: threading.Thread | None = None
        self.lock_then: LockState | None = None

    def rename(self, source: str, target: str) -> None:
        super().rename(source, target)
        if self.launcher is None or target != state_path(self.launcher.run_root, "a-1"):
            return
        launcher, self.launcher = self.launcher, None
        self.lock_then = read_lock(Path(launcher.run_root) / "run-1")
        self.thread = threading.Thread(target=lambda: self.answers.append(ask(launcher)), daemon=True)
        self.thread.start()
        wait_for_event(
            lambda: bool(self.answers) or launcher.serial.waiting.is_set() or None,
            what="the query to be answered or to wait",
        )


def test_the_query_never_reads_the_launchers_own_decision_lock(node) -> None:
    fs = AsksDuringTheDecision()
    launcher = node.open(fs=fs)
    launcher.serial = Watched()
    fs.launcher = launcher

    request = {"verb": "cancel", "run": "run-1", "assignment": "a-1", "epoch": 1, "command": "c-1"}
    assert launcher.handle(request)["state"] == "cancelled"
    fs.thread.join(wait_bound())

    assert fs.lock_then is LockState.HELD  # the query was sent while the decision held the lock
    assert fs.answers == [{"ok": True, "state": "cancelled", "reason": None, **NOTHING, **FREE}]
    assert seam.hits()["launcher_probe_serialized"] > 0


# ---- the server's own look ------------------------------------------------------------------------


async def test_the_server_looks_at_the_children_with_no_request(node) -> None:
    launcher, child = node.start()
    with tempfile.TemporaryDirectory(prefix="dl-") as short_dir:
        server = asyncio.ensure_future(serve_forever(launcher, f"{short_dir}/s"))
        try:
            assert child.engine.start()
            await wait_for_event_async(node.clock.next_deadline, what="the server's look to be armed")
            node.clock.advance(POLL_SECONDS)
            await wait_for_event_async(
                lambda: node.record()["state"] == "live" or None, what="the engine to be matched"
            )
            child.run()
            child.end(0)
            await wait_for_event_async(node.clock.next_deadline, what="the next look to be armed")
            node.clock.advance(POLL_SECONDS)
            await wait_for_event_async(
                lambda: node.record()["state"] == "exited" or None, what="the engine to be reaped"
            )
        finally:
            server.cancel()
            with pytest.raises(asyncio.CancelledError):
                await server


# ---- real children --------------------------------------------------------------------------------


class Children:
    """The launcher's own spawn of the fake engine, the processes kept for the test."""

    def __init__(self) -> None:
        self.processes: list[subprocess.Popen] = []

    def __call__(self, argv):
        self.processes.append(spawn_engine(argv))
        return self.processes[-1]


@pytest.fixture
def children():
    children = Children()
    yield children
    for process in children.processes:
        process.kill()
        process.wait(wait_bound())


def real_live(node: Node, children: Children) -> Launcher:
    """A launcher with a real fake engine holding after its first event, matched."""
    command = [sys.executable, "-m", "ralphd.testing.distfake.engine"]
    launcher = node.open(spawn=children, engine_command=command)
    request = {"verb": "start", "run": "run-1", "assignment": "a-1", "epoch": 1, "payload": RELEASED}
    assert launcher.handle(request)["state"] == "starting"
    wait_for_event(lambda: ask(launcher)["state"] == "live" or None, what="the engine to be matched")
    assert {name: ask(launcher)[name] for name in ("lock", "holder")} == held()
    return launcher


def release(node: Node) -> None:
    engine_records.send_command(
        node.run_dir, inbox=1, command="c-release", assignment="a-1", epoch=1, kind="release"
    )


def ended(launcher: Launcher) -> dict:
    return wait_for_event(
        lambda: answer if (answer := ask(launcher))["state"] != "live" else None, what="the engine's end"
    )


def test_a_real_childs_clean_exit_is_exited_with_its_mark(node, children) -> None:
    launcher = real_live(node, children)

    release(node)

    answer = ended(launcher)
    assert answer == exited("succeeded", "child", node.identity()["exit"]["mark"], **FREE)
    assert answer["mark"]["count"] == 2


@pytest.mark.parametrize("effect, outcome", [(None, "failed"), ("signalled", "aborted")])
def test_a_real_childs_death_by_signal(node, children, effect: str | None, outcome: str) -> None:
    launcher = real_live(node, children)
    if effect is not None:
        write_effect(node, effect)

    children.processes[0].send_signal(signal.SIGKILL)

    assert ended(launcher) == exited(outcome, "child", None, **FREE)


@pytest.mark.parametrize("killed", [False, True], ids=["released", "killed"])
def test_a_real_engine_adopted_by_the_next_launcher(node, children, killed: bool) -> None:
    real_live(node, children)
    launcher = node.open()
    assert about(ask(launcher)) == ("live", None)

    if killed:
        children.processes[0].send_signal(signal.SIGKILL)
    else:
        release(node)
    children.processes[0].wait(wait_bound())

    if killed:
        assert ended(launcher) == ambiguous("no_exit_record")
    else:
        assert ended(launcher) == exited("succeeded", "record", node.identity()["exit"]["mark"], **FREE)
