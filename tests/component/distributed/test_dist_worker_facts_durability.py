"""A worker's facts about its assignment records never stand in for the records (PRD Decision 4).

A record damaged between two uses is found by the next one. After a failed write or sync of a record
the next use reads the file again and makes it and its directory durable before anything rests on it,
and a directory whose creation was not confirmed is confirmed before the next write in it.
"""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import frames
from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.worker.commands import Commands
from ralphd.dist.worker.ingest import Ingestor
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.records import RecordConflict, WorkerRecords
from ralphd.dist.worker.scan import Scanner
from ralphd.dist.worker.session import Session
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.counting import passes
from ralphd.testing.distfake.fs import Op, RecordingFilesystem
from ralphd.testing.distfake.launcher_answers import ScriptedLauncher, drive, reply

pytestmark = pytest.mark.component

BINDING = {
    "run": "run-1", "epoch": 1, "assignment": "a-1", "kind": "note", "arguments": "{}",
    "principal": {"id": "local", "name": "local"},
}
STEPS = ("write", "fsync", "rename", "fsync_dir")


def assigned(n: int = 1, **changes) -> dict:
    return manifests.assignment_frame(n, **changes)


class Disk(RecordingFilesystem):
    """Records reads too, and fails `step` on the `assignments` directory or a file of it while
    `failing` names it."""

    failing: str | None = None

    def _fail(self, step: str, path: str) -> None:
        if self.failing == step and "assignments" in Path(path).parts:
            raise OSError(errno.EIO, f"no {step}")

    def write(self, fd: int, data: bytes) -> None:
        self._fail("write", self._open[fd])
        super().write(fd, data)

    def fsync(self, fd: int) -> None:
        self._fail("fsync", self._open[fd])
        super().fsync(fd)

    def rename(self, source: str, target: str) -> None:
        self._fail("rename", target)
        super().rename(source, target)

    def fsync_dir(self, directory: str) -> None:
        self._fail("fsync_dir", directory)
        super().fsync_dir(directory)

    def open_read(self, path: str) -> tuple[int, os.stat_result]:
        found = super().open_read(path)
        self.ops.append(Op("read", path))
        return found


@pytest.fixture
def state(tmp_path) -> Path:
    (tmp_path / "state").mkdir()
    return tmp_path / "state"


async def bound(state: Path, fs: RecordingFilesystem | None = None) -> WorkerRecords:
    records = WorkerRecords(state, **({} if fs is None else {"fs": fs}))
    await records.bind(manifests.CATALOGUE, 5)
    return records


def damage(records: WorkerRecords, assignment: str = "a-1") -> None:
    path = Path(records._assignment_path(assignment))
    path.write_bytes(path.read_bytes()[:-5])


def session_of(records: WorkerRecords, launcher: ScriptedLauncher) -> Session:
    async def send(message: str) -> None:
        raise AssertionError("nothing is sent")

    return Session(
        store=records, launches=Launches(store=records, request=None, clock=FakeClock(), delay=float),
        send=send, node="node-a", identity="inst-a", clock=FakeClock(), retransmit_interval=5,
        read_launcher=launcher.query,
    )


def resumed_frame():
    return frames.decode_frame(
        frames.encode_frame("assignment", link=1, attempt=1, number=1, **assigned(epoch=2, assignment="a-2")).decode(),
        sender=frames.CONTROLLER,
    )


# ---- a decision reads the record ----------------------------------------------------------------


async def test_an_accept_finds_a_record_damaged_since_it_was_written(state) -> None:
    records = await bound(state)
    await records.accept(assigned())
    damage(records)
    with pytest.raises(UnreadableRecord):
        await records.accept(assigned())


async def test_a_state_move_finds_a_record_damaged_since_it_was_written(state) -> None:
    records = await bound(state)
    await records.accept(assigned())
    damage(records)
    with pytest.raises(UnreadableRecord):
        await records.mark_live("a-1")


@pytest.mark.parametrize("damaged", ["a-1", "a-2"], ids=["its_own", "the_later_epochs"])
async def test_a_commands_admission_finds_a_record_damaged_since_it_was_written(state, tmp_path, damaged) -> None:
    records = await bound(state)
    await records.accept(assigned())
    await records.mark_live("a-1")
    if damaged == "a-2":
        await records.accept(assigned(epoch=2, assignment="a-2"))
    launcher = ScriptedLauncher()

    async def answered(command, binding, found) -> None:
        raise AssertionError("no execution runs here")

    commands = Commands(
        store=records, run_root=tmp_path / "runs", query=launcher.query, request=launcher.request,
        clock=FakeClock(), answered=answered,
    )
    damage(records, damaged)
    with pytest.raises(UnreadableRecord):
        await commands.receive("command", "c-1", BINDING, 6)
    assert records.command("c-1") is None and not commands.answering("a-1")


async def test_the_predecessor_check_finds_a_record_damaged_since_it_was_written(state) -> None:
    records = await bound(state)
    await records.accept(assigned())
    await records.finish("a-1", manifests.completion(1))
    launcher = ScriptedLauncher()
    launcher.answers("run-1", "a-1", reply("exited", outcome="succeeded", evidence="child"))
    session = session_of(records, launcher)
    assert await session._predecessor(resumed_frame()) == (True, None)
    damage(records)
    with pytest.raises(UnreadableRecord):
        await session._predecessor(resumed_frame())


# ---- after a failed write or sync -----------------------------------------------------------------


def confirmed(records: WorkerRecords, ops: list[Op], assignment: str = "a-1") -> None:
    """`ops` read the record again and made the file and its directory durable."""
    path = records._assignment_path(assignment)
    steps = [(op.op, op.path) for op in ops]
    read = steps.index(("read", path))
    assert steps.index(("fsync", path)) > read
    assert steps.index(("fsync_dir", os.path.dirname(path))) > read
    assert ("fsync_dir", records.state_dir) in steps[read:]


@pytest.mark.parametrize("step", STEPS)
async def test_after_a_failed_step_of_a_records_write_the_next_use_reads_and_confirms_it(state, step) -> None:
    disk = Disk()
    records = await bound(state, disk)
    await records.accept(assigned())
    disk.failing = step
    with pytest.raises(OSError):
        await records.mark_live("a-1")
    disk.failing = None
    # only the directory's sync comes after the rename: the file then holds the new record
    held = [] if step == "fsync_dir" else ["a-1"]

    disk.ops.clear()
    assert records.pending() == held
    confirmed(records, disk.ops)
    disk.ops.clear()
    assert records.pending() == held
    assert disk.ops == [], "once confirmed, the facts answer"


def read_in_turns(records: WorkerRecords) -> dict:
    """What a reader thread gets of `a-1`'s record."""
    turns = records.assignment_in_turns("a-1", 1 << 20)
    try:
        for _ in passes(1000, "the record is read"):
            next(turns)
    except StopIteration as done:
        return done.value


USES = ["pending", "later", "at_epoch", "assignment", "durable_assignment", "assignments", "in_turns"]


@pytest.mark.parametrize("use", USES)
async def test_nothing_rests_on_a_record_that_cannot_be_confirmed(state, use) -> None:
    disk = Disk()
    records = await bound(state, disk)
    disk.failing = "fsync_dir"
    with pytest.raises(OSError):
        await records.accept(assigned(epoch=2))
    uses = {
        "pending": records.pending,
        "later": lambda: records.later("run-1", 1),
        "at_epoch": lambda: records.at_epoch("run-1", 2),
        "assignment": lambda: records.assignment("a-1"),
        "durable_assignment": lambda: records.durable_assignment("a-1"),
        "assignments": records.assignments,
        "in_turns": lambda: read_in_turns(records),
    }
    for _ in range(2):
        with pytest.raises(OSError):
            uses[use]()
    disk.failing = None
    disk.ops.clear()
    assert uses[use]()
    confirmed(records, disk.ops)


async def test_an_older_epoch_is_refused_by_a_record_whose_directory_sync_failed(state) -> None:
    disk = Disk()
    records = await bound(state, disk)
    disk.failing = "fsync_dir"
    with pytest.raises(OSError):
        await records.accept(assigned(epoch=2, assignment="a-2"))
    disk.failing = None
    disk.ops.clear()
    assert [record["assignment"] for record in records.later("run-1", 1)] == ["a-2"]
    confirmed(records, disk.ops, "a-2")


@pytest.mark.parametrize("step", STEPS)
async def test_a_new_record_whose_write_failed_is_read_again_before_it_counts_as_absent(state, step) -> None:
    disk = Disk()
    records = await bound(state, disk)
    await records.accept(assigned(2))
    disk.failing = step
    with pytest.raises(OSError):
        await records.accept(assigned())
    disk.failing = None
    disk.ops.clear()
    assert records.pending().count("a-1") == (1 if step == "fsync_dir" else 0)
    assert ("fsync_dir", str(state / "assignments")) in [(op.op, op.path) for op in disk.ops]


async def test_no_command_is_answered_from_a_finished_record_that_is_not_durable(state, tmp_path) -> None:
    disk = Disk()
    records = await bound(state, disk)
    await records.accept(assigned())
    disk.failing = "fsync_dir"
    with pytest.raises(OSError):
        await records.finish("a-1", manifests.completion(1))
    launcher = ScriptedLauncher()

    async def answered(command, binding, found) -> None:
        raise AssertionError("no execution runs here")

    commands = Commands(
        store=records, run_root=tmp_path / "runs", query=launcher.query, request=launcher.request,
        clock=FakeClock(), answered=answered,
    )
    with pytest.raises(OSError):
        await commands.receive("command", "c-1", BINDING, 6)
    assert records.command("c-1") is None
    disk.failing = None
    disk.ops.clear()
    assert (await commands.receive("command", "c-1", BINDING, 6))["answer"] == "engine_gone"
    confirmed(records, disk.ops)


async def test_no_predecessor_counts_as_over_from_a_tuple_that_is_not_durable(state) -> None:
    disk = Disk()
    records = await bound(state, disk)
    await records.accept(assigned())
    disk.failing = "fsync_dir"
    with pytest.raises(OSError):
        await records.finish("a-1", manifests.completion(1))
    launcher = ScriptedLauncher()
    launcher.answers("run-1", "a-1", reply("exited", outcome="succeeded", evidence="child"))
    session = session_of(records, launcher)
    with pytest.raises(OSError):
        await session._predecessor(resumed_frame())
    assert session._out_of_range("run-1", 1, 0) is None  # which its run and epoch alone decide
    disk.failing = None
    disk.ops.clear()
    assert await session._predecessor(resumed_frame()) == (True, None)
    confirmed(records, disk.ops)


CANCELLED = {"outcome": "aborted", "evidence": "cancelled"}


def syncs(records: WorkerRecords, ops: list[Op], assignment: str = "a-1") -> list[str]:
    """The syncs in `ops` of the record's file and of its directory, and the renames onto the record,
    in order."""
    path = records._assignment_path(assignment)
    named = {("fsync", path): "file", ("fsync_dir", os.path.dirname(path)): "directory"}
    return [
        "written" if op.op == "rename" and op.target == path else named[op.op, op.path]
        for op in ops
        if (op.op == "rename" and op.target == path) or (op.op, op.path) in named
    ]


async def test_no_move_is_refused_by_a_live_record_that_is_not_durable(state) -> None:
    disk = Disk()
    records = await bound(state, disk)
    await records.accept(assigned())
    disk.failing = "fsync_dir"
    with pytest.raises(OSError):
        await records.mark_live("a-1")
    with pytest.raises(OSError):
        await records.never_start("a-1", manifests.completion(1, **CANCELLED))
    disk.failing = None
    disk.ops.clear()
    with pytest.raises(RecordConflict, match="cannot move from live"):
        await records.never_start("a-1", manifests.completion(1, **CANCELLED))
    confirmed(records, disk.ops)


async def test_no_tuple_is_refused_by_one_that_is_not_durable(state) -> None:
    disk = Disk()
    records = await bound(state, disk)
    await records.accept(assigned())
    disk.failing = "fsync_dir"
    with pytest.raises(OSError):
        await records.finish("a-1", manifests.completion(1))
    other = manifests.completion(1, outcome="failed")
    with pytest.raises(OSError):
        await records.finish("a-1", other)
    disk.failing = None
    disk.ops.clear()
    with pytest.raises(RecordConflict, match="never changes"):
        await records.finish("a-1", other)
    confirmed(records, disk.ops)
    assert records.completion_owed("a-1"), "the tuple itself is still to be written again"


@pytest.mark.parametrize("step", STEPS)
async def test_another_move_after_a_failed_one_confirms_the_record_before_it_is_written(state, step) -> None:
    disk = Disk()
    records = await bound(state, disk)
    await records.accept(assigned())
    disk.failing = step
    with pytest.raises(OSError):
        await records.mark_live("a-1")
    disk.failing = None
    disk.ops.clear()
    assert (await records.finish("a-1", manifests.completion(1)))["state"] == "finished"
    confirmed(records, disk.ops)
    assert syncs(records, disk.ops) == ["file", "directory", "written", "directory"]


async def test_a_record_that_was_never_durable_is_confirmed_before_it_is_marked_live_or_rested_on(state) -> None:
    disk = Disk()
    records = await bound(state, disk)
    disk.failing = "fsync_dir"
    with pytest.raises(OSError):
        await records.accept(assigned())
    for _ in range(2):
        with pytest.raises(OSError):
            await records.mark_live("a-1")
        assert Path(records._assignment_path("a-1")).read_bytes().count(b'"state":"pending"') == 1
    for use in (lambda: records.later("run-1", 0), lambda: records.at_epoch("run-1", 1), records.assignments):
        with pytest.raises(OSError):
            use()
    disk.failing = None
    disk.ops.clear()
    assert (await records.mark_live("a-1"))["state"] == "live"
    assert syncs(records, disk.ops) == ["file", "directory", "written", "directory"]


@pytest.mark.parametrize("step", STEPS)
async def test_the_same_move_to_live_again_is_durable_when_it_returns(state, step) -> None:
    disk = Disk()
    records = await bound(state, disk)
    await records.accept(assigned())
    disk.failing = step
    with pytest.raises(OSError):
        await records.mark_live("a-1")
    disk.failing = None
    disk.ops.clear()
    assert (await records.mark_live("a-1"))["state"] == "live"
    assert syncs(records, disk.ops) == (["file"] if step == "fsync_dir" else ["written"]) + ["directory"]
    assert not records.live_owed("a-1") and records.pending() == []


async def test_a_look_tells_of_a_lost_live_engine_only_from_a_durable_record(state, tmp_path) -> None:
    disk = Disk()
    records = await bound(state, disk)
    await records.accept(assigned())
    launcher = ScriptedLauncher()
    launcher.answers("run-1", "a-1", reply("none"))
    told: list[str] = []

    def unproven(assignment: str) -> bool:
        told.append(assignment)
        return True

    async def report(entry) -> None:
        raise AssertionError("nothing is reported")

    ingestor = Ingestor(
        store=records, run_root=tmp_path / "runs", query=launcher.query, report=report, clock=FakeClock(),
        unproven=unproven,
    )
    disk.failing = "fsync_dir"
    with pytest.raises(OSError):
        await records.mark_live("a-1")
    assert await ingestor.ingest() and told == []
    disk.failing = None
    disk.ops.clear()
    await ingestor.ingest()
    assert told == ["a-1"]
    confirmed(records, disk.ops)


# ---- records that go between their read and their sync ---------------------------------------------


class Going(Disk):
    """Moves the `assignments` directory away, once, right after the record of `a-1` was read."""

    armed = False

    def read(self, path: str) -> bytes:
        data = super().read(path)
        if self.armed and os.path.basename(os.path.dirname(path)) == "assignments":
            self.armed = False
            os.rename(os.path.dirname(path), self.away(path))
        return data

    @staticmethod
    def away(path: str) -> str:
        return os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(path))), "away")

    def back(self, records: WorkerRecords) -> None:
        path = records._assignment_path("a-1")
        os.rename(self.away(path), os.path.dirname(path))


async def hello(records: WorkerRecords, run_root: Path) -> dict:
    launcher = ScriptedLauncher()
    launcher.answers("run-1", "a-1", reply("exited", outcome="succeeded", evidence="child"))
    clock = FakeClock()
    sent: list[str] = []

    async def send(message: str) -> None:
        sent.append(message)

    scanner = Scanner(
        store=records, bind=launcher.bind, query=launcher.query, run_root=run_root, node="node-a",
        identity="inst-a", clock=clock,
    )
    await drive(clock, scanner.hello(1, send))
    return json.loads(sent[-1])


@pytest.mark.parametrize("owed", ["tuple_of_an_earlier_process", "failed_tuple", "failed_move_to_live"])
async def test_a_hello_reports_no_record_whose_directory_went_before_it_was_made_durable(
    state, tmp_path, owed
) -> None:
    disk = Going()
    records = await bound(state, disk)
    await records.accept(assigned())
    if owed == "tuple_of_an_earlier_process":
        await records.finish("a-1", manifests.completion(1))
        records = WorkerRecords(state, fs=disk)
    else:
        disk.failing = "fsync_dir"
        with pytest.raises(OSError):
            if owed == "failed_tuple":
                await records.finish("a-1", manifests.completion(1))
            else:
                await records.mark_live("a-1")
        disk.failing = None
    (tmp_path / "runs").mkdir()
    disk.armed = True
    found = await hello(records, tmp_path / "runs")
    assert (found["scan"], found["entries"]) == ("failed", []) and not disk.armed
    disk.back(records)
    found = await hello(records, tmp_path / "runs")
    state_held = "live" if owed == "failed_move_to_live" else "finished"
    assert [(one["assignment"], one["state"]) for one in found["entries"]] == [("a-1", state_held)]


@pytest.mark.parametrize("use", ["durable_assignment", "pending", "later", "at_epoch"])
async def test_nothing_rests_on_a_void_record_whose_directory_went_after_it_was_read(state, use) -> None:
    disk = Going()
    records = await bound(state, disk)
    disk.failing = "fsync_dir"
    with pytest.raises(OSError):
        await records.accept(assigned(epoch=2))
    disk.failing = None
    uses = {
        "durable_assignment": lambda: records.durable_assignment("a-1"),
        "pending": records.pending,
        "later": lambda: records.later("run-1", 1),
        "at_epoch": lambda: records.at_epoch("run-1", 2),
    }
    disk.armed = True
    with pytest.raises(OSError):
        uses[use]()
    disk.back(records)
    disk.ops.clear()
    assert uses[use]()
    confirmed(records, disk.ops)


async def test_a_record_that_was_away_for_one_use_still_refuses_an_older_epoch(state) -> None:
    records = await bound(state)
    await records.accept(assigned(epoch=2, assignment="a-2"))
    path = Path(records._assignment_path("a-2"))
    path.rename(state.parent / "away")
    assert records.assignment("a-2") is None and records.later("run-1", 1) == []
    (state.parent / "away").rename(path)
    with pytest.raises(RecordConflict, match="older epoch"):
        await records.accept(assigned())


# ---- a directory whose creation was not confirmed -------------------------------------------------


class Unconfirmed(RecordingFilesystem):
    """The first sync of the state directory after `made` was created fails."""

    def __init__(self, made: str) -> None:
        super().__init__()
        self.made, self.armed = made, False

    def make_dir(self, path: str) -> None:
        super().make_dir(path)
        self.armed = self.armed or os.path.basename(path) == self.made

    def fsync_dir(self, directory: str) -> None:
        if self.armed:
            self.armed = False
            raise OSError(errno.EIO, "no sync")
        super().fsync_dir(directory)


@pytest.mark.parametrize("made", ["assignments", "sources"])
async def test_a_directory_not_confirmed_is_made_durable_before_the_next_write_in_it(state, made) -> None:
    disk = Unconfirmed(made)
    records = await bound(state, disk)
    writes = {
        "assignments": (lambda: records.accept(assigned()), lambda: records.accept(assigned(2))),
        "sources": (
            lambda: records.record_source("run-1", 1, "8", "42"),
            lambda: records.record_source("run-2", 1, "8", "43"),
        ),
    }
    first, second = writes[made]
    with pytest.raises(OSError):
        await first()
    assert (state / made).is_dir() and not list((state / made).iterdir())
    disk.ops.clear()
    await second()
    steps = [(op.op, op.path) for op in disk.ops]
    renamed = next(i for i, op in enumerate(disk.ops) if op.op == "rename" and Path(op.target).parent.name == made)
    assert ("fsync_dir", records.state_dir) in steps[:renamed]


# ---- a restart ------------------------------------------------------------------------------------


async def test_the_facts_are_rebuilt_from_disk_at_a_start(state) -> None:
    records = await bound(state)
    await records.accept(assigned())
    await records.accept(assigned(epoch=2, assignment="a-1b"))
    await records.accept(assigned(2))
    await records.finish("a-2", manifests.completion(2))
    again = WorkerRecords(state)
    assert sorted(again.pending()) == ["a-1", "a-1b"]
    assert [record["assignment"] for record in again.later("run-1", 1)] == ["a-1b"]
    assert again.later("run-1", 2) == [] == again.later("run-2", 1)
    assert again.at_epoch("run-2", 1)["assignment"] == "a-2"


async def test_a_record_unreadable_at_a_start_is_read_again_until_it_reads(state) -> None:
    records = await bound(state)
    await records.accept(assigned())
    path = Path(records._assignment_path("a-1"))
    whole = path.read_bytes()
    damage(records)
    again = WorkerRecords(state)  # the start itself goes on: the scan reports it
    for _ in range(2):
        with pytest.raises(UnreadableRecord):
            await again.accept(assigned(2))  # of a run nobody knows the unreadable one is not of
    path.write_bytes(whole)
    assert (await again.accept(assigned(2)))["state"] == "pending"
    assert sorted(again.pending()) == ["a-1", "a-2"]


async def test_an_unreadable_pending_record_holds_back_its_own_start_alone(state, launch_grants) -> None:
    records = await bound(state)
    await records.accept(assigned())
    await records.accept(assigned(2))
    asked = []

    async def takes(message):
        asked.append(message["assignment"])
        return {"ok": True}

    launches = Launches(store=records, request=takes, clock=FakeClock(), delay=float)
    launch_grants(launches, "a-1", "a-2")
    damage(records)
    assert not await launches.start_pending()
    assert asked == ["a-2"]
