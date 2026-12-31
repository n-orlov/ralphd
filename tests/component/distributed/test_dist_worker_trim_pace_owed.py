"""What a failed step of a delayed trim leaves owed: before anything rests on the buffer it is read
again, and it and its directory are synced (``ralphd.testing.distfake.faults``).
"""

from __future__ import annotations

import errno
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.worker.records import WorkerRecords
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.counting import settled
from ralphd.testing.distfake.faults import EFFECTS, FaultingFilesystem
from tests.component.distributed.test_dist_worker_buffer_facts import RUN, Link, event, line
from tests.component.distributed.test_dist_worker_trim_pace import FIRST, encoded, usual
from tests.component.distributed.test_dist_worker_unreadable_faults import worker

pytestmark = pytest.mark.component

COUNT, KEPT_FROM = 600, FIRST + 400


async def owed(root: Path) -> tuple[WorkerRecords, FaultingFilesystem, str]:
    """A worker whose delayed trim put the new file in place and failed to sync the directory."""
    records, fs = await worker(root)
    await records.accept(manifests.assignment_frame(1))
    path = records._buffer_path(RUN, 1)
    Path(path).parent.mkdir()
    Path(path).write_bytes(encoded(usual(COUNT)))
    assert records.last_buffered(RUN, 1) == event(FIRST + COUNT - 1)
    directory = str(Path(path).parent)
    fs.failing = lambda step, where: (step, where) == ("fsync_dir", directory)
    start = len(fs.tried)
    await records.move_watermark(RUN, 1, KEPT_FROM)
    await settled(records)
    ran = fs.tried[start:]
    assert ran.index(("rename", path)) < ran.index(("fsync_dir", directory))
    fs.failing = lambda step, where: False
    assert Path(path).read_bytes() == encoded(usual(COUNT)[KEPT_FROM - FIRST :])
    assert path not in records._held and records.found_unreadable(again=False)
    return records, fs, path


def rests_on_the_buffer(op: tuple[str, str]) -> bool:
    """Whether `op` sends something, or changes the buffer or writes a new one."""
    step, where = op
    return step == "sent" or (step in EFFECTS and "/events/" in where)


async def look_up(records: WorkerRecords, fs: FaultingFilesystem) -> None:
    assert records.last_buffered(RUN, 1) == event(FIRST + COUNT - 1)


async def append(records: WorkerRecords, fs: FaultingFilesystem) -> None:
    await records.buffer_event(event(FIRST + COUNT))


async def acknowledge(records: WorkerRecords, fs: FaultingFilesystem) -> None:
    await records.move_watermark(RUN, 1, KEPT_FROM + 1)
    await settled(records)


async def send(records: WorkerRecords, fs: FaultingFilesystem) -> None:
    link = Link(records, sent=fs.sent, window=1)
    await link.welcome()
    assert link.events() == [KEPT_FROM + 1]


USES = {"look_up": look_up, "append": append, "acknowledge": acknowledge, "send": send}


def recovery_of(records: WorkerRecords, path: str) -> list[tuple[str, str]]:
    directory = str(Path(path).parent)
    return [("open_read", path), ("fsync", path), ("fsync_dir", directory)]


async def recovery(root: Path) -> list[tuple[str, str]]:
    """The operations of the recovery of that buffer, each once for each time it runs."""
    records, fs, path = await owed(root)
    start = len(fs.tried)
    records.last_buffered(RUN, 1)
    found = [(step, where.replace(str(root), "")) for step, where in fs.tried[start:]]
    wanted = [(step, where.replace(str(root), "")) for step, where in recovery_of(records, path)]
    assert [one for one in found if one in wanted] == wanted, found
    return found


@pytest.mark.parametrize("use", USES)
async def test_a_buffer_is_read_and_synced_again_before_it_is_used_after_a_failed_trim(tmp_path, use: str) -> None:
    ran = await recovery(tmp_path / "clean")
    assert {step for step, _ in ran} >= {"lstat", "open_read", "read_open", "open_append", "fsync", "fsync_dir"}
    for at, (step, where) in enumerate(ran):
        root = tmp_path / str(at)
        records, fs, path = await owed(root)
        fs.fail_once(step, f"{root}{where}", ran[: at + 1].count((step, where)), errno.EIO)
        start = len(fs.tried)
        with pytest.raises((OSError, UnreadableRecord)):
            records.last_buffered(RUN, 1)
        assert fs.failed is not None, (step, where)
        assert path not in records._held and records.found_unreadable(again=False), (step, where)
        assert not [one for one in fs.tried[start:] if one[0] in EFFECTS], (step, where)

        start = len(fs.tried)
        await USES[use](records, fs)
        ops = fs.tried[start:]
        ops = ops[: next((n for n, one in enumerate(ops) if rests_on_the_buffer(one)), len(ops))]
        order = [ops.index(one) for one in recovery_of(records, path)]
        assert order == sorted(order), (step, where, ops)
        assert line(FIRST + COUNT - 1) in Path(path).read_bytes()
