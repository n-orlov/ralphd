"""Between two `events` frames of one run, every other run and epoch with an event to send and room in
the window gets one (PRD C.1): the worker's real records and session, the link's acks by hand.

`Turns` keeps what was buffered and what was sent in one order, and judges every frame by the one rule:
no other run or epoch with an event still to send has been without a frame since this one's last.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec, frames
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.session import Session
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.counting import passes

pytestmark = pytest.mark.component

A, B, C = ("run-1", 1), ("run-2", 1), ("run-3", 1)


class Turns:
    def __init__(self, root: Path, *, window: int = 32) -> None:
        (root / "state").mkdir()
        self.records = WorkerRecords(root / "state")
        self.window = window
        self.unsent: dict[tuple[str, int], int] = {}  # events buffered that have no frame yet
        self.buffered: dict[tuple[str, int], int] = {}  # the last seq buffered
        self.sent: list[tuple[tuple[str, int], int]] = []  # of each `events` frame: run and epoch, seq
        self.unacked: list[int] = []
        self.session = Session(
            store=self.records, launches=None, send=self.send, node="node-a", identity="inst-a",
            clock=FakeClock(), retransmit_interval=5, window=window, read_event=lambda record: {},
        )

    async def start(self) -> None:
        await self.records.bind(manifests.CATALOGUE, 5)

    async def assign(self, key: tuple[str, int], n: int) -> None:
        run, epoch = key
        await self.records.accept({**manifests.assignment_frame(n), "run": run, "epoch": epoch})

    async def buffer(self, key: tuple[str, int], events: int) -> None:
        run, epoch = key
        for _ in range(events):
            seq = self.buffered[key] = self.buffered.get(key, 0) + 1
            self.unsent[key] = self.unsent.get(key, 0) + 1
            await self.records.buffer_event({
                "run": run, "epoch": epoch, "seq": seq, "device": "1", "inode": "2", "start": seq - 1,
                "end": seq, "sha256": "0" * 64, "chain": "0" * 64,
            })

    async def send(self, message: str) -> None:
        frame = codec.decode(message)
        self.unacked.append(frame["number"])
        key, seq = (frame["run"], frame["epoch"]), frame["events"][0]["seq"]
        before = [at for at, (of, _) in enumerate(self.sent) if of == key]
        if before:
            since = {of for of, _ in self.sent[before[-1] + 1 :]}
            waiting = {other for other, count in self.unsent.items() if count and other != key} - since
            assert not waiting, f"{key} sends again, and {waiting} had no frame since its last: {self.sent[-12:]}"
        assert seq == 1 + sum(of == key for of, _ in self.sent), "a run's events keep their order"
        self.sent.append((key, seq))
        self.unsent[key] -= 1

    async def handle(self, frame_type: str, **fields) -> None:
        await self.session.handle(frames.encode_frame(frame_type, link=1, attempt=1, **fields).decode())

    async def welcome(self) -> None:
        await self.handle(
            "welcome", version=frames.PROTOCOL_VERSION, catalogue=manifests.CATALOGUE, generation=5, positions=[]
        )

    async def ack(self, count: int) -> None:
        """A link ack of the `count` oldest frames."""
        numbers, self.unacked = self.unacked[:count], self.unacked[count:]
        await self.handle("link_ack", dispositions=[{"number": n, "disposition": "applied"} for n in numbers])

    async def drain(self, count: int, between=None) -> None:
        turn = passes(2000, "every frame is acknowledged")
        while self.unacked:
            next(turn)
            if between is not None:
                await between()
            await self.ack(count)
        assert not any(self.unsent.values()), self.unsent

    def count(self, key: tuple[str, int], since: int = 0) -> int:
        return sum(of == key for of, _ in self.sent[since:])


@pytest.mark.parametrize("acked", [1, 32], ids=["one_at_a_time", "a_window_at_a_time"])
async def test_two_long_runs_never_differ_by_more_than_one(tmp_path, acked: int) -> None:
    turns = Turns(tmp_path)
    await turns.start()
    await turns.assign(A, 1)
    await turns.assign(B, 2)
    await turns.buffer(A, 200)
    await turns.welcome()  # one of them has filled the window before the other has anything
    assert turns.count(A) == 32
    await turns.buffer(B, 120)
    since = len(turns.sent)
    await turns.drain(acked)
    both = 0
    for upto in range(since, len(turns.sent) + 1):
        a, b = (sum(of == key for of, _ in turns.sent[since:upto]) for key in (A, B))
        if a < 200 - 32 and b < 120:  # both still have some
            assert abs(a - b) <= 1, (upto, a, b)
            both += 1
    assert both > 200 and turns.count(A) == 200 and turns.count(B) == 120


async def test_a_run_added_while_the_backlog_drains_gets_its_turn(tmp_path) -> None:
    turns = Turns(tmp_path)
    await turns.start()
    await turns.assign(A, 1)
    await turns.assign(B, 2)
    await turns.buffer(A, 100)
    await turns.buffer(B, 100)
    await turns.welcome()
    for _ in range(10):
        await turns.ack(1)
    await turns.assign(C, 3)  # accepted and buffered after the link read the records
    await turns.buffer(C, 20)
    since = len(turns.sent)
    await turns.ack(1)
    assert turns.sent[since:] == [(C, 1)], "the first slot that is free is the new run's"
    await turns.drain(1)
    last = max(at for at, (of, _) in enumerate(turns.sent) if of == C)
    assert last - since <= 3 * 20, "one frame in three while all three have some"


@pytest.mark.parametrize("window", [1, 32])
async def test_a_run_whose_events_arrive_one_by_one_takes_its_turn(tmp_path, window: int) -> None:
    turns = Turns(tmp_path, window=window)
    await turns.start()
    for n, key in enumerate((A, B, C), 1):
        await turns.assign(key, n)
    await turns.buffer(A, 150)
    await turns.buffer(B, 150)
    await turns.welcome()
    arrivals = passes(2000, "the backlog is drained")
    waited: list[int] = []  # the frames between each event of C and its own frame

    async def one_of_c() -> None:
        next(arrivals)
        if turns.buffered.get(C, 0) == 40:
            return
        if turns.unsent.get(C):
            return
        await turns.buffer(C, 1)
        waited.append(len(turns.sent))

    await turns.drain(1, between=one_of_c)
    at = [index for index, (of, _) in enumerate(turns.sent) if of == C]
    assert len(at) == len(waited) == 40
    waits = [sent - arrived for sent, arrived in zip(at, waited, strict=True)]
    assert max(waits) <= 2, f"C waits for one frame of each of the others at most: {waits}"


async def test_an_earlier_epochs_events_take_turns_with_its_successors(tmp_path) -> None:
    earlier, later = ("run-1", 1), ("run-1", 2)
    turns = Turns(tmp_path)
    await turns.start()
    await turns.assign(earlier, 1)
    await turns.buffer(earlier, 80)
    await turns.assign(later, 2)
    await turns.buffer(later, 80)
    await turns.welcome()
    await turns.drain(1)
    assert turns.count(earlier) == turns.count(later) == 80
    assert {of for of, _ in turns.sent[:2]} == {earlier, later}
