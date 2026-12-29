"""What is owed durability is removed only by the syncs that make it durable (PRD Decision 4).

With the directory not there nothing can be synced, so a lookup and a `hello` leave the check owed, and
a directory that was not there when the process started is made durable before anything in it is used.
"""

from __future__ import annotations

import contextlib
import errno
import os
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import manifest
from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.worker.commands import Commands
from ralphd.dist.worker.records import ENTRY_DIRS, RecordConflict, ScanFailed, WorkerRecords
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.fs import RecordingFilesystem
from ralphd.testing.distfake.launcher_answers import ScriptedLauncher
from tests.component.distributed.test_dist_worker_facts_durability import (
    BINDING,
    Disk,
    assigned,
    bound,
    hello,
)
from tests.component.distributed.test_dist_worker_records import event

pytestmark = pytest.mark.component


@pytest.fixture
def state(tmp_path) -> Path:
    (tmp_path / "state").mkdir()
    return tmp_path / "state"


def away(state: Path, name: str = "assignments") -> None:
    (state / name).rename(state.parent / f"away-{name}")


def back(state: Path, name: str = "assignments") -> None:
    (state.parent / f"away-{name}").rename(state / name)


def commands_of(records: WorkerRecords, run_root: Path) -> Commands:
    async def answered(command, binding, found) -> None:
        raise AssertionError("no execution runs here")

    launcher = ScriptedLauncher()
    return Commands(
        store=records, run_root=run_root, query=launcher.query, request=launcher.request,
        clock=FakeClock(), answered=answered,
    )


def begins_after_read_and_syncs(records: WorkerRecords, disk: Disk) -> None:
    assert records.command("c-1")["state"] == "begin"
    path, log = records._assignment_path("a-1"), records._command_path("c-1")
    steps = [(op.op, op.path) for op in disk.ops]
    begun = next(at for at, op in enumerate(disk.ops) if op.op == "rename" and op.target == log)
    read = steps.index(("read", path))
    assert read < steps.index(("fsync", path)) < begun
    assert read < steps.index(("fsync_dir", os.path.dirname(path))) < begun


async def admits_only_what_is_durable(records: WorkerRecords, disk: Disk, run_root: Path) -> None:
    """No command begins while the directory cannot be synced; once it can, the record is read and it
    and its directory are synced before the ``begin``."""
    commands = commands_of(records, run_root)
    disk.failing = "fsync_dir"
    for _ in range(2):
        with pytest.raises(OSError):
            await commands.receive("command", "c-1", BINDING, 6)
        assert records.command("c-1") is None and not commands.answering("a-1")
    disk.failing = None
    disk.ops.clear()
    try:
        assert await commands.receive("command", "c-1", BINDING, 6) is None
    finally:
        commands.close()  # before the execution's first step
    begins_after_read_and_syncs(records, disk)


async def owed_live_record(state: Path, disk: Disk) -> WorkerRecords:
    """A record that reads ``live`` and whose directory sync failed."""
    records = await bound(state, disk)
    await records.accept(assigned())
    disk.failing = "fsync_dir"
    with pytest.raises(OSError):
        await records.mark_live("a-1")
    disk.failing = None
    return records


LOOKUPS = {
    "assignment": lambda records: records.assignment("a-1"),
    "durable_assignment": lambda records: records.durable_assignment("a-1"),
    "pending": lambda records: records.pending() or None,
    "later": lambda records: records.later("run-1", 0) or None,
    "at_epoch": lambda records: records.at_epoch("run-1", 1),
}


@pytest.mark.parametrize("lookup", LOOKUPS)
async def test_a_lookup_without_the_directory_leaves_the_check_owed(state, tmp_path, lookup) -> None:
    disk = Disk()
    records = await owed_live_record(state, disk)
    away(state)
    assert LOOKUPS[lookup](records) is None
    back(state)
    await admits_only_what_is_durable(records, disk, tmp_path / "runs")


async def test_a_hello_without_the_directory_is_allowed_and_leaves_the_check_owed(state, tmp_path) -> None:
    disk = Disk()
    records = await owed_live_record(state, disk)
    away(state)
    (tmp_path / "runs").mkdir()
    found = await hello(records, tmp_path / "runs")
    assert (found["scan"], found["entries"]) == ("ok", [])
    back(state)
    await admits_only_what_is_durable(records, disk, tmp_path / "runs")


class NoDirectory(Disk):
    """Makes no `assignments` directory while `refusing`."""

    refusing = True

    def make_dir(self, path: str) -> None:
        if self.refusing and os.path.basename(path) == "assignments":
            raise OSError(errno.ENOSPC, "no directory")
        super().make_dir(path)


async def test_a_hello_is_allowed_where_the_directory_of_a_first_record_was_never_made(state, tmp_path) -> None:
    disk = NoDirectory()
    records = await bound(state, disk)
    with pytest.raises(OSError):
        await records.accept(assigned())
    (tmp_path / "runs").mkdir()
    found = await hello(records, tmp_path / "runs")
    assert (found["scan"], found["entries"]) == ("ok", []) and not (state / "assignments").exists()
    (state / "assignments").mkdir()
    disk.failing = "fsync_dir"
    with pytest.raises(OSError):
        records.durable_assignment("a-1")


# ---- a directory that was not there when the process started ---------------------------------------


async def test_a_record_that_came_back_after_a_start_is_durable_before_a_command_rests_on_it(
    state, tmp_path
) -> None:
    disk = Disk()
    await owed_live_record(state, disk)
    away(state)
    records = WorkerRecords(state, fs=disk)
    assert records.durable_assignment("a-1") is None
    back(state)
    await admits_only_what_is_durable(records, disk, tmp_path / "runs")


async def test_a_later_epoch_that_came_back_after_a_start_still_refuses_an_older_one(state) -> None:
    records = await bound(state)
    await records.accept(assigned(epoch=2, assignment="a-2"))
    away(state)
    again = WorkerRecords(state)
    assert again.later("run-1", 1) == []
    back(state)
    with pytest.raises(RecordConflict, match="older epoch"):
        await again.accept(assigned())


class Refusing(RecordingFilesystem):
    """Fails the syncs of the directory `refused`."""

    refused: str | None = None

    def fsync_dir(self, directory: str) -> None:
        if os.path.basename(directory) == self.refused:
            raise OSError(errno.EIO, "no sync")
        super().fsync_dir(directory)


async def fill(records: WorkerRecords) -> None:
    await records.accept(assigned())
    await records.answer_command("c-1", BINDING, {"answer": "refused", "result": {}, "source": "log"})
    await records.log_evidence(manifest.OBSERVATION_KIND, {"run": "run-1"})
    await records.buffer_event(event(1))
    await records.move_watermark("run-1", 1, 1)
    await records.record_source("run-1", 1, "8", "42")


USES = {
    "assignments": lambda records: records.durable_assignment("a-1"),
    "commands": lambda records: records.command("c-1"),
    "evidence": lambda records: records.evidence(),
    "events": lambda records: records.buffer("run-1", 1),
    "watermarks": lambda records: records.watermark("run-1", 1),
    "sources": lambda records: records.source("run-1", 1),
}


@pytest.mark.parametrize("name", ENTRY_DIRS)
async def test_a_directory_that_came_back_after_a_start_is_synced_before_its_first_use(state, name) -> None:
    await fill(await bound(state))
    away(state, name)
    disk = Refusing()
    records = WorkerRecords(state, fs=disk)
    assert not USES[name](records)
    back(state, name)
    disk.refused = name
    for _ in range(2):
        with pytest.raises((OSError, ScanFailed)):
            USES[name](records)
    disk.refused = None
    disk.ops.clear()
    assert USES[name](records)
    synced = {(op.op, op.path) for op in disk.ops}
    assert {("fsync_dir", str(state / name)), ("fsync_dir", records.state_dir)} <= synced
    if name in ("assignments", "events"):
        (path,) = (state / name).iterdir()
        assert ("fsync", str(path)) in synced
    disk.ops.clear()
    assert USES[name](records)
    assert not [op for op in disk.ops if op.op in ("fsync", "fsync_dir")], "once durable, nothing is owed"


class Vanishing(RecordingFilesystem):
    """Reports a record file gone while `gone`, as one removed between its listing and its sync."""

    gone = False

    def open_append(self, path: str) -> int:
        if self.gone:
            raise FileNotFoundError(errno.ENOENT, "gone", path)
        return super().open_append(path)


async def test_a_directory_that_cannot_be_made_durable_is_never_listed_as_empty(state) -> None:
    await fill(await bound(state))
    away(state, "assignments")
    disk = Vanishing()
    records = WorkerRecords(state, fs=disk)
    back(state, "assignments")
    disk.gone = True
    for _ in range(2):
        with pytest.raises(ScanFailed):
            records.assignments()
    disk.gone = False
    assert [record["assignment"] for record in records.assignments()] == ["a-1"]


async def test_evidence_stays_owed_while_its_directory_is_not_there(state) -> None:
    await fill(await bound(state))
    away(state, "evidence")
    disk = RecordingFilesystem()
    records = WorkerRecords(state, fs=disk)
    await records.settle_evidence()
    assert records.evidence_owed()
    back(state, "evidence")
    disk.ops.clear()
    await records.settle_evidence()
    assert not records.evidence_owed()
    assert ("fsync_dir", str(state / "evidence")) in [(op.op, op.path) for op in disk.ops]


# ---- the buffer's directory entry -----------------------------------------------------------------


async def test_the_event_after_a_failed_directory_sync_makes_the_buffer_durably_there(state) -> None:
    disk = Refusing()
    records = await bound(state, disk)
    disk.refused = "events"
    with pytest.raises(OSError):
        await records.buffer_event(event(1))
    disk.refused = None
    disk.ops.clear()
    await records.buffer_event(event(2))
    assert ("fsync_dir", str(state / "events")) in [(op.op, op.path) for op in disk.ops]


async def test_a_buffer_made_anew_is_made_durably_there(state) -> None:
    disk = RecordingFilesystem()
    records = await bound(state, disk)
    await records.buffer_event(event(1))
    Path(records._buffer_path("run-1", 1)).unlink()
    disk.ops.clear()
    await records.buffer_event(event(2))
    assert ("fsync_dir", str(state / "events")) in [(op.op, op.path) for op in disk.ops]


# ---- a record that went, was looked for, and came back --------------------------------------------


def moved_out(records: WorkerRecords, state: Path, assignment: str = "a-1") -> None:
    Path(records._assignment_path(assignment)).rename(state.parent / f"away-{assignment}")


def moved_in(records: WorkerRecords, state: Path, assignment: str = "a-1") -> None:
    (state.parent / f"away-{assignment}").rename(records._assignment_path(assignment))


def in_turns(records: WorkerRecords, assignment: str = "a-1") -> dict | None:
    turns = records.assignment_in_turns(assignment, 1 << 20)
    while True:
        try:
            next(turns)
        except StopIteration as done:
            return done.value


async def said_hello(records: WorkerRecords, state: Path) -> None:
    run_root = state.parent / "runs"
    run_root.mkdir(exist_ok=True)
    found = await hello(records, run_root)
    assert (found["scan"], found["entries"]) == ("ok", [])


ABSENCES = {**LOOKUPS, "in_turns": in_turns, "assignments": lambda records: records.assignments() or None}


async def found_absent(records: WorkerRecords, state: Path, seen: str) -> None:
    if seen == "hello":
        await said_hello(records, state)
    else:
        assert ABSENCES[seen](records) is None


async def durable_live_record(state: Path, disk: Disk) -> WorkerRecords:
    records = await bound(state, disk)
    await records.accept(assigned())
    await records.mark_live("a-1")
    return records


@pytest.mark.parametrize(
    ("live", "seen"),
    [
        *((owed_live_record, seen) for seen in (*ABSENCES, "hello")),
        # `pending` reads no record that is live and not owed, so it never finds one gone
        *((durable_live_record, seen) for seen in (*ABSENCES, "hello") if seen != "pending"),
    ],
)
async def test_a_record_that_went_and_came_back_is_durable_before_a_command_rests_on_it(
    state, tmp_path, live, seen
) -> None:
    disk = Disk()
    records = await live(state, disk)
    moved_out(records, state)
    await found_absent(records, state, seen)
    moved_in(records, state)
    await admits_only_what_is_durable(records, disk, tmp_path / "runs")


@pytest.mark.parametrize("use", ["assignment", "later", "at_epoch", "in_turns"])
async def test_no_use_rests_on_a_returned_record_that_is_not_durable(state, use) -> None:
    disk = Disk()
    records = await owed_live_record(state, disk)
    moved_out(records, state)
    assert in_turns(records) is None  # a reader's look, which reads no other fact
    moved_in(records, state)
    for step in ("fsync", "fsync_dir"):
        disk.failing = step
        with pytest.raises(OSError):
            ABSENCES[use](records)
    disk.failing = None
    assert ABSENCES[use](records)


@pytest.mark.parametrize("seen", ["durable_assignment", "in_turns", "hello"])
async def test_what_a_directory_that_went_holds_is_owed_when_another_record_was_looked_for(
    state, tmp_path, seen
) -> None:
    disk = Disk()
    records = await durable_live_record(state, disk)
    away(state)
    if seen == "hello":
        await said_hello(records, state)
    else:
        look = {"durable_assignment": records.durable_assignment, "in_turns": lambda a: in_turns(records, a)}
        assert look[seen]("a-other") is None
    back(state)
    await admits_only_what_is_durable(records, disk, tmp_path / "runs")


@pytest.mark.parametrize("seen", ["durable_assignment", "in_turns"])
async def test_a_record_that_could_not_be_read_is_durable_before_a_command_rests_on_it(
    state, tmp_path, seen
) -> None:
    disk = Disk()
    records = await owed_live_record(state, disk)
    records.durable_assignment("a-1")  # nothing of the file is owed now
    moved_out(records, state)
    Path(records._assignment_path("a-1")).write_bytes(b"{")
    with pytest.raises(UnreadableRecord):
        ABSENCES[seen](records)
    moved_in(records, state)
    await admits_only_what_is_durable(records, disk, tmp_path / "runs")


@pytest.mark.parametrize("failed", [None, "fsync_dir"])
async def test_a_later_epoch_that_went_and_came_back_still_refuses_an_older_one(state, failed) -> None:
    disk = Disk()
    records = await bound(state, disk)
    disk.failing = failed
    with pytest.raises(OSError) if failed else contextlib.nullcontext():
        await records.accept(assigned(epoch=2, assignment="a-2"))
    disk.failing = None
    moved_out(records, state, "a-2")
    assert records.later("run-1", 1) == [] == records.pending()
    moved_in(records, state, "a-2")
    with pytest.raises(RecordConflict, match="older epoch"):
        await records.accept(assigned())


async def test_a_record_that_went_has_its_completion_tuple_owed_again(state) -> None:
    records = await bound(state)
    await records.accept(assigned())
    await records.mark_live("a-1")
    tuple_ = manifests.completion(1)
    await records.finish("a-1", tuple_)
    assert not records.completion_owed("a-1")
    moved_out(records, state)
    assert records.durable_assignment("a-1") is None and records.completion_owed("a-1")
    moved_in(records, state)
    await records.finish("a-1", tuple_)
    assert not records.completion_owed("a-1")


# ---- the order: read, then synced, then used --------------------------------------------------------


async def test_a_hello_after_the_directory_came_back_reads_each_record_before_its_syncs(state, tmp_path) -> None:
    """A worker started with no directory, a `hello` once it is back, then a command: the record is
    read, then it and its directory are synced, before the ``begin``."""
    await durable_live_record(state, Disk())
    away(state)
    disk = Disk()
    records = WorkerRecords(state, fs=disk)
    back(state)
    disk.ops.clear()
    (tmp_path / "runs").mkdir()
    assert (await hello(records, tmp_path / "runs"))["scan"] == "ok"
    commands = commands_of(records, tmp_path / "runs")
    try:
        assert await commands.receive("command", "c-1", BINDING, 6) is None
    finally:
        commands.close()
    begins_after_read_and_syncs(records, disk)


async def test_no_command_rests_on_a_directory_whose_hello_could_not_make_it_durable(state, tmp_path) -> None:
    await durable_live_record(state, Disk())
    away(state)
    disk = Disk()
    records = WorkerRecords(state, fs=disk)
    back(state)
    disk.failing = "fsync"
    (tmp_path / "runs").mkdir()
    assert (await hello(records, tmp_path / "runs"))["scan"] == "failed"
    await admits_only_what_is_durable(records, disk, tmp_path / "runs")


@pytest.mark.parametrize("name", ENTRY_DIRS)
async def test_what_came_back_with_its_directory_is_read_and_then_synced(state, name) -> None:
    await fill(await bound(state))
    away(state, name)
    disk = Disk()
    records = WorkerRecords(state, fs=disk)
    back(state, name)
    disk.ops.clear()
    assert USES[name](records)
    steps = [(op.op, op.path) for op in disk.ops]
    synced = steps.index(("fsync_dir", str(state / name)))
    for path in (state / name).iterdir():
        assert steps.index(("read", str(path))) < steps.index(("fsync", str(path))) < synced


async def test_a_start_reads_the_records_and_then_syncs_their_directory(state) -> None:
    await durable_live_record(state, Disk())
    disk = Disk()
    records = WorkerRecords(state, fs=disk)
    steps = [(op.op, op.path) for op in disk.ops]
    path = records._assignment_path("a-1")
    assert steps.index(("read", path)) < steps.index(("fsync_dir", os.path.dirname(path)))


class Unlisted(Disk):
    """Cannot list `assignments` while `blind`, nor open a file whose name ends with `closed`."""

    blind = False
    closed: str | None = None

    def list_dir(self, directory: str) -> list[str]:
        if self.blind and os.path.basename(directory) == "assignments":
            raise OSError(errno.EIO, "no listing")
        return super().list_dir(directory)

    def open_read(self, path: str) -> tuple[int, os.stat_result]:
        if self.closed and path.endswith(self.closed):
            raise OSError(errno.EIO, "no read")
        return super().open_read(path)


async def test_records_that_a_start_could_not_list_are_durable_before_a_command_rests_on_them(
    state, tmp_path
) -> None:
    await durable_live_record(state, Disk())
    disk = Unlisted()
    disk.blind = True
    records = WorkerRecords(state, fs=disk)
    disk.blind = False
    await admits_only_what_is_durable(records, disk, tmp_path / "runs")


async def test_a_log_that_came_back_unreadable_is_reported_so_and_stays_owed(state) -> None:
    await fill(await bound(state))
    away(state, "commands")
    disk = Unlisted()
    records = WorkerRecords(state, fs=disk)
    back(state, "commands")
    disk.closed = os.path.basename(records._command_path("c-1"))
    assert records.command("c-1")["state"] == "unreadable"
    disk.closed = None
    disk.ops.clear()
    assert records.command("c-1")["state"] == "done"
    path = records._command_path("c-1")
    assert {("fsync", path), ("fsync_dir", os.path.dirname(path))} <= {(op.op, op.path) for op in disk.ops}


async def test_evidence_that_came_back_unreadable_stays_owed(state) -> None:
    await fill(await bound(state))
    away(state, "evidence")
    disk = Unlisted()
    records = WorkerRecords(state, fs=disk)
    back(state, "evidence")
    disk.closed = "1.json"
    await records.settle_evidence()
    assert records.evidence_owed()
    disk.closed = None
    await records.settle_evidence()
    assert not records.evidence_owed()


class Returning(Disk):
    """Brings the directory `away` back at the step that would have made it."""

    def make_dir(self, path: str) -> None:
        if os.path.basename(path) == "assignments":
            back(Path(path).parent)
        else:
            super().make_dir(path)


async def test_a_write_that_fails_is_owed_when_its_directory_came_back_at_that_write(state) -> None:
    await durable_live_record(state, Disk())
    away(state)
    disk = Returning()
    records = WorkerRecords(state, fs=disk)
    disk.failing = "rename"
    with pytest.raises(OSError):
        await records.accept(assigned())
    disk.failing = "fsync"
    with pytest.raises(OSError):
        records.durable_assignment("a-1")
    disk.failing = None
    assert records.durable_assignment("a-1")["state"] == "live"


# ---- a directory that is there and holds nothing ----------------------------------------------------


def synced_dirs(disk: RecordingFilesystem) -> set[str]:
    return {op.path for op in disk.ops if op.op == "fsync_dir"}


async def after_a_failed_move(state: Path, disk: Disk) -> WorkerRecords:
    """The directory went after a failed `mark_live`, and was looked for."""
    records = await owed_live_record(state, disk)
    away(state)
    return records


async def after_a_start(state: Path, disk: Disk) -> WorkerRecords:
    """The directory was not there when the process started."""
    await durable_live_record(state, Disk())
    away(state)
    return WorkerRecords(state, fs=disk)


@pytest.mark.parametrize("first", [after_a_failed_move, after_a_start])
@pytest.mark.parametrize("seen", [*LOOKUPS, "assignments", "hello"])
async def test_a_directory_that_came_back_empty_stays_owed_until_it_is_synced(state, tmp_path, first, seen) -> None:
    disk = Disk()
    records = await first(state, disk)
    await found_absent(records, state, seen)
    (state / "assignments").mkdir()
    disk.failing = "fsync_dir"
    for _ in range(2):
        if seen == "hello":
            assert (await hello(records, tmp_path / "runs"))["scan"] == "failed"
        else:
            with pytest.raises((OSError, ScanFailed)):
                ABSENCES[seen](records)
        assert "assignments" in records._unconfirmed
    disk.failing = None
    disk.ops.clear()
    await found_absent(records, state, seen)
    assert {str(state / "assignments"), records.state_dir} <= synced_dirs(disk)
    assert "assignments" not in records._unconfirmed
    # now the first directory comes back, with its record
    (state / "assignments").rmdir()
    await found_absent(records, state, seen)
    back(state)
    await admits_only_what_is_durable(records, disk, tmp_path / "runs")


@pytest.mark.parametrize("name", ENTRY_DIRS)
async def test_each_directory_that_came_back_empty_is_synced_before_it_counts_as_empty(state, name) -> None:
    disk = Refusing()
    records = await bound(state, disk)
    assert not USES[name](records)  # there is none yet
    (state / name).mkdir()
    disk.refused = name
    for _ in range(2):
        with pytest.raises((OSError, ScanFailed)):
            USES[name](records)
    disk.refused = None
    disk.ops.clear()
    assert not USES[name](records)
    assert {str(state / name), records.state_dir} <= synced_dirs(disk)
    disk.ops.clear()
    assert not USES[name](records)
    assert not synced_dirs(disk), "once durable, nothing is owed"


async def test_a_directory_made_for_a_write_that_failed_is_synced_before_it_counts_as_empty(state) -> None:
    disk = Disk()
    records = await bound(state, disk)
    disk.failing = "rename"
    with pytest.raises(OSError):
        await records.accept(assigned())
    disk.failing = "fsync_dir"
    for _ in range(2):
        with pytest.raises(OSError):
            records.durable_assignment("a-1")
    disk.failing = None
    disk.ops.clear()
    assert records.durable_assignment("a-1") is None
    assert {str(state / "assignments"), records.state_dir} <= synced_dirs(disk)


WRITES = {
    "assignments": lambda records: records.accept(assigned()),
    "commands": lambda records: records.begin_command("c-1", BINDING),
    "evidence": lambda records: records.log_evidence(manifest.OBSERVATION_KIND, {"run": "run-1"}),
    "events": lambda records: records.buffer_event(event(1)),
    "watermarks": lambda records: records.move_watermark("run-1", 1, 1),
    "sources": lambda records: records.record_source("run-1", 1, "8", "42"),
}


@pytest.mark.parametrize("name", ENTRY_DIRS)
async def test_the_first_write_into_a_directory_it_made_leaves_nothing_owed(state, name) -> None:
    disk = Refusing()
    records = await bound(state, disk)
    disk.refused = name
    with pytest.raises(OSError):
        await WRITES[name](records)
    for _ in range(2):
        assert name in records._unconfirmed
        with pytest.raises((OSError, ScanFailed)):
            if name == "evidence":  # which is read as it is, and made durable before any of it is sent
                await records.settle_evidence()
            else:
                USES[name](records)
    disk.refused = None
    await WRITES[name](records)
    disk.ops.clear()
    assert USES[name](records)
    assert not [op for op in disk.ops if op.op in ("fsync", "fsync_dir")]
    fresh = state.parent / "fresh"
    fresh.mkdir()
    disk = Refusing()
    records = await bound(fresh, disk)
    await WRITES[name](records)
    assert {str(fresh / name), records.state_dir} <= synced_dirs(disk)
    disk.ops.clear()
    assert USES[name](records)
    assert not [op for op in disk.ops if op.op in ("fsync", "fsync_dir")]
