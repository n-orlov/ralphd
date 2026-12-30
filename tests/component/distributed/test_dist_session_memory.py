"""What a session remembers of the events it sent is one position for each run and epoch, however many
event acks are missing (PRD A.5), and a frame it numbered is sent again until its link ack, also when
the watermark has passed its event (PRD B.5).

`Worker` is the worker's real records and session over buffers that are already there; the link's acks
and the controller's event acks are given by hand.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec, frames
from ralphd.dist.protocol.durable import Filesystem
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.session import Session
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.counting import passes, settled

pytestmark = pytest.mark.component

INTERVAL = 5
A, B, C = ("run-1", 1), ("run-1", 2), ("run-2", 1)


class Unsynced(Filesystem):
    """Syncs nothing: the records are written to be read, and no crash is tried."""

    def fsync(self, fd):
        pass

    def fsync_dir(self, directory):
        pass


def buffered(run: str, epoch: int, seq: int) -> dict:
    return {
        "run": run, "epoch": epoch, "seq": seq, "device": "1", "inode": "2", "start": seq - 1, "end": seq,
        "sha256": "0" * 64, "chain": "0" * 64,
    }


class Worker:
    read = staticmethod(codec.decode)  # of a frame that was sent
    line = staticmethod(codec.canonical_dumps)  # of an event of the backlog

    def __init__(self, root: Path, backlog: dict[tuple[str, int], int]) -> None:
        """`backlog` events are buffered for each run and epoch."""
        self.root, self.backlog = root, backlog
        self.clock = FakeClock()
        self.said: list[str] = []  # every frame, as it was sent
        self.unacked: list[int] = []  # the numbers of the `events` frames with no link ack
        self.events: list[tuple[tuple[str, int], int]] = []  # of each new `events` frame: run and epoch, seq
        self.numbered: set[str] = set()  # those frames, to tell one that is sent again
        self.on_send = lambda: None
        self.session: Session

    async def start(self) -> None:
        (self.root / "state" / "events").mkdir(parents=True)
        first = WorkerRecords(self.root / "state", fs=Unsynced())
        await first.bind(manifests.CATALOGUE, 5)
        for n, (run, epoch) in enumerate(sorted(self.backlog), 1):
            await first.accept({**manifests.assignment_frame(n), "run": run, "epoch": epoch})
            lines = (
                self.line(buffered(run, epoch, seq)) + b"\n"
                for seq in range(1, self.backlog[run, epoch] + 1)
            )
            Path(first._buffer_path(run, epoch)).write_bytes(b"".join(lines))
        self.records = WorkerRecords(self.root / "state", fs=Unsynced())
        for key in self.backlog:
            assert self.records.buffer(*key)[-1]["seq"] == self.backlog[key]  # which recovers it
        self.connect()

    def connect(self) -> None:
        self.session = Session(
            store=self.records, launches=None, send=self.send, node="node-a", identity="inst-a",
            clock=self.clock, retransmit_interval=INTERVAL, read_event=lambda record: {},
        )

    async def send(self, message: str) -> None:
        frame = self.read(message)
        self.said.append(message)
        if frame["type"] == "events" and message not in self.numbered:
            self.numbered.add(message)
            self.unacked.append(frame["number"])
            self.events.append(((frame["run"], frame["epoch"]), frame["events"][0]["seq"]))
        self.on_send()

    async def handle(self, frame_type: str, **fields) -> None:
        await self.session.handle(frames.encode_frame(frame_type, link=1, attempt=1, **fields).decode())

    async def welcome(self) -> None:
        await self.handle(
            "welcome", version=frames.PROTOCOL_VERSION, catalogue=manifests.CATALOGUE, generation=5, positions=[]
        )

    async def link_ack(self, numbers: list[int], disposition: str = "applied") -> None:
        self.unacked = [number for number in self.unacked if number not in numbers]
        await self.handle("link_ack", dispositions=[{"number": n, "disposition": disposition} for n in numbers])

    async def drain(self, count: int = 8) -> None:
        turn = passes(10_000, "every `events` frame has its link ack")
        while self.unacked:
            next(turn)
            await self.link_ack(self.unacked[:count])

    async def event_ack(self, key: tuple[str, int], position: int) -> None:
        await self.handle("event_ack", run=key[0], epoch=key[1], position=position, generation=5)

    async def interval(self) -> list[str]:
        """What is sent at the next retransmit interval."""
        before = len(self.said)
        self.clock.advance(INTERVAL)
        await asyncio.gather(*self.session._again)
        return self.said[before:]

    async def queried(self) -> list[tuple[str, int]]:
        """The runs and epochs asked about at the next interval."""
        said = [codec.decode(message) for message in await self.interval()]
        return [(one["run"], one["epoch"]) for one in said if one["type"] == "position_query"]


async def test_1000_events_whose_event_acks_are_lost_leave_one_position_per_run_and_epoch(tmp_path) -> None:
    worker = Worker(tmp_path, {A: 500, B: 300, C: 200})
    await worker.start()
    await worker.welcome()
    await worker.drain()
    assert len(worker.events) == 1000
    assert worker.session._uncovered == {A: 500, B: 300, C: 200}
    assert await worker.queried() == [A, B, C]
    await worker.event_ack(A, 499)  # which does not cover all that was applied
    assert worker.session._uncovered[A] == 500
    assert await worker.queried() == [A, B, C]
    await worker.event_ack(A, 500)
    await worker.event_ack(B, 300)
    assert worker.session._uncovered == {C: 200}
    assert await worker.queried() == [C]
    await worker.event_ack(C, 200)
    assert worker.session._uncovered == {} and await worker.interval() == []


async def test_a_refused_event_is_not_asked_after(tmp_path) -> None:
    worker = Worker(tmp_path, {A: 3})
    await worker.start()
    await worker.welcome()
    await worker.link_ack(worker.unacked[:], "refused")
    assert worker.session._uncovered == {} and await worker.interval() == []


async def test_the_position_kept_is_the_highest_applied_one(tmp_path) -> None:
    worker = Worker(tmp_path, {A: 3})
    await worker.start()
    await worker.welcome()
    first, second, third = worker.unacked
    await worker.link_ack([second])
    await worker.link_ack([first])  # the link ack of an earlier event, late
    await worker.event_ack(A, 1)
    assert await worker.queried() == [A], "event 2 is applied and not covered"
    await worker.link_ack([third], "refused")
    await worker.event_ack(A, 2)
    assert await worker.queried() == [], "a refused event makes no position"


async def test_an_event_covered_before_its_link_ack_is_not_asked_after(tmp_path) -> None:
    worker = Worker(tmp_path, {A: 3})
    await worker.start()
    await worker.welcome()
    await worker.event_ack(A, 3)
    await worker.link_ack(worker.unacked[:])
    assert worker.session._uncovered == {} and await worker.queried() == []


async def test_numbered_frames_are_sent_again_while_the_watermark_passes_their_events(tmp_path) -> None:
    worker = Worker(tmp_path, {A: 600})
    await worker.start()
    buffer = Path(worker.records._buffer_path(*A))
    size = buffer.stat().st_size
    assert size > 64 * 1024  # trimmed later, by a task of its own
    await worker.welcome()
    framed = list(worker.said)  # their link acks are lost
    assert [seq for _, seq in worker.events] == list(range(1, 33))

    await worker.event_ack(A, 10)
    assert await worker.interval() == framed, "byte for byte, those the watermark has passed too"
    await worker.event_ack(A, 400)  # more than half of the file, and beyond every event that has a frame
    await settled(worker.records)  # the delayed trim is in place
    assert buffer.stat().st_size < size / 2
    assert await worker.interval() == framed
    assert await worker.interval() == framed

    numbers = worker.unacked[:]
    for number in numbers:
        await worker.link_ack([number])
    assert not set(numbers) & set(worker.session._unacked), "they left the window"
    assert [seq for _, seq in worker.events[32:]] == list(range(401, 433))
    assert not set(await worker.interval()) & set(framed)
    await worker.drain()
    assert [seq for _, seq in worker.events] == [*range(1, 33), *range(401, 601)]

    worker.session.close()
    worker.unacked, worker.events = [], []
    worker.connect()  # the next link of the same process
    await worker.welcome()
    assert [seq for _, seq in worker.events] == list(range(401, 433)), "none below the watermark gets a frame"
