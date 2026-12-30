"""After a wait of the sending path, a session whose link is over or replaced takes no number and hands
nothing over (PRD C.1). The link ends at each of the four waits: the session's own lock, a write to the
records, the hand-over of a frame and a launcher query.

It ends in two ways: the session is closed, as one that a new link replaces is, or its connection is
gone before anyone has closed it.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec, frames
from ralphd.dist.worker.ingest import HistoryUnavailable
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.session import Session
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.launcher_answers import reply

pytestmark = pytest.mark.component

ENDS = ("closed", "connection_gone")


def event(run: str, seq: int) -> dict:
    return {
        "run": run, "epoch": 1, "seq": seq, "device": "1", "inode": "2", "start": seq - 1, "end": seq,
        "sha256": "0" * 64, "chain": "0" * 64,
    }


class Worker:
    """A welcomed link with nothing to send yet; `ready` then gives it events of two runs and a report
    that is due."""

    def __init__(self, root: Path, how: str) -> None:
        (root / "state").mkdir()
        self.records = WorkerRecords(root / "state")
        self.how = how
        self.sent: list[dict] = []
        self.asked: list[str] = []
        self.lost = False
        self.handing = lambda: asyncio.sleep(0)  # what the hand-over of a frame waits for
        self.answering = lambda: None  # told while a launcher query is open
        self.session = Session(
            store=self.records, launches=None, send=self.send, node="node-a", identity="inst-a",
            clock=FakeClock(), retransmit_interval=5, read_event=self.read, read_launcher=self.query,
        )

    async def send(self, message: str) -> None:
        self.sent.append(codec.decode(message))
        await self.handing()

    def read(self, record) -> dict:
        if self.lost:
            raise HistoryUnavailable("source_missing")
        return {}

    async def query(self, run: str, assignment: str) -> dict:
        self.asked.append(assignment)
        self.answering()
        return reply("exited", outcome="succeeded", evidence="child")

    def end(self) -> None:
        if self.how == "closed":
            self.session.close()
        else:
            self.session.over = lambda: True

    async def start(self) -> None:
        await self.records.bind(manifests.CATALOGUE, 5)
        welcome = frames.encode_frame(
            "welcome", link=1, attempt=1, version=frames.PROTOCOL_VERSION, catalogue=manifests.CATALOGUE,
            generation=5, positions=[],
        )
        await self.session.handle(welcome.decode())

    async def ready(self, *, report: bool = True) -> None:
        for n in (1, 2, 3):
            await self.records.accept(manifests.assignment_frame(n))
        for run in ("run-1", "run-2"):
            for seq in (1, 2, 3):
                await self.records.buffer_event(event(run, seq))
        if report:
            done = {"assignment": "a-3", "epoch": 1, "outcome": "succeeded", "evidence": "child", "final": 0}
            await self.records.finish("a-3", done)

    async def over_for_good(self, frames_before: int, number: int) -> None:
        """Nothing was numbered or handed over since, by this call or by a later one."""
        await self.session.publish()
        assert len(self.sent) == frames_before, self.sent[frames_before:]
        assert self.session._number == number


@pytest.fixture(params=ENDS)
async def worker(tmp_path, request) -> Worker:
    found = Worker(tmp_path, request.param)
    await found.start()
    return found


async def test_a_link_that_ends_while_the_sessions_lock_is_awaited(worker) -> None:
    await worker.ready()
    async with worker.session._publishing:
        waiting = asyncio.ensure_future(worker.session.publish())
        await asyncio.sleep(0)
        assert not waiting.done() and not worker.sent
        worker.end()
    await waiting
    assert not worker.asked
    await worker.over_for_good(0, 0)


async def test_a_link_that_ends_while_a_record_is_written(worker) -> None:
    """A history that is lost is logged before it is reported, and the link ends during that write."""
    await worker.ready()
    worker.lost = True
    write, logged = worker.records.log_evidence, []

    async def written_and_ended(kind, body):
        found = await write(kind, body)
        logged.append(found)
        worker.end()
        return found

    worker.records.log_evidence = written_and_ended
    await worker.session.publish()
    assert len(logged) == 1 and not worker.asked
    await worker.over_for_good(0, 0)


async def test_a_link_that_ends_while_a_frame_is_handed_over(worker) -> None:
    await worker.ready()
    handed, taken = asyncio.Event(), asyncio.Event()

    async def held() -> None:
        handed.set()
        await taken.wait()

    worker.handing = held
    publishing = asyncio.ensure_future(worker.session.publish())
    await handed.wait()
    worker.end()
    taken.set()
    await publishing
    assert [one["type"] for one in worker.sent] == ["events"] and not worker.asked, "no query either"
    await worker.over_for_good(1, 1)


async def test_a_link_that_ends_while_the_launcher_is_asked(worker) -> None:
    await worker.ready()
    worker.answering = worker.end
    await worker.session.publish()
    assert worker.asked == ["a-3"] and "finished" not in [one["type"] for one in worker.sent]
    await worker.over_for_good(len(worker.sent), len(worker.sent))


async def test_the_four_waits_are_met_on_a_link_that_stands(worker) -> None:
    """The control: the same worker, left alone, sends all of it."""
    await worker.ready()
    await worker.session.publish()
    assert sorted(one["type"] for one in worker.sent) == ["events"] * 6 + ["finished"]
