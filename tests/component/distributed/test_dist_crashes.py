"""The harness that kills at a named point and loses what was not synced
(``ralphd.testing.distfake.crashes``), over the journal and the mark of P.1 as P.2.2 writes them.
"""

from __future__ import annotations

import errno
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from ralphd.dist.protocol.durable import Filesystem
from ralphd.dist.store import journal, mark
from ralphd.dist.store.mark import Mark
from ralphd.testing.distfake import crashes
from ralphd.testing.distfake.crashes import LOST, CrashFilesystem, Killed, Loss
from ralphd.testing.distfake.fs import PowerLossFilesystem
from tests.event_wait import scaled

pytestmark = [pytest.mark.component, pytest.mark.usefixtures("journals_alone")]

ID = "1" * 32
KEPT = Loss("kept", names=True)


class Stores:
    """The two directories under `root`, with a journal of its first entry and the mark on it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.journal = journal.path_in(str(root / "journal"))
        self.mark = mark.path_in(str(root / "marks"))

    def make(self) -> Stores:
        for path in (self.journal, self.mark):
            Path(path).parent.mkdir(parents=True, mode=0o700)
        entry, line = journal.encode(1, None, 1, [], [journal.init_fact(ID, "0" * 32)])
        Path(self.journal).write_bytes(line)
        mark.replace(self.mark, Mark(mark.READY, ID, 1, entry.digest))
        return self

    def commit(self, fs: CrashFilesystem) -> None:
        """One counted change, in the order of P.2.2."""
        writer = journal.Writer(self.journal, journal.read(self.journal, fs), fs)
        entry = writer.append(writer.position + 1, [], [])
        writer.close()
        mark.replace(self.mark, Mark(mark.READY, ID, entry.position, entry.digest), fs)
        fs.reach("committed")  # where the catalogue would have committed

    def recover(self, fs: CrashFilesystem) -> None:
        """What a start does with the two files (P.3)."""
        held = mark.read(self.mark, fs)
        reading = journal.settle(self.journal, journal.read(self.journal, fs), held.entries, fs)
        mark.replace(self.mark, Mark(mark.READY, ID, len(reading.entries), reading.entries[-1].digest), fs)

    def left(self) -> tuple[int, int, bool]:
        """The entries of the journal, those the mark counts, and whether the journal ends torn."""
        reading = journal.read(self.journal)
        return len(reading.entries), mark.read(self.mark).entries, reading.bad is not None


@pytest.fixture
def stores(tmp_path) -> Stores:
    return Stores(tmp_path / "disk").make()


def crash(fs: CrashFilesystem, attempt, point: str) -> None:
    with pytest.raises(Killed):
        attempt(fs)
    assert fs.crashed[-1] == point and fs.dead


def test_the_points_are_on_the_controllers_files() -> None:
    assert (crashes.JOURNAL, crashes.MARK) == (journal.NAME, mark.NAME)


# ---- a power loss at an append and at a replacement -------------------------------------------------

# what a power loss leaves of an append whose fsync never returned: (the loss, entries, torn)
AFTER_AN_APPEND = {"lost": (LOST, 1, False), "torn": (Loss("torn"), 1, True), "whole": (Loss("kept"), 2, False)}


def an_append_loses(stores: Stores, fs: CrashFilesystem, loss: Loss, entries: int, torn: bool) -> None:
    fs.arm(crashes.APPENDED, loss)
    crash(fs, stores.commit, "appended")
    assert stores.left() == (entries, 1, torn)


@pytest.mark.parametrize("loss, entries, torn", AFTER_AN_APPEND.values(), ids=AFTER_AN_APPEND)
def test_a_power_loss_at_an_append_leaves_nothing_a_piece_or_the_entry(stores, loss, entries, torn) -> None:
    an_append_loses(stores, CrashFilesystem(stores.root), loss, entries, torn)


@pytest.mark.parametrize("loss", [LOST, Loss("kept")], ids=["old-survives", "new-survives"])
def test_a_mark_renamed_and_not_synced_is_the_old_one_or_the_new_one(stores, loss) -> None:
    fs = CrashFilesystem(stores.root)
    fs.failing = lambda step, path: step == "fsync_dir"
    with pytest.raises(OSError) as failed:
        stores.commit(fs)
    assert failed.value.errno == errno.EIO
    assert stores.left() == (2, 2, False)  # visible
    fs.power_loss(Loss(loss.data, names=loss is not LOST))
    assert stores.left() == (2, 1 if loss is LOST else 2, False)


@pytest.mark.parametrize("names", [False, True], ids=["old-survives", "new-survives"])
def test_a_kill_after_the_marks_rename_loses_or_keeps_the_name(stores, names) -> None:
    fs = CrashFilesystem(stores.root)
    fs.arm(crashes.MARK_RENAMED, Loss(names=names))
    crash(fs, stores.commit, "mark_renamed")
    assert stores.left() == (2, 2 if names else 1, False)


def loses_nothing(monkeypatch) -> None:
    monkeypatch.setattr(PowerLossFilesystem, "power_loss", lambda self: None)


def test_the_checks_of_a_loss_fail_where_the_loss_is_not_applied(stores, monkeypatch) -> None:
    loses_nothing(monkeypatch)
    with pytest.raises(AssertionError):
        an_append_loses(stores, CrashFilesystem(stores.root), *AFTER_AN_APPEND["lost"])
    fs = CrashFilesystem(stores.root)
    fs.arm(crashes.MARK_RENAMED, LOST)
    stores.recover(Filesystem())  # the journal of the first try counts
    crash(fs, stores.commit, "mark_renamed")
    assert stores.left()[1] == 3  # the new mark is still there


# ---- a new directory entry --------------------------------------------------------------------------


def a_new_file(fs: CrashFilesystem, root: Path) -> None:
    fs.make_dir(str(root / "new"))
    fd = fs.create(str(root / "new" / "file"))
    fs.write(fd, b"content")
    fs.close(fd)


@pytest.mark.parametrize("loss, content", [(LOST, None), (Loss(names=True), b""), (KEPT, b"content")],
                         ids=["entry-lost", "entry-kept-bytes-lost", "all-kept"])
def test_a_new_directory_entry_is_lost_or_kept(tmp_path, loss, content) -> None:
    fs = CrashFilesystem(tmp_path)
    a_new_file(fs, tmp_path)
    fs.power_loss(loss)
    found = tmp_path / "new" / "file"
    assert (found.read_bytes() if found.exists() else None) == content
    assert (tmp_path / "new").exists() is (content is not None)


def test_a_power_loss_keeps_what_is_private(stores) -> None:
    fs = CrashFilesystem(stores.root)
    stores.commit(fs)
    before = {path: path.stat().st_mode for path in [stores.root, *stores.root.rglob("*")]}
    fs.power_loss()
    assert {path: path.stat().st_mode for path in [stores.root, *stores.root.rglob("*")]} == before
    assert Path(stores.mark).parent.stat().st_mode & 0o777 == 0o700


# ---- the points of P.2.2 and P.14 -------------------------------------------------------------------

# P.14: what a commit cut at each point leaves, (entries, mark) where the process is killed and where
# the power goes too
LEFT = {
    "decided": ((1, 1), (1, 1)),
    "appended": ((2, 1), (1, 1)),
    "journalled": ((2, 1), (2, 1)),
    "marked": ((2, 2), (2, 2)),
    "committed": ((2, 2), (2, 2)),
}


@pytest.mark.parametrize("loss", [None, LOST], ids=["kill", "power-loss"])
@pytest.mark.parametrize("point", crashes.P22, ids=[one.name for one in crashes.P22])
def test_a_commit_ends_at_each_point_of_the_order(stores, point, loss) -> None:
    fs = CrashFilesystem(stores.root)
    fs.arm(point, loss)
    crash(fs, stores.commit, point.name)
    assert stores.left() == (*LEFT[point.name][loss is not None], False)


@pytest.mark.parametrize("point", crashes.P14, ids=[one.name for one in crashes.P14])
def test_a_point_that_the_seam_does_not_see_is_reached_by_the_code(tmp_path, point) -> None:
    fs = CrashFilesystem(tmp_path)
    fs.arm(point, nth=2)
    fs.reach("committed")  # another point is none
    fs.reach(point.name)
    with pytest.raises(Killed):
        fs.reach(point.name)
    assert fs.crashed == [point.name]


def test_a_dead_process_does_nothing_more(stores) -> None:
    fs = CrashFilesystem(stores.root)
    assert fs.lock(str(stores.root)) is not None
    fs.arm(crashes.Point("written", "write", crashes.MARK))  # a temporary file counts as its target
    crash(fs, stores.commit, "written")
    # the clean-up that follows a failed replacement did not run
    left = [path.name for path in Path(stores.mark).parent.iterdir()]
    assert len(left) == 2 and crashes.MARK in left
    for operation in (lambda: fs.unlink(stores.mark), lambda: fs.lstat(stores.mark), lambda: fs.reach("committed")):
        with pytest.raises(Killed):
            operation()
    assert Path(stores.mark).exists()
    fs.restart()
    assert (lock := fs.lock(str(stores.root))) is not None  # free with the process
    fs.unlock(lock)
    stores.recover(fs)
    assert stores.left() == (2, 2, False)


# ---- a second crash, in the recovery from the first -------------------------------------------------

# the operations of a clean recovery, and the first crash it recovers from: a kill that leaves the entry
# unsynced, or a power loss that tears it
RECOVERY = {"open_read", "read_open", "close", "open_append", "fsync", "fsync_dir", "create_temp", "write", "rename"}
FIRSTS = {
    "unsynced": (None, RECOVERY, {1, 2}, {False}),
    "torn": (Loss("torn"), RECOVERY | {"truncate"}, {1}, {True, False}),
}


def steps_of_a_recovery(stores: Stores, first: Loss | None) -> list[tuple[str, str]]:
    """The operations of a clean recovery from an append that was not synced."""
    fs = CrashFilesystem(stores.root)
    fs.arm(crashes.APPENDED, first)
    crash(fs, stores.commit, "appended")
    fs.restart()
    start = len(fs.tried)
    stores.recover(fs)
    return fs.tried[start:]


@pytest.mark.parametrize("first, steps, entries_left, torn_left", FIRSTS.values(), ids=FIRSTS)
def test_a_crash_and_then_a_loss_at_each_step_of_the_recovery(tmp_path, first, steps, entries_left, torn_left) -> None:
    clean = steps_of_a_recovery(Stores(tmp_path / "clean").make(), first)
    assert {step for step, _ in clean} == steps
    survived, tails = [], []
    passed: dict[tuple[str, str], int] = {}
    for number, (step, path) in enumerate(clean):
        file = crashes.MARK if "mark" in Path(path).relative_to(tmp_path / "clean").as_posix() else crashes.JOURNAL
        nth = passed[step, file] = passed.get((step, file), 0) + 1
        stores = Stores(tmp_path / f"at-{number}").make()
        fs = CrashFilesystem(stores.root)
        fs.arm(crashes.APPENDED, first)
        fs.arm(crashes.Point("second", step, file, before=True), LOST, nth=nth)
        crash(fs, stores.commit, "appended")
        fs.restart()
        crash(fs, stores.recover, "second")
        entries, marked, torn = stores.left()
        assert entries - marked in (0, 1), f"before {step} #{nth}: {stores.left()}"
        survived.append(entries)
        tails.append(torn)
        fs.restart()
        stores.recover(fs)
        assert stores.left() == (entries, entries, False), f"before {step} #{nth}"
    # an unsynced entry is lost until the recovery has synced it, and stays from then on; a torn tail
    # stays until the recovery has synced its cut, and is gone from then on
    assert survived == sorted(survived) and set(survived) == entries_left
    assert tails == sorted(tails, reverse=True) and set(tails) == torn_left


CHILD = """
import sys
from pathlib import Path
from ralphd.testing.distfake.crashes import JOURNAL, KILL, LOST, CrashFilesystem, Point
from tests.component.distributed.test_dist_crashes import Stores

root, state, attempt, step, before, loss = sys.argv[1:]
stores = Stores(Path(root))
fs = CrashFilesystem(stores.root, state)
fs.arm(Point("here", step, JOURNAL, before == "before"), LOST if loss == "loss" else None, end=KILL)
getattr(stores, attempt)(fs)
"""


def killed(stores: Stores, state: Path, *argv: str) -> None:
    done = subprocess.run(
        [sys.executable, "-c", CHILD, str(stores.root), str(state), *argv],
        cwd=Path(__file__).parents[3], capture_output=True, timeout=scaled(20),
    )
    assert done.returncode == -signal.SIGKILL, done.stderr.decode()


@pytest.mark.parametrize("before, entries", [("before", 1), ("after", 2)], ids=["unsynced-still", "synced"])
def test_a_killed_process_leaves_the_next_one_to_know_what_it_did_not_sync(tmp_path, stores, before, entries) -> None:
    state = tmp_path / "state"
    killed(stores, state, "commit", "write", "after", "kill")
    assert stores.left() == (2, 1, False)
    # a power loss in the recovery: until that has synced the journal, the first process's entry can go
    killed(stores, state, "recover", "fsync", before, "loss")
    assert stores.left() == (entries, 1, False)
    stores.recover(CrashFilesystem(stores.root, state))
    assert stores.left() == (entries, entries, False)
