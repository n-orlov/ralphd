"""What a launcher makes of its predecessor's records as it starts (PRD P.5 launcher start, P.14).

One launcher starts an assignment and is closed; the test then drives the engine, a `FakeEngine` of
a stand-in process's real pid that holds the lock with it, and opens the next launcher. What the next one made of a record is
read from the disk before any request: a request would look at a `live` engine by itself.
"""

from __future__ import annotations

import errno
import json
import os
import subprocess
from pathlib import Path

import pytest

from ralphd.dist.launcher.launcher import (
    GENERATION_FILE,
    Launcher,
    LauncherRefused,
    effect_path,
    state_path,
)
from ralphd.dist.lock import LockState, read_lock, try_lock
from ralphd.dist.protocol import engine_records, seam, upgrade
from ralphd.dist.protocol.durable import Filesystem, write_record
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.engine import FakeEngine
from ralphd.testing.distfake.fs import StandInLock
from tests.event_wait import wait_bound

pytestmark = pytest.mark.component

MARKER = "install-1"
PAYLOAD = '{"events":2,"hold_at":1}'


class Spawned:
    """What the launcher's spawn returns: a running process, and the fake engine of its pid."""

    def __init__(self, argv, clock) -> None:
        launch = engine_records.read_launch_argument(argv[-1])
        self.run_dir = Path(launch.pop("run_dir"))
        self.lock = StandInLock(self.run_dir)
        self.process = subprocess.Popen(
            ["cat"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, pass_fds=[self.lock.fd]
        )
        self.pid = self.process.pid
        self.engine = FakeEngine(
            self.run_dir, clock=clock, fs=self.lock, pid=self.pid, argv=list(argv), **launch
        )

    def poll(self) -> int | None:
        return self.process.poll()

    def complete(self) -> None:
        """The engine's run to its exit record, its lock given up; the process still runs."""
        self.engine.release()
        while not self.engine.done:
            self.engine.step()

    def end(self) -> None:
        self.engine.kill()
        self.process.kill()
        self.process.wait(wait_bound())
        self.process.stdin.close()
        self.lock.discard()


class Node:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.clock = FakeClock()
        self.spawned: list[Spawned] = []
        self.launcher: Launcher | None = None
        root.mkdir(mode=0o700)
        write_record(engine_records.run_root_marker_path(root), {"identity": MARKER})
        upgrade.write_mark(str(root / upgrade.RUN_ROOT_MARK))

    def spawn(self, argv) -> Spawned:
        self.spawned.append(Spawned(argv, self.clock))
        return self.spawned[-1]

    def open(self, **kwargs) -> Launcher:
        """The next launcher of the run root, the one before it closed."""
        if self.launcher is not None:
            self.launcher.close()
        self.launcher = Launcher(
            run_root=self.root, engine_command=["engine"], launch_timeout=10, clock=self.clock,
            spawn=self.spawn, **kwargs,
        )
        self.launcher.open()
        return self.launcher

    def start(self, assignment: str = "a-1", run: str = "run-1") -> Spawned:
        """A `starting` assignment, its engine spawned and not yet run."""
        answer = (self.launcher or self.open()).handle(
            {"verb": "start", "run": run, "assignment": assignment, "epoch": 1, "payload": PAYLOAD}
        )
        assert answer["state"] == "starting"
        return self.spawned[-1]

    def row(self, assignment: str = "a-1", recorded: str = "starting") -> Spawned:
        """An assignment left at `recorded`, its engine running and holding the run's lock."""
        child = self.start(assignment)
        assert child.engine.start()
        if recorded == "live":
            self.launcher.poll()
        assert self.record(assignment)["state"] == recorded
        return child

    def record(self, assignment: str = "a-1") -> dict | None:
        path = Path(state_path(self.root, assignment))
        return json.loads(path.read_bytes()) if path.exists() else None

    def settled(self, assignment: str = "a-1") -> tuple:
        record = self.record(assignment)
        return record["state"], record["reason"]

    def effect(self, command: str = "c-1", assignment: str = "a-1") -> str:
        return json.loads(Path(effect_path(self.root, assignment, command)).read_bytes())["effect"]

    def write_effect(self, effect: str, command: str = "c-1", assignment: str = "a-1") -> None:
        path = Path(effect_path(self.root, assignment, command))
        path.parent.mkdir(parents=True, exist_ok=True)
        about = {"assignment": assignment, "run": "run-1", "epoch": 1, "command": command}
        write_record(path, {**about, "effect": effect, "acting": None})

    def generation(self) -> int:
        return json.loads((self.root / GENERATION_FILE).read_bytes())["generation"]

    def close(self) -> None:
        if self.launcher is not None:
            self.launcher.close()
        for child in self.spawned:
            child.end()


@pytest.fixture
def node(tmp_path):
    seam.reset_hits()
    node = Node(tmp_path / "runs")
    yield node
    node.close()


def ask(launcher: Launcher, assignment: str = "a-1", run: str = "run-1") -> dict:
    return launcher.handle({"verb": "query", "run": run, "assignment": assignment})


# ---- the generation and the queue -----------------------------------------------------------------


def test_each_start_bumps_the_generation_and_holds_nothing_of_the_last_one(node) -> None:
    first = node.open()
    assert (first.generation, node.generation()) == (1, 1)
    node.start()
    assert list(first.children) == ["a-1"]

    again = node.open()

    assert (again.generation, node.generation()) == (2, 2)
    assert again.children == {}
    again.close()
    first.open()  # the same object, started anew, keeps no engine of its last start
    assert (first.generation, first.children) == (3, {})
    first.close()


@pytest.mark.parametrize("content", [b"", b"{", b'{"generation":0}', b'{"generation":"1"}'])
def test_an_unreadable_generation_starts_no_launcher(node, content: bytes) -> None:
    node.open().close()
    (node.root / GENERATION_FILE).write_bytes(content)

    with pytest.raises(LauncherRefused) as refusal:
        node.open()

    assert refusal.value.reason == "generation_unreadable"
    assert (node.root / GENERATION_FILE).read_bytes() == content
    (node.root / GENERATION_FILE).unlink()
    node.open()  # the run root was left to be taken


# ---- a `starting` or `live` row -------------------------------------------------------------------


@pytest.mark.parametrize("recorded", ["starting", "live"])
def test_its_own_engine_on_the_lock_is_live(node, recorded: str) -> None:
    node.row(recorded=recorded)

    launcher = node.open()

    assert node.settled() == ("live", None)
    assert seam.hits()["launcher_start_reconcile"] > 0
    assert ask(launcher)["holder"] == {"assignment": "a-1", "epoch": 1, "marker": MARKER}


@pytest.mark.parametrize("recorded", ["starting", "live"])
def test_a_free_lock_with_the_exit_record_is_exited(node, recorded: str) -> None:
    child = node.row(recorded=recorded)
    child.complete()
    assert read_lock(node.root / "run-1") is LockState.FREE

    node.open()

    record = node.record()
    assert (record["state"], record["outcome"], record["evidence"]) == ("exited", "succeeded", "record")
    identity = json.loads(Path(engine_records.identity_path(node.root / "run-1")).read_bytes())
    assert record["mark"] == identity["exit"]["mark"] is not None


@pytest.mark.parametrize("recorded", ["starting", "live"])
def test_a_free_lock_with_no_exit_record_is_ambiguous(node, recorded: str) -> None:
    node.row(recorded=recorded).engine.kill()

    node.open()

    assert node.settled() == ("ambiguous", "no_exit_record")


def test_an_engine_that_never_ran_is_ambiguous(node) -> None:
    node.start()

    launcher = node.open()

    assert node.settled() == ("ambiguous", "no_exit_record")
    again = launcher.handle(
        {"verb": "start", "run": "run-1", "assignment": "a-1", "epoch": 1, "payload": PAYLOAD}
    )
    assert again["state"] == "ambiguous" and len(node.spawned) == 1  # nothing is relaunched


@pytest.mark.parametrize("running", [True, False], ids=["process-running", "process-gone"])
@pytest.mark.parametrize("ended", [True, False], ids=["exit-record", "no-exit-record"])
@pytest.mark.parametrize("recorded", ["starting", "live"])
def test_a_lock_that_is_not_its_own_engines_is_ambiguous(
    node, recorded: str, ended: bool, running: bool
) -> None:
    """Another process has the lock its engine gave up. That the engine's process runs changes nothing."""
    child = node.row(recorded=recorded)
    child.complete() if ended else child.engine.kill()
    if not running:
        child.process.kill()
        child.process.wait(wait_bound())
    with try_lock(node.root / "run-1"):  # this process is the other holder
        assert engine_records.proc_running(child.pid, child.engine.start_time) is running

        launcher = node.open()

        assert node.settled() == ("ambiguous", "lock_held")
        assert (ask(launcher)["lock"], ask(launcher)["holder"]) == ("held", None)


@pytest.mark.parametrize("recorded", ["starting", "live"])
def test_an_engine_that_ends_as_it_is_looked_at_is_exited(node, recorded: str) -> None:
    """The lock is its engine's when the launcher tries it, and free when the launcher looks whose it is."""
    child = node.row(recorded=recorded)

    class Ending(Filesystem):
        def lock(self, run_dir: str):
            lock = super().lock(run_dir)
            if lock is None:
                child.complete()
            return lock

    node.open(fs=Ending())

    assert node.settled() == ("exited", None)
    assert read_lock(node.root / "run-1") is LockState.FREE


def test_a_lock_another_assignments_engine_holds_is_ambiguous(node) -> None:
    node.start("a-1")
    node.row("a-2")  # the same run: its identity record and lock are a-2's

    node.open()

    assert node.settled("a-1") == ("ambiguous", "lock_held")
    assert node.settled("a-2") == ("live", None)


def test_every_row_is_settled_and_no_other_state_is_touched(node) -> None:
    node.start("a-1", "run-1")
    node.start("a-2", "run-2")
    node.launcher.handle(
        {"verb": "cancel", "run": "run-3", "assignment": "a-3", "epoch": 1, "command": "c-3"}
    )
    cancelled = Path(state_path(node.root, "a-3")).read_bytes()
    unreadable = Path(state_path(node.root, "a-4"))
    unreadable.write_bytes(b"{")

    node.open()

    assert node.settled("a-1") == node.settled("a-2") == ("ambiguous", "no_exit_record")
    assert Path(state_path(node.root, "a-3")).read_bytes() == cancelled
    assert unreadable.read_bytes() == b"{"


# ---- a `begin` alone at `none` --------------------------------------------------------------------


def test_a_begin_alone_with_the_lock_free_is_cancelled(node) -> None:
    node.open()
    node.write_effect("begin")

    launcher = node.open()

    assert node.settled() == ("cancelled", None) and node.record()["confirmed"]
    assert node.effect() == "cancelled"
    assert read_lock(node.root / "run-1") is LockState.FREE
    assert ask(launcher)["state"] == "cancelled" and node.spawned == []


def test_a_begin_alone_with_the_lock_held_is_ambiguous(node) -> None:
    node.open()
    node.write_effect("begin")

    with try_lock(node.root / "run-1"):
        node.open()

        assert node.settled() == ("ambiguous", "lock_held")
        assert node.effect() == "uncertain"


def test_the_decision_of_a_begin_is_made_under_the_runs_lock(node) -> None:
    seen: list[tuple[str, LockState]] = []

    class Watching(Filesystem):
        def rename(self, source: str, target: str) -> None:
            super().rename(source, target)
            if target == state_path(node.root, "a-1"):
                seen.append((node.record()["state"], read_lock(node.root / "run-1")))

    node.open()
    node.write_effect("begin")

    node.open(fs=Watching())

    assert seen == [("cancelled", LockState.HELD)] * 2


def test_the_acting_ids_begin_is_finished_beside_a_later_ids_none(node) -> None:
    node.open()
    node.write_effect("begin", "c-1")
    node.write_effect("none", "c-2")

    node.open()

    assert node.settled() == ("cancelled", None)
    assert (node.effect("c-1"), node.effect("c-2")) == ("cancelled", "none")


@pytest.mark.parametrize("other", ["not_acted", "uncertain", "cancelled", "signalled", "none"])
def test_only_a_begin_alone_is_finished(node, other: str) -> None:
    node.open()
    node.write_effect(other)

    node.open()

    assert node.record() is None and node.effect() == other


@pytest.mark.parametrize("spoiled", ["effect", "state"])
def test_beside_an_unreadable_record_nothing_is_decided(node, spoiled: str) -> None:
    node.open()
    node.write_effect("begin")
    path = effect_path(node.root, "a-1", "c-2") if spoiled == "effect" else state_path(node.root, "a-1")
    Path(path).write_bytes(b"{")

    node.open()

    assert node.effect() == "begin"
    assert Path(path).read_bytes() == b"{"
    assert spoiled == "state" or node.record() is None


def test_a_begin_at_a_recorded_state_stays_as_it_is(node) -> None:
    node.start()
    node.write_effect("begin")

    node.open()

    assert node.settled() == ("ambiguous", "no_exit_record")
    assert node.effect() == "begin"


# ---- a start that cannot reconcile ----------------------------------------------------------------


def test_a_row_that_cannot_be_settled_starts_no_launcher(node) -> None:
    class Failing(Filesystem):
        def rename(self, source: str, target: str) -> None:
            if target == state_path(node.root, "a-1"):
                raise OSError(errno.EIO, "rename")
            super().rename(source, target)

    node.start()

    with pytest.raises(OSError):
        node.open(fs=Failing())

    assert node.settled() == ("starting", None)
    with pytest.raises(RuntimeError):
        ask(node.launcher)  # not open
    node.open()
    assert node.settled() == ("ambiguous", "no_exit_record")
    assert os.listdir(node.root / ".launcher" / "state") == [os.path.basename(state_path(node.root, "a-1"))]
