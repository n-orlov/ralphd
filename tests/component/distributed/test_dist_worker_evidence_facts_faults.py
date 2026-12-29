"""What memory holds of the evidence log is void after a failed write or sync (PRD Decision 4): the
entry is read again and made durable before the next id is taken or anything of the log is sent.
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
from ralphd.dist.worker.ingest import Ingestor
from ralphd.dist.worker.records import ScanFailed, WorkerRecords
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.fs import Op, PowerLossFilesystem

pytestmark = pytest.mark.component

KIND = manifest.HISTORY_KIND  # which the ingestor sends, as a hello does
STEPS = ("write", "fsync", "rename", "fsync_dir")


def body(n: int) -> dict:
    return {"run": f"run-{n}", "epoch": 1, "assignment": f"a-{n}", "case": "source_missing"}


class Disk(PowerLossFilesystem):
    """Records reads too, and fails each step that `failing` says to."""

    failing = staticmethod(lambda step, path: False)

    def _fail(self, step: str, path: str) -> None:
        if self.failing(step, path):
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
        self.ops.append(Op("read", path))
        return super().open_read(path)


def of_evidence(step: str):
    """Fails `step` on the evidence directory or a file of it."""
    return lambda op, path: op == step and "evidence" in Path(path).parts


@pytest.fixture
def state(tmp_path) -> Path:
    (tmp_path / "state").mkdir()
    return tmp_path / "state"


async def bound(state: Path) -> tuple[WorkerRecords, Disk]:
    disk = Disk(state)
    records = WorkerRecords(state, fs=disk)
    await records.bind(manifests.CATALOGUE, 5)
    return records, disk


async def sent(records: WorkerRecords, root: Path, disk: Disk | None = None) -> list[dict]:
    """What leaves the log now: by the ingestor's look and by a `hello`'s header. `disk` notes where
    among its operations the look sent each entry."""
    found: list[dict] = []

    async def report(one) -> None:
        found.append(dict(one))
        if disk is not None:
            disk.ops.append(Op("sent", str(one["id"])))

    async def query(run, assignment):
        raise AssertionError("there is no record to look at")

    await Ingestor(store=records, query=query, report=report, run_root=root / "runs", clock=FakeClock()).ingest()
    async with records.scan() as scan:
        found += scan.header().evidence
    return found


def synced_before_sent(records: WorkerRecords, ops: list[Op], identity: int) -> None:
    """In `ops`, the entry at `identity` was read again, then it and its directory were synced, and only
    then was it sent."""
    path = records._evidence_path(identity)
    steps = [(op.op, op.path) for op in ops]
    read, gone = steps.index(("read", path)), steps.index(("sent", str(identity)))
    assert read < steps.index(("fsync", path)) < gone
    assert read < steps.index(("fsync_dir", os.path.dirname(path))) < gone


def before_next_write(records: WorkerRecords, ops: list[Op], identity: int, *, there: bool) -> None:
    """In `ops`, the entry at `identity` was read again and it, or where nothing is there its
    directory, made durable, before anything was written."""
    path, directory = records._evidence_path(identity), os.path.dirname(records._evidence_path(identity))
    steps = [(op.op, op.path) for op in ops]
    written = next((at for at, op in enumerate(ops) if op.op == "write"), len(ops))
    read = steps.index(("read", path))
    assert read < steps.index(("fsync_dir", directory)) < written
    if there:
        assert read < steps.index(("fsync", path)) < written


async def test_nothing_is_sent_before_a_new_directory_is_durable_and_what_was_sent_stays(state, tmp_path) -> None:
    records, disk = await bound(state)
    disk.failing = lambda step, path: step == "fsync_dir" and path == str(state)
    left: list[dict] = []
    for n in (1, 2):  # the second is written while the sync still fails
        with contextlib.suppress(OSError):
            await records.log_evidence(KIND, body(n))
        with contextlib.suppress(OSError, ScanFailed):
            left += await sent(records, tmp_path)
    assert left == [], "the directory is not durable"

    disk.failing = lambda step, path: False
    for n in (1, 2):
        await records.log_evidence(KIND, body(n))
    left += await sent(records, tmp_path)
    assert {one["body"]["run"] for one in left} == {"run-1", "run-2"}

    disk.power_loss()
    records = WorkerRecords(state)
    there = {one["id"]: one for one in records.evidence()}
    for one in left:
        assert there[one["id"]] == one
    assert await records.log_evidence(KIND, body(3)) > max(one["id"] for one in left)


async def test_a_power_loss_takes_what_was_never_synced(state) -> None:
    records, disk = await bound(state)
    disk.failing = of_evidence("fsync_dir")
    with pytest.raises(OSError):
        await records.log_evidence(KIND, body(1))
    disk.power_loss()
    assert WorkerRecords(state).evidence() == []


@pytest.mark.parametrize("step", STEPS)
async def test_after_a_failed_step_of_an_entrys_write_it_is_read_again_before_anything(state, tmp_path, step) -> None:
    there = step == "fsync_dir"  # only the directory's sync comes after the rename
    records, disk = await bound(state)
    await records.log_evidence(KIND, body(1))
    await records.settle_evidence()

    disk.failing = of_evidence(step)
    with pytest.raises(OSError):
        await records.log_evidence(KIND, body(2))
    assert records.evidence_owed()
    disk.failing = lambda step, path: False
    disk.ops.clear()
    assert await records.log_evidence(KIND, body(3)) == (3 if there else 2), "the next id is what disk says"
    before_next_write(records, disk.ops, 2, there=there)

    disk.failing = of_evidence(step)
    failed = 4 if there else 3
    with pytest.raises(OSError):
        await records.log_evidence(KIND, body(4))
    disk.failing = lambda step, path: False
    disk.ops.clear()
    left = await sent(records, tmp_path)
    before_next_write(records, disk.ops, failed, there=there)
    assert sorted({one["id"] for one in left}) == list(range(1, failed + 1 if there else failed))


async def test_nothing_is_discharged_while_the_evidence_directory_is_not_there(state, tmp_path) -> None:
    records, disk = await bound(state)
    disk.failing = of_evidence("fsync_dir")
    with pytest.raises(OSError):
        await records.log_evidence(KIND, body(1))

    (state / "evidence").rename(tmp_path / "away")
    assert await sent(records, tmp_path) == []
    assert records.evidence_owed()
    (tmp_path / "away").rename(state / "evidence")
    for _ in range(2):
        with pytest.raises(OSError):
            await records.settle_evidence()
        assert await sent(records, tmp_path) == []

    disk.failing = lambda step, path: False
    disk.ops.clear()
    assert {one["id"] for one in await sent(records, tmp_path, disk)} == {1}
    synced_before_sent(records, disk.ops, 1)


async def test_an_entry_that_went_and_came_back_is_made_durable_before_it_is_sent(state, tmp_path) -> None:
    records, disk = await bound(state)
    await records.log_evidence(KIND, body(1))
    await records.settle_evidence()
    path = Path(records._evidence_path(1))
    path.rename(tmp_path / "away")
    assert records.evidence() == []
    assert records.evidence_owed()
    (tmp_path / "away").rename(path)

    disk.failing = of_evidence("fsync_dir")
    with pytest.raises(OSError):
        await records.settle_evidence()
    assert await sent(records, tmp_path) == []
    disk.failing = lambda step, path: False
    disk.ops.clear()
    assert {one["id"] for one in await sent(records, tmp_path, disk)} == {1}
    synced_before_sent(records, disk.ops, 1)
    assert await records.log_evidence(KIND, body(2)) == 2


async def test_an_ack_whose_write_failed_counts_only_once_it_is_durable(state) -> None:
    records, disk = await bound(state)
    await records.log_evidence(KIND, body(1))
    await records.settle_evidence()
    disk.failing = of_evidence("fsync_dir")
    with pytest.raises(OSError):
        await records.ack_evidence(1)
    assert records.evidence_owed()
    for _ in range(2):
        with pytest.raises(OSError):
            records.evidence_acknowledged(KIND, body(1))
    disk.failing = lambda step, path: False
    disk.ops.clear()
    assert records.evidence_acknowledged(KIND, body(1))
    assert ("fsync", records._evidence_path(1)) in [(op.op, op.path) for op in disk.ops]


@pytest.mark.parametrize("acked", [False, True], ids=["unacknowledged", "acknowledged"])
async def test_an_entry_found_unreadable_stops_every_use_until_it_reads_well(state, tmp_path, acked) -> None:
    records, _ = await bound(state)
    await records.log_evidence(KIND, body(1))
    if acked:
        await records.ack_evidence(1)
    path = Path(records._evidence_path(1))
    good = path.read_bytes()
    path.write_bytes(good[:-5])
    async with records.scan() as scan:  # a hello reads every entry
        assert scan.header().evidence == []
        with pytest.raises(ScanFailed):
            scan.snapshot()
    for _ in range(2):
        with pytest.raises(UnreadableRecord):
            records.evidence()
    assert await records.log_evidence(KIND, body(2)) == 2, "its id is taken"
    path.write_bytes(good)
    assert [one["id"] for one in records.evidence()] == ([2] if acked else [1, 2])
