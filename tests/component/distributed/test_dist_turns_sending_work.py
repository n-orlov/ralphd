"""Choosing the next run to send reads no assignment record (PRD C.1, A.1): the work of a link ack and
of one more buffered event, on a link that has reported its finished runs, is the same with 10 and with
1000 of them. The one record that is read for each `events` frame is that of the run chosen, for the
frame to rest on; where the window has no room, nothing is chosen and nothing read.

The work is counted through the filesystem seam; set-up and what the welcome reads are not counted.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec, frames
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.session import Session
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.counting import CountingFilesystem, counted, passes
from ralphd.testing.distfake.launcher_answers import reply

pytestmark = pytest.mark.component

SIZES = (10, 1000)
LIVE = ("run-1", "run-2")  # their ids have the same width at both sizes


class Counting(CountingFilesystem):
    """Keeps which files were opened; syncs nothing, so that a thousand runs are set up in time."""

    def __init__(self) -> None:
        super().__init__()
        self.opened: list[str] = []

    def open_read(self, path):
        self.opened.append(path)
        return super().open_read(path)

    def fsync(self, fd):
        self.work["files_synced"] += 1

    def fsync_dir(self, directory):
        self.work["directories_synced"] += 1


def event(run: str, seq: int) -> dict:
    return {
        "run": run, "epoch": 1, "seq": seq, "device": "1", "inode": "2", "start": 1000 + seq, "end": 1001 + seq,
        "sha256": "0" * 64, "chain": "0" * 64,
    }


async def set_up(root: Path, finished: int) -> tuple[WorkerRecords, Counting]:
    """Two live runs with a backlog, and `finished` runs whose last event is committed."""
    (root / "state").mkdir(parents=True)
    fs = Counting()
    records = WorkerRecords(root / "state", fs=fs)
    await records.bind(manifests.CATALOGUE, 5)
    for run in LIVE:
        n = int(run[-1])
        await records.accept({**manifests.assignment_frame(n), "run": run})
        for seq in range(1, 61):
            await records.buffer_event(event(run, seq))
    for n in range(10_000, 10_000 + finished):
        run, assignment = f"run-{n}", f"a-{n}"
        await records.accept(manifests.assignment_frame(n))
        await records.buffer_event(event(run, 1))
        await records.move_watermark(run, 1, 1)
        await records.finish(
            assignment,
            {"assignment": assignment, "epoch": 1, "outcome": "succeeded", "evidence": "child", "final": 1},
        )
    return records, fs


async def measured(root: Path, finished: int) -> tuple[Counter, Counter, list[str], list[str], int]:
    records, fs = await set_up(root, finished)
    sent: list[dict] = []
    unacked: list[int] = []

    async def send(message: str) -> None:
        sent.append(codec.decode(message))
        unacked.append(sent[-1]["number"])

    async def query(run: str, assignment: str) -> dict:
        return reply("exited", outcome="succeeded", evidence="child")

    session = Session(
        store=records, launches=None, send=send, node="node-a", identity="inst-a", clock=FakeClock(),
        retransmit_interval=5, read_event=lambda record: {}, read_launcher=query,
    )

    async def handle(frame_type: str, **fields) -> None:
        await session.handle(frames.encode_frame(frame_type, link=1, attempt=1, **fields).decode())

    async def ack(numbers: list[int]) -> None:
        unacked[:] = [n for n in unacked if n not in set(numbers)]
        await handle("link_ack", dispositions=[{"number": n, "disposition": "applied"} for n in numbers])

    await handle(
        "welcome", version=frames.PROTOCOL_VERSION, catalogue=manifests.CATALOGUE, generation=5, positions=[]
    )
    assert sum(one["type"] == "finished" for one in sent) == finished
    await ack([one["number"] for one in sent if one["type"] == "finished"])

    fs.opened.clear()
    before = len(sent)
    with counted(fs) as ack_work:
        await ack(unacked[:8])
    assert [one["type"] for one in sent[before:]] == ["events"] * 8
    reads = [path for path in fs.opened if "/assignments/" in path]
    chosen = [records._assignment_path(one["assignment"]) for one in sent[before:]]
    assert reads == chosen and len(set(chosen)) == 2, "the record of each frame's own run, and no other"
    fs.opened.clear()
    with counted(fs) as append_work:
        await records.buffer_event(event(LIVE[0], 61))
        await session.publish()
    assert len(sent) == before + 8, "the window is full"
    unasked = [path for path in fs.opened if "/assignments/" in path]

    turn = passes(1000, "every event is sent")
    while unacked:
        next(turn)
        await ack(unacked[:8])
    events = sum(one["type"] == "events" for one in sent)
    return ack_work, append_work, [Path(path).name for path in reads], unasked, events


async def test_the_next_run_is_chosen_without_a_record_at_10_and_1000_finished_runs(tmp_path) -> None:
    few, many = [await measured(tmp_path / str(size), size) for size in SIZES]
    assert few[2] == many[2] and few[3] == many[3] == [], "nothing is read to choose a run"
    assert few[0] == many[0] and few[1] == many[1], (few[:2], many[:2])
    assert few[0]["files_opened"] and few[4] == many[4] == 121
