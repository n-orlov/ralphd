"""The journal and the mark on real files (P.1.1, P.1.3), with every step of the seam made to fail.

A failed directory sync after the mark's rename leaves the outcome open: both survivors of a power loss
there are read. What a line of the journal is: `tests/unit/test_dist_journal.py`.
"""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path

import pytest

from ralphd.dist.protocol.durable import Filesystem, UnreadableRecord, is_temporary
from ralphd.dist.store import journal, mark
from ralphd.dist.store.mark import Mark, MarkRefused
from ralphd.testing.distfake.faults import FaultingFilesystem
from ralphd.testing.distfake.fs import PowerLossFilesystem

pytestmark = pytest.mark.usefixtures("journals_alone")

JOURNAL = "1" * 32
CATALOGUE = "0" * 32
OLD = Mark(mark.READY, JOURNAL, 1, "a" * 64)
NEW = Mark(mark.READY, JOURNAL, 2, "b" * 64)
STATES = [
    Mark(mark.INITIALISING, JOURNAL, catalogue=CATALOGUE),
    Mark(mark.UPGRADING, JOURNAL),
    OLD,
]


class Disk(FaultingFilesystem, PowerLossFilesystem):
    """A disk whose steps fail when told to, and that loses what was not synced."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.half = False  # a failing write leaves half of its bytes first
        self.kept_temporaries = False  # a temporary file cannot be removed

    def write(self, fd: int, data: bytes) -> None:
        if self.half and self.failing("write", self._open[fd]):
            Filesystem.write(self, fd, data[: len(data) // 2])
        super().write(fd, data)

    def unlink(self, path: str) -> None:
        if self.kept_temporaries:
            raise OSError(errno.EIO, "no unlink", path)
        super().unlink(path)


def fail(disk: Disk, step: str, matching=lambda path: True) -> None:
    disk.failing = lambda at, path: at == step and matching(path)


def a_journal(path: str, count: int = 1) -> None:
    previous, data = None, b""
    for position in range(1, count + 1):
        facts = [journal.init_fact(JOURNAL, CATALOGUE)] if position == 1 else []
        entry, line = journal.encode(position, previous, position, [], facts)
        previous, data = entry.digest, data + line
    Path(path).write_bytes(data)


@pytest.fixture
def journal_path(tmp_path) -> str:
    path = journal.path_in(str(tmp_path))
    a_journal(path)
    return path


@pytest.fixture
def mark_path(tmp_path) -> str:
    return mark.path_in(str(tmp_path))


def reservation(run: str = "run-1") -> list[dict]:
    return [{"fact": "reserve", "run": run, "epoch": 1}]


# --- the journal ---------------------------------------------------------------------------


def test_an_appended_entry_is_on_the_disk_when_the_append_returns(tmp_path, journal_path):
    disk = Disk(tmp_path)
    writer = journal.Writer(journal_path, journal.read(journal_path, disk), disk)
    disk.tried.clear()
    second = writer.append(2, [journal.Statement("x", (b"1",))], reservation())
    third = writer.append(3, [], reservation("run-2"))
    assert [step for step, _ in disk.tried] == ["write", "fsync"] * 2
    writer.close()
    disk.power_loss()
    reading = journal.read(journal_path, disk)
    assert reading.entries[1:] == (second, third) and reading.bad is None
    assert (second.position, third.position, third.previous) == (2, 3, second.digest)


def test_the_writer_goes_on_from_what_it_read(tmp_path, journal_path):
    a_journal(journal_path, 3)
    reading = journal.read(journal_path)
    writer = journal.Writer(journal_path, reading)
    assert writer.append(4, [], []).position == 4
    writer.close()
    assert journal.read(journal_path).entries[:3] == reading.entries


def test_no_writer_appends_behind_a_bad_line(journal_path):
    with open(journal_path, "ab") as handle:
        handle.write(b'{"clock":')
    held = Path(journal_path).read_bytes()
    with pytest.raises(ValueError):
        journal.Writer(journal_path, journal.read(journal_path))
    assert Path(journal_path).read_bytes() == held


def test_an_entry_no_reader_would_take_leaves_the_file_and_the_writer_as_they_were(journal_path):
    writer = journal.Writer(journal_path, journal.read(journal_path))
    held = Path(journal_path).read_bytes()
    with pytest.raises(ValueError):
        writer.append(2, [], [{"fact": "adopt"}])
    assert Path(journal_path).read_bytes() == held
    assert writer.append(2, [], []).position == 2
    writer.close()


def test_a_journal_that_cannot_be_opened_for_appending_makes_no_writer(tmp_path, journal_path):
    disk = Disk(tmp_path)
    reading = journal.read(journal_path, disk)
    held = Path(journal_path).read_bytes()
    fail(disk, "open_append")
    with pytest.raises(OSError):
        journal.Writer(journal_path, reading, disk)
    assert Path(journal_path).read_bytes() == held


# what survives a failed append: (the step that fails, half of the line is written, a power loss)
# -> the entries read afterwards, and whether a torn tail follows them
APPENDS = [
    ("write", False, False, 1, False),
    ("write", False, True, 1, False),
    ("write", True, False, 1, True),
    ("write", True, True, 1, False),
    ("fsync", False, False, 2, False),  # the whole line, though its fsync never returned
    ("fsync", False, True, 1, False),
]


@pytest.mark.parametrize(
    "step, half, loss, count, torn",
    APPENDS,
    ids=[f"{step}{'-half' if half else ''}-{'lost' if loss else 'kept'}" for step, half, loss, *_ in APPENDS],
)
def test_a_failed_append_ends_the_writer_and_the_next_read_judges_the_last_line(
    tmp_path, journal_path, step, half, loss, count, torn
):
    disk = Disk(tmp_path)
    writer = journal.Writer(journal_path, journal.read(journal_path, disk), disk)
    disk.half = half
    fail(disk, step)
    with pytest.raises(OSError):
        writer.append(2, [], reservation())
    disk.failing = lambda at, path: False
    held = Path(journal_path).read_bytes()
    with pytest.raises(RuntimeError):
        writer.append(2, [], reservation())  # also once the disk works again
    assert Path(journal_path).read_bytes() == held
    if loss:
        disk.power_loss()
    reading = journal.read(journal_path)
    assert len(reading.entries) == count
    assert reading.torn_tail(1) is torn and (reading.bad is not None) is torn


READS = [("open_read", errno.EIO), ("read_open", errno.EIO), ("read_open", errno.ENOENT), ("close", errno.EIO),
         ("close", errno.ENOENT)]


@pytest.mark.parametrize("step, code", READS, ids=[f"{step}-{errno.errorcode[code]}" for step, code in READS])
@pytest.mark.parametrize("what", ["journal", "mark"])
def test_a_failed_read_is_no_absence_and_changes_nothing(tmp_path, journal_path, mark_path, what, step, code):
    mark.replace(mark_path, OLD)
    path = journal_path if what == "journal" else mark_path
    held = Path(path).read_bytes()
    disk = Disk(tmp_path)
    disk.fail_once(step, path, 1, code)  # the close fails after a good read
    if what == "journal":
        with pytest.raises(UnreadableRecord):
            journal.read(path, disk)
    else:
        with pytest.raises(MarkRefused) as refused:
            mark.read(path, disk)
        assert refused.value.reason == mark.UNREADABLE and refused.value.path == path
    assert disk.failed is not None
    assert Path(path).read_bytes() == held
    assert (journal if what == "journal" else mark).read(path, disk) is not None


@pytest.mark.parametrize("module", [journal, mark], ids=["journal", "mark"])
def test_nothing_at_the_path_reads_as_none_and_a_look_that_fails_does_not(tmp_path, module):
    path = module.path_in(str(tmp_path))
    disk = Disk(tmp_path)
    assert module.read(path, disk) is None
    fail(disk, "lstat")
    with pytest.raises(UnreadableRecord if module is journal else MarkRefused):
        module.read(path, disk)


@pytest.mark.parametrize("at_the_path", ["directory", "dangling-link"])
@pytest.mark.parametrize("module", [journal, mark], ids=["journal", "mark"])
def test_what_is_no_file_at_the_path_is_unreadable(tmp_path, module, at_the_path):
    path = module.path_in(str(tmp_path))
    if at_the_path == "directory":
        os.mkdir(path)
    else:
        os.symlink(tmp_path / "nowhere", path)
    with pytest.raises(UnreadableRecord if module is journal else MarkRefused):
        module.read(path)


TAILS = {"none": b"", "a-piece": b'{"clock":', "a-line-of-rubbish": b"\0\0\0\n"}


@pytest.mark.parametrize("tail", TAILS.values(), ids=TAILS)
def test_settling_cuts_the_torn_tail_and_makes_the_journal_durable(tmp_path, journal_path, tail) -> None:
    held = Path(journal_path).read_bytes()
    disk = Disk(tmp_path)
    fd = disk.open_append(journal_path)  # written, and never synced
    disk.write(fd, tail)
    disk.close(fd)
    settled = journal.settle(journal_path, journal.read(journal_path, disk), 1, disk)
    assert settled.bad is None and len(settled.entries) == 1
    assert Path(journal_path).read_bytes() == held
    steps = [step for step, _ in disk.tried]
    assert steps[steps.index("open_append", steps.index("read_open")) + 1 :] == [
        *(["truncate"] if tail else []), "fsync", "close", "fsync_dir",
    ]
    disk.power_loss()
    assert Path(journal_path).read_bytes() == held
    journal.Writer(journal_path, settled).close()


def test_settling_makes_an_entry_durable_that_was_never_synced(tmp_path, journal_path) -> None:
    disk = Disk(tmp_path)
    writer = journal.Writer(journal_path, journal.read(journal_path, disk), disk)
    fail(disk, "fsync")
    with pytest.raises(OSError):
        writer.append(2, [], reservation())
    disk.failing = lambda at, path: False
    journal.settle(journal_path, journal.read(journal_path, disk), 1, disk)
    disk.power_loss()
    assert len(journal.read(journal_path).entries) == 2


@pytest.mark.parametrize("data, committed", [
    (b"rubbish\n" + journal.encode(9, "a" * 64, 9, [], [])[1], 1),  # a whole line after the bad one
    (journal.encode(5, "a" * 64, 5, [], [])[1], 1),  # a whole line that is not the next entry
    (b'{"clock":', 2),  # the mark counts what is not there
], ids=["a-whole-line-after", "a-whole-bad-line", "below-the-mark"])
def test_settling_cuts_nothing_that_is_no_torn_tail(tmp_path, journal_path, data, committed) -> None:
    with open(journal_path, "ab") as handle:
        handle.write(data)
    held = Path(journal_path).read_bytes()
    disk = Disk(tmp_path)
    reading = journal.read(journal_path, disk)
    disk.tried.clear()
    with pytest.raises(ValueError):
        journal.settle(journal_path, reading, committed, disk)
    assert disk.tried == [] and Path(journal_path).read_bytes() == held


@pytest.mark.parametrize("step", ["open_append", "truncate", "fsync", "close", "fsync_dir"])
def test_a_failed_settling_loses_no_entry_and_is_done_again(tmp_path, journal_path, step) -> None:
    held = Path(journal_path).read_bytes()
    with open(journal_path, "ab") as handle:
        handle.write(b'{"clock":')
    disk = Disk(tmp_path)
    reading = journal.read(journal_path, disk)
    fail(disk, step)
    with pytest.raises(OSError):
        journal.settle(journal_path, reading, 1, disk)
    assert Path(journal_path).read_bytes().startswith(held)
    disk.failing = lambda at, path: False
    journal.settle(journal_path, journal.read(journal_path, disk), 1, disk)
    disk.power_loss()
    assert Path(journal_path).read_bytes() == held


# --- the mark ------------------------------------------------------------------------------


@pytest.mark.parametrize("state", STATES, ids=[one.state for one in STATES])
def test_each_state_of_the_mark_is_read_as_it_was_written(tmp_path, mark_path, state):
    disk = Disk(tmp_path)
    mark.replace(mark_path, state, disk)
    disk.power_loss()
    assert mark.read(mark_path, disk) == state
    held = json.loads(Path(mark_path).read_bytes())
    expected = {"format", "state", "journal", "entries", "digest"}
    assert set(held) == expected | ({"catalogue"} if state.state == mark.INITIALISING else set())
    assert os.listdir(tmp_path) == [mark.NAME]


def test_the_mark_is_replaced_by_the_steps_of_a_durable_write(tmp_path, mark_path):
    disk = Disk(tmp_path)
    mark.replace(mark_path, OLD, disk)
    assert [step for step, _ in disk.tried] == [
        "create_temp", "write", "fsync", "close", "rename", "fsync_dir",
    ]


STEPS = [("create_temp", False), ("write", False), ("write", True), ("fsync", False), ("close", False),
         ("rename", False)]


@pytest.mark.parametrize("step, half", STEPS, ids=[f"{step}{'-half' if half else ''}" for step, half in STEPS])
@pytest.mark.parametrize("kept", [False, True], ids=["removed", "temporary-stays"])
def test_a_replacement_that_fails_before_the_rename_leaves_the_old_mark(tmp_path, mark_path, step, half, kept):
    mark.replace(mark_path, OLD)
    held = Path(mark_path).read_bytes()
    disk = Disk(tmp_path)
    disk.half, disk.kept_temporaries = half, kept
    fail(disk, step)
    with pytest.raises(OSError):
        mark.replace(mark_path, NEW, disk)
    assert Path(mark_path).read_bytes() == held and mark.read(mark_path) == OLD
    left = [name for name in os.listdir(tmp_path) if name != mark.NAME]
    assert all(is_temporary(name) for name in left)
    assert bool(left) is (kept and step != "create_temp")
    disk.power_loss()
    assert mark.read(mark_path) == OLD


@pytest.mark.parametrize("loss", [True, False], ids=["old-survives", "new-survives"])
def test_a_failed_directory_sync_is_a_failed_replacement_with_either_mark_left(tmp_path, mark_path, loss):
    mark.replace(mark_path, OLD)
    disk = Disk(tmp_path)
    fail(disk, "fsync_dir")
    with pytest.raises(OSError):
        mark.replace(mark_path, NEW, disk)
    assert mark.read(mark_path, disk) == NEW  # visible, and nothing may rest on it
    with pytest.raises(OSError):
        mark.replace(mark_path, NEW, disk)  # a second use while the sync still fails
    if loss:
        disk.power_loss()
    assert mark.read(mark_path) == (OLD if loss else NEW)


def test_a_first_mark_whose_directory_sync_fails_may_be_lost_whole(tmp_path, mark_path):
    disk = Disk(tmp_path)
    fail(disk, "fsync_dir")
    with pytest.raises(OSError):
        mark.replace(mark_path, STATES[0], disk)
    disk.power_loss()
    assert mark.read(mark_path) is None


@pytest.mark.parametrize("content", ["half", "whole"])
@pytest.mark.parametrize("beside", [None, *STATES], ids=["no-mark", *[one.state for one in STATES]])
def test_a_temporary_file_is_never_read_as_the_mark(tmp_path, mark_path, beside, content):
    other = tmp_path / "other"
    other.mkdir()
    mark.replace(mark.path_in(str(other)), NEW)
    data = Path(mark.path_in(str(other))).read_bytes()
    fd, temporary = Filesystem().create_temp(str(tmp_path), mark.NAME)
    os.write(fd, data if content == "whole" else data[: len(data) // 2])
    os.close(fd)
    assert is_temporary(os.path.basename(temporary))
    if beside is not None:
        mark.replace(mark_path, beside)
    assert mark.read(mark_path) == beside


def written(mark_path: str, data: bytes) -> str:
    """The reason the mark of these bytes is refused with."""
    Path(mark_path).write_bytes(data)
    with pytest.raises(MarkRefused) as refused:
        mark.read(mark_path)
    assert Path(mark_path).read_bytes() == data
    return refused.value.reason


def record(of: Mark = OLD, **changes) -> bytes:
    held = {"format": 1, "state": of.state, "journal": of.journal, "entries": of.entries, "digest": of.digest}
    if of.catalogue is not None:
        held["catalogue"] = of.catalogue
    held |= changes
    return json.dumps(held, sort_keys=True, separators=(",", ":")).encode()


def test_a_cut_mark_and_a_byte_that_breaks_its_form_are_refused(mark_path):
    data = record()
    for cut in range(len(data)):
        assert written(mark_path, data[:cut]) == mark.UNREADABLE, cut
    for at in (0, data.index(b'"entries"'), data.index(b":"), len(data) - 1):
        assert written(mark_path, data[:at] + bytes([data[at] ^ 1]) + data[at + 1 :]) == mark.UNREADABLE, at
    assert written(mark_path, data + b"\n") == mark.UNREADABLE


DAMAGED = {
    "unknown-state": record(state="closed"),
    "entries-bool": record(entries=True),
    "entries-string": record(entries="1"),
    "entries-zero": record(entries=0),
    "entries-negative": record(entries=-1),
    "no-digest": record(digest=None),
    "short-digest": record(digest="a"),
    "empty-journal-id": record(journal=""),
    "catalogue-when-ready": record(catalogue=CATALOGUE),
    "no-catalogue-when-initialising": record(STATES[1], state="initialising"),
    "empty-catalogue-id": record(STATES[0], catalogue=""),
    "entries-when-initialising": record(STATES[0], entries=1, digest="a" * 64),
    "digest-when-upgrading": record(STATES[1], digest="a" * 64),
    "entries-bool-when-upgrading": record(STATES[1], entries=False),
    "one-field-more": record(more=1),
    "no-format": record(format=None),
    "format-bool": record(format=True),
    "format-zero": record(format=0),
    "not-an-object": b"[1]",
}


@pytest.mark.parametrize("data", DAMAGED.values(), ids=DAMAGED)
def test_a_damaged_mark_is_refused(mark_path, data):
    assert written(mark_path, data) == mark.UNREADABLE


def test_a_newer_format_is_named_before_what_it_holds_is_judged(mark_path):
    assert written(mark_path, record(format=2, state="closed", more=1)) == mark.NEWER


@pytest.mark.parametrize(
    "bad",
    [
        Mark(mark.READY, JOURNAL),
        Mark(mark.READY, JOURNAL, True, "a" * 64),
        Mark(mark.UPGRADING, JOURNAL, 1, "a" * 64),
        Mark(mark.INITIALISING, JOURNAL),
        Mark("closed", JOURNAL),
    ],
    ids=["ready-without-an-entry", "entries-bool", "upgrading-with-an-entry", "no-catalogue", "unknown-state"],
)
def test_a_mark_no_reader_would_take_is_not_written(tmp_path, mark_path, bad):
    mark.replace(mark_path, OLD)
    disk = Disk(tmp_path)
    with pytest.raises(ValueError):
        mark.replace(mark_path, bad, disk)
    assert disk.tried == [] and mark.read(mark_path) == OLD
