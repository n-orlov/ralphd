"""What is owed durability is removed only by the syncs that make it durable (PRD Decision 4).

With the directory not there nothing can be synced, so a lookup and a `hello` leave the check owed, and
a directory that was not there when the process started is made durable before anything in it is used.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import manifest
from ralphd.dist.worker.commands import Commands
from ralphd.dist.worker.records import ENTRY_DIRS, RecordConflict, ScanFailed, WorkerRecords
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
    assert records.command("c-1")["state"] == "begin"
    path, log = records._assignment_path("a-1"), records._command_path("c-1")
    steps = [(op.op, op.path) for op in disk.ops]
    begun = next(at for at, op in enumerate(disk.ops) if op.op == "rename" and op.target == log)
    read = steps.index(("read", path))
    assert read < steps.index(("fsync", path)) < begun
    assert read < steps.index(("fsync_dir", os.path.dirname(path))) < begun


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
    "pending": lambda records: records.pending() and None,  # what it names is read before anything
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
