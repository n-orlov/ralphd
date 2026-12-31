"""What memory holds of the evidence log is void after a failed write or sync (PRD Decision 4): the
entry is read again and made durable before the next id is taken or anything of the log is sent.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec, manifest
from ralphd.dist.protocol.durable import UnreadableRecord, write_record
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
        self._fail("read", path)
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


def written(disk: Disk) -> list[Op]:
    """The entries whose content went to a file of the evidence log, durable or not."""
    return [op for op in disk.ops if op.op == "rename" and "evidence" in Path(op.target or "").parts]


async def refused_and_unsent(records: WorkerRecords, disk: Disk, root: Path, n: int) -> None:
    """While the sync still fails, a further entry is refused, written nowhere, and nothing is sent."""
    before = written(disk)
    with pytest.raises(OSError):
        await records.log_evidence(KIND, body(n))
    assert written(disk) == before, "written on top of what a power loss may take back"
    assert await sent(records, root) == []


async def recovered(state: Path, root: Path, records: WorkerRecords, disk: Disk, runs: set[str]) -> None:
    """The sync works again: what the log holds, the entries of `runs`, is sent and survives a power
    loss, one that comes before any further entry is written, and no id of it is used twice."""
    disk.failing = lambda step, path: False
    left = await sent(records, root)
    assert {one["body"]["run"] for one in left} == runs
    disk.power_loss()
    records = WorkerRecords(state, fs=disk)
    there = {one["id"]: one for one in records.evidence()}
    assert [there.get(one["id"]) for one in left] == left
    assert await records.log_evidence(KIND, body(9)) == max(there) + 1


@pytest.mark.parametrize("lost", [False, True], ids=["sync_recovers", "power_is_lost_while_it_fails"])
async def test_a_second_entry_written_while_the_new_directorys_sync_fails_is_not_sent(state, tmp_path, lost) -> None:
    """The state directory's sync, which makes the entry of the new directory durable, fails. The log
    writes no entry into such a directory itself, so the second one is put there as the log writes one:
    its file and the evidence directory are synced, and only the new directory is not."""
    records, disk = await bound(state)
    disk.failing = lambda step, path: step == "fsync_dir" and path == str(state)
    await refused_and_unsent(records, disk, tmp_path, 1)
    assert (state / "evidence").is_dir()
    path = records._evidence_path(2)
    text = codec.canonical_dumps(body(2)).decode()
    write_record(path, {"id": 2, "kind": KIND, "body": text, "acked": False}, disk)
    assert [op.target for op in written(disk)] == [path]
    for n in (3, 4):
        await refused_and_unsent(records, disk, tmp_path, n)
    if lost:
        disk.power_loss()
        assert not (state / "evidence").exists(), "the directory was never durable"
        disk.failing = lambda step, path: False
        assert await WorkerRecords(state, fs=disk).log_evidence(KIND, body(5)) == 1, "no id was sent"
        return
    await recovered(state, tmp_path, records, disk, {"run-2"})


async def test_the_first_entry_of_a_new_directory_is_not_sent_while_either_sync_fails(state, tmp_path) -> None:
    """The log itself writes the entry, and the evidence directory's own sync fails, then the state
    directory's."""
    records, disk = await bound(state)
    disk.failing = of_evidence("fsync_dir")
    with pytest.raises(OSError):
        await records.log_evidence(KIND, body(1))
    assert len(written(disk)) == 1
    await refused_and_unsent(records, disk, tmp_path, 2)
    disk.failing = lambda step, path: step == "fsync_dir" and path == str(state)
    await refused_and_unsent(records, disk, tmp_path, 2)
    await recovered(state, tmp_path, records, disk, {"run-1"})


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


async def test_no_entry_is_written_or_sent_while_one_whose_sync_failed_cannot_be_read(state, tmp_path) -> None:
    records, disk = await bound(state)
    await records.log_evidence(KIND, body(1))
    await records.settle_evidence()
    disk.failing = of_evidence("fsync_dir")
    with pytest.raises(OSError):
        await records.log_evidence(KIND, body(2))

    path = records._evidence_path(2)
    disk.failing = lambda step, at: step == "read" and at == path
    disk.ops.clear()
    for _ in range(2):
        with pytest.raises(UnreadableRecord):
            await records.log_evidence(KIND, body(3))
        with pytest.raises(UnreadableRecord):
            await records.ack_evidence(1)
        assert await sent(records, tmp_path) == []
    assert written(disk) == []

    disk.failing = lambda step, path: False
    disk.ops.clear()
    assert await records.log_evidence(KIND, body(3)) == 3
    before_next_write(records, disk.ops, 2, there=True)
    assert {one["id"] for one in await sent(records, tmp_path)} == {1, 2, 3}


async def test_no_entry_is_written_while_one_in_an_owed_directory_cannot_be_read(state, tmp_path) -> None:
    records, disk = await bound(state)
    await records.log_evidence(KIND, body(1))
    (state / "evidence").rename(tmp_path / "away")
    assert records.evidence() == []
    (tmp_path / "away").rename(state / "evidence")
    path = records._evidence_path(1)
    disk.failing = lambda step, at: step == "read" and at == path
    for _ in range(2):
        with pytest.raises(UnreadableRecord):
            await records.log_evidence(KIND, body(2))
        assert await sent(records, tmp_path) == []
    disk.failing = lambda step, path: False
    disk.ops.clear()
    assert await records.log_evidence(KIND, body(2)) == 2
    before_next_write(records, disk.ops, 1, there=True)


async def test_an_entry_that_reads_well_only_after_the_settling_is_not_sent_yet(state, tmp_path) -> None:
    """The settling could not read it, so it synced nothing of it."""
    records, disk = await bound(state)
    disk.failing = of_evidence("fsync_dir")
    with pytest.raises(OSError):
        await records.log_evidence(KIND, body(1))
    path = records._evidence_path(1)
    disk.failing = lambda step, at: step == "read" and at == path
    await records.settle_evidence()
    disk.failing = lambda step, path: False
    with pytest.raises(OSError):
        records.evidence(KIND, settled=True)
    await records.settle_evidence()
    assert [one["id"] for one in records.evidence(KIND, settled=True)] == [1]


@pytest.mark.parametrize("failing", ["settling", "acknowledging_again"])
async def test_a_failed_sync_with_no_entry_of_its_own_is_made_good_before_the_next_write(state, failing) -> None:
    records, disk = await bound(state)
    await records.log_evidence(KIND, body(1))
    await records.ack_evidence(1)
    if failing == "settling":
        records = WorkerRecords(state, fs=disk)  # which has not settled what was logged before it
    disk.failing = of_evidence("fsync_dir")
    with pytest.raises(OSError):
        await (records.settle_evidence() if failing == "settling" else records.ack_evidence(1))
    disk.failing = lambda step, path: False
    disk.ops.clear()
    assert await records.log_evidence(KIND, body(2)) == 2
    before_next_write(records, disk.ops, 1, there=True)


async def test_an_entry_found_at_the_next_id_is_made_durable_and_its_id_is_taken(state) -> None:
    records, disk = await bound(state)
    await records.log_evidence(KIND, body(1))
    path = Path(records._evidence_path(2))
    path.write_bytes(Path(records._evidence_path(1)).read_bytes().replace(b'"id":1', b'"id":2'))
    disk.ops.clear()
    assert await records.log_evidence(KIND, body(3)) == 3
    before_next_write(records, disk.ops, 2, there=True)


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


# ---- an entry whose record reads and whose body does not ----------------------------------------------

DAMAGE = {
    "invalid_json": '{"run":',
    "not_canonical": '{ "run":"run-2"}',
    "no_refusal": '{"command":"c-1"}',  # canonical, and no body of its kind
}


def damaged(records: WorkerRecords, identity: int, text: str) -> bytes:
    """Replace the body of the entry at `identity` alone by `text`; what its file held is returned."""
    path = Path(records._evidence_path(identity))
    good = path.read_bytes()
    record = codec.decode_canonical(good)
    path.write_bytes(codec.canonical_dumps({**record, "body": text}))
    return good


async def refusal(records: WorkerRecords) -> int:
    binding = {"run": "run-2", "epoch": 1, "assignment": "a-2", "kind": "note", "arguments": "{}", "principal": None}
    refused = {"command": "c-1", "logged": binding, "received": {**binding, "arguments": '{"n":1}'}}
    return await records.log_evidence(manifest.BINDING_REFUSAL_KIND, refused)


async def rejected(records: WorkerRecords) -> None:
    async with records.scan() as scan:
        assert scan.header().evidence == []
        with pytest.raises(ScanFailed):
            scan.snapshot()


@pytest.mark.parametrize("damage", DAMAGE)
async def test_an_owed_entry_whose_body_cannot_be_read_stops_every_write_and_sending(state, tmp_path, damage) -> None:
    """What a scan rejects is no successful reading, so it discharges nothing."""
    records, disk = await bound(state)
    await records.log_evidence(KIND, body(1))
    await records.settle_evidence()
    disk.failing = of_evidence("fsync_dir")
    with pytest.raises(OSError):
        await refusal(records)
    disk.failing = lambda step, path: False

    good = damaged(records, 2, DAMAGE[damage])
    disk.ops.clear()
    for _ in range(2):
        with pytest.raises(UnreadableRecord):
            await records.log_evidence(KIND, body(3))
        with pytest.raises(UnreadableRecord):
            await records.ack_evidence(1)
        with pytest.raises(UnreadableRecord):
            await records.ack_evidence(2)
        assert await sent(records, tmp_path) == []
        await rejected(records)
    assert written(disk) == [] and records.evidence_owed()

    Path(records._evidence_path(2)).write_bytes(good)
    disk.ops.clear()
    assert await records.log_evidence(KIND, body(3)) == 3
    before_next_write(records, disk.ops, 2, there=True)
    assert {one["id"] for one in await sent(records, tmp_path)} == {1, 2, 3}


@pytest.mark.parametrize("damage", DAMAGE)
async def test_after_a_scan_met_an_entry_with_a_damaged_body_nothing_is_sent(state, tmp_path, damage) -> None:
    """The entry was durable, and is of a kind that the ingestor does not send itself."""
    records, disk = await bound(state)
    await refusal(records)
    assert await records.log_evidence(KIND, body(2)) == 2
    await records.settle_evidence()
    good = damaged(records, 1, DAMAGE[damage])
    await rejected(records)
    for n in (3, 4):
        assert await sent(records, tmp_path) == []
        assert await records.log_evidence(KIND, body(n)) == n, "it does not stop the log"
    Path(records._evidence_path(1)).write_bytes(good)
    disk.ops.clear()
    assert {one["id"] for one in await sent(records, tmp_path, disk)} == {1, 2, 3, 4}
    steps = [(op.op, op.path) for op in disk.ops]
    assert steps.index(("fsync", records._evidence_path(1))) < steps.index(("sent", "2"))


@pytest.mark.parametrize("found", [False, True], ids=["not_met_before", "met_by_a_scan"])
async def test_the_ack_of_a_durable_entry_with_a_damaged_body_is_recorded(state, tmp_path, found) -> None:
    """Its body is not needed any more, and no `hello` judges that of an acknowledged entry."""
    records, _ = await bound(state)
    await refusal(records)
    await records.log_evidence(KIND, body(2))
    await records.settle_evidence()
    damaged(records, 1, DAMAGE["invalid_json"])
    if found:
        await rejected(records)
    await records.ack_evidence(1)
    for one in (records, WorkerRecords(state)):
        assert {entry["id"] for entry in await sent(one, tmp_path)} == {2}
        async with one.scan() as scan:
            assert [entry["id"] for entry in scan.snapshot().evidence] == [2]


async def test_after_a_scan_could_not_list_the_log_it_is_not_used_until_it_is_listed(state, tmp_path) -> None:
    records, _ = await bound(state)
    await records.log_evidence(KIND, body(1))
    await records.settle_evidence()
    other = state / "evidence" / "no-entry"
    other.write_bytes(b"")
    await rejected(records)
    for _ in range(2):
        assert await sent(records, tmp_path) == []
        with pytest.raises(ScanFailed):
            await records.log_evidence(KIND, body(2))
    other.unlink()
    assert {one["id"] for one in await sent(records, tmp_path)} == {1}
    assert await records.log_evidence(KIND, body(2)) == 2


# ---- only the path's status says that nothing is there --------------------------------------------


def gone(path: str) -> FileNotFoundError:
    return FileNotFoundError(errno.ENOENT, "No such file or directory", path)


def failing_after_the_open(
    patch: pytest.MonkeyPatch, disk: Disk, path: str, where: str, first=lambda: None
) -> None:
    """Every read of `path` opens the file and then fails with `ENOENT`, at `where`: for the content,
    `first` runs before it fails."""

    def is_it(fd: int) -> bool:
        return os.path.realpath(f"/proc/self/fd/{fd}") == os.path.realpath(path)

    if where == "seam":
        read = disk.read

        def refused(at: str) -> bytes:
            if at != path:
                return read(at)
            os.close(disk.open_read(at)[0])
            raise gone(at)

        patch.setattr(disk, "read", refused)
    elif where == "content":
        fdopen = os.fdopen

        class Unread:
            def __init__(self, fd: int, *args, **kwargs) -> None:
                self.held = fdopen(fd, *args, **kwargs)

            def __enter__(self):
                return self

            def __exit__(self, *exc) -> None:
                self.held.close()

            def read(self) -> bytes:
                first()
                raise gone(path)

        patch.setattr(os, "fdopen", lambda fd, *a, **kw: (Unread if is_it(fd) else fdopen)(fd, *a, **kw))
    else:
        fstat = os.fstat

        def status(fd: int):
            if is_it(fd):
                raise gone(path)
            return fstat(fd)

        patch.setattr(os, "fstat", status)


async def owed_entry(state: Path, records: WorkerRecords, disk: Disk, owed: str) -> int:
    """An entry whose file is there and whose sync failed: of the evidence directory, or of the state
    directory, which holds the new evidence directory. Its id is returned."""
    identity = 1
    if owed == "directory":
        await records.log_evidence(KIND, body(1))
        await records.settle_evidence()
        identity, disk.failing = 2, of_evidence("fsync_dir")
    else:
        disk.failing = lambda step, path: step == "fsync_dir" and path == str(state)
    with pytest.raises(OSError):
        await records.log_evidence(KIND, body(identity))
    disk.failing = lambda step, path: False
    assert Path(records._evidence_path(identity)).is_file() == (owed == "directory")
    if owed == "parent":  # the log writes no entry into such a directory itself: as it writes one
        text = codec.canonical_dumps(body(identity)).decode()
        write_record(records._evidence_path(identity), {"id": 1, "kind": KIND, "body": text, "acked": False}, disk)
    return identity


@pytest.mark.parametrize("first", ["allocation", "delivery"])
@pytest.mark.parametrize("owed", ["directory", "parent"])
@pytest.mark.parametrize("where", ["seam", "content", "status"])
async def test_an_owed_entry_whose_read_fails_as_absent_after_the_open_stops_ids_and_sending(
    state, tmp_path, where: str, owed: str, first: str
) -> None:
    records, disk = await bound(state)
    identity = await owed_entry(state, records, disk, owed)
    path = records._evidence_path(identity)
    with pytest.MonkeyPatch.context() as patch:
        failing_after_the_open(patch, disk, path, where)
        disk.ops.clear()
        for _ in range(2):
            with pytest.raises(UnreadableRecord):
                await records.log_evidence(KIND, body(7))
            with pytest.raises(UnreadableRecord):
                records.evidence(KIND, settled=True)
            assert await sent(records, tmp_path) == []
        assert written(disk) == [] and records.evidence_owed()

    disk.ops.clear()
    if first == "allocation":
        assert await records.log_evidence(KIND, body(7)) == identity + 1
        before_next_write(records, disk.ops, identity, there=True)
        upto = next(at for at, op in enumerate(disk.ops) if op.op == "write")
    else:
        assert identity in {one["id"] for one in await sent(records, tmp_path, disk)}
        synced_before_sent(records, disk.ops, identity)
        upto = next(at for at, op in enumerate(disk.ops) if op.op == "sent")
    steps = [(op.op, op.path) for op in disk.ops[:upto]]
    assert steps.index(("read", path)) < steps.index(("fsync_dir", str(state))), "the parent too"


async def test_an_entry_removed_while_it_is_read_is_unreadable_that_time(state, tmp_path) -> None:
    """The read failed on an opened file, so it says nothing of the path; the next one looks again."""
    records, disk = await bound(state)
    identity = await owed_entry(state, records, disk, "directory")
    path = records._evidence_path(identity)

    with pytest.MonkeyPatch.context() as patch:
        failing_after_the_open(patch, disk, path, "content", first=lambda: os.unlink(path))
        with pytest.raises(UnreadableRecord):
            await records.log_evidence(KIND, body(3))
    assert not Path(path).exists() and records.evidence_owed()


async def test_a_genuinely_absent_owed_entry_is_done_with_once_its_directory_is_synced(state, tmp_path) -> None:
    records, disk = await bound(state)
    identity = await owed_entry(state, records, disk, "directory")
    Path(records._evidence_path(identity)).unlink()

    (state / "evidence").rename(tmp_path / "away")
    await records.settle_evidence()
    assert records.evidence_owed(), "with no directory nothing was synced"
    (tmp_path / "away").rename(state / "evidence")

    disk.failing = of_evidence("fsync_dir")
    with pytest.raises(OSError):
        await records.settle_evidence()
    assert records.evidence_owed()
    disk.failing = lambda step, path: False
    disk.ops.clear()
    await records.settle_evidence()
    steps = [(op.op, op.path) for op in disk.ops]
    after = steps[steps.index(("read", records._evidence_path(identity))) :]
    assert ("fsync_dir", str(state / "evidence")) in after and ("fsync_dir", str(state)) in after
    assert not records.evidence_owed()
    assert {one["id"] for one in await sent(records, tmp_path)} == {1}
    assert await records.log_evidence(KIND, body(3)) == identity, "the next id is what disk says"


async def test_a_listing_that_fails_is_not_an_empty_log(state, tmp_path) -> None:
    records, disk = await bound(state)
    await records.log_evidence(KIND, body(1))
    await records.settle_evidence()
    listed = disk.list_dir

    def refused(directory: str) -> list[str]:
        if directory == str(state / "evidence"):
            raise OSError(errno.EIO, "no listing", directory)
        return listed(directory)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(disk, "list_dir", refused)
        async with records.scan() as scan:
            with pytest.raises(ScanFailed):
                scan.snapshot()
    assert [one["id"] for one in await sent(records, tmp_path)] == [1, 1]


async def test_no_id_is_taken_while_it_cannot_be_told_whether_the_next_one_is_free(state) -> None:
    records, disk = await bound(state)
    await records.log_evidence(KIND, body(1))
    await records.settle_evidence()
    path = records._evidence_path(2)
    status = disk.lstat

    def refused(at: str) -> os.stat_result:
        if at == path:
            raise OSError(errno.EIO, "no status", at)
        return status(at)

    disk.ops.clear()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(disk, "lstat", refused)
        with pytest.raises(OSError):
            await records.log_evidence(KIND, body(2))
    assert written(disk) == []
    assert await records.log_evidence(KIND, body(2)) == 2
