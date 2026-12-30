"""A report's launcher query holds back only its report (PRD A.3, C.2): one without an answer is made
again at the next retransmission interval and at no acknowledgement, one still open is neither made
again nor in the way of the timer, and one that answers a session that is over is worth nothing. A real
worker's records, session and ingestor; the test is the controller.
"""

from __future__ import annotations

import asyncio
from collections import Counter

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec, frames
from ralphd.dist.worker.ingest import Ingestor
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.session import Session
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.counting import passes
from ralphd.testing.distfake.launcher_answers import reply

pytestmark = pytest.mark.component

INTERVAL = 5
UNANSWERED = 10  # finished runs the launcher cannot answer for
ACKS = 100
EVENTS = 100  # of the live run: enough for every link ack to make room for one more


class Worker:
    """A welcomed link and the worker's ingestor. A query for a finished run fails while its run is in
    `unable`, and is held open while there is a gate for it in `held`."""

    def __init__(self, root) -> None:
        (root / "state").mkdir()
        (root / "runs").mkdir()
        self.records = WorkerRecords(root / "state")
        self.clock = FakeClock()
        self.sent: list[dict] = []
        self.asked: list[str] = []  # the finished assignments the launcher was asked for
        self.unable: set[str] = set()  # runs
        self.held: dict[str, asyncio.Event] = {}  # by run
        self.cancelled: list[str] = []
        self.stubborn = False  # a held query answers although it was cancelled
        self.woken = False
        self.live = ""  # the run that has events and no end
        self.session = Session(
            store=self.records, launches=None, send=self.send, node="node-a", identity="inst-a",
            clock=self.clock, retransmit_interval=INTERVAL, read_launcher=self.query,
            read_event=lambda event: {"n": event["seq"]}, handled=self.wake,
        )
        self.ingestor = Ingestor(
            store=self.records, query=self.query, report=self.session.report, run_root=root / "runs",
            clock=self.clock, buffered=self.session.publish,
        )

    def wake(self) -> None:
        self.woken = True

    async def send(self, message: str) -> None:
        self.sent.append(codec.decode(message))

    async def query(self, run: str, assignment: str) -> dict:
        if run == self.live:
            return reply("none")
        self.asked.append(assignment)
        if run in self.unable:
            raise OSError("the launcher cannot answer")
        if (gate := self.held.get(run)) is not None:
            try:
                await gate.wait()
            except asyncio.CancelledError:
                self.cancelled.append(assignment)
                if not self.stubborn:
                    raise
                await gate.wait()
        return reply("exited", outcome="succeeded", evidence="child")

    async def handle(self, frame_type: str, **fields) -> None:
        await self.session.handle(frames.encode_frame(frame_type, link=1, attempt=1, **fields).decode())

    async def welcome(self) -> None:
        await self.handle(
            "welcome", version=frames.PROTOCOL_VERSION, catalogue=manifests.CATALOGUE, generation=5, positions=[]
        )

    async def finished(self, n: int) -> str:
        await self.records.accept(manifests.assignment_frame(n))
        done = {"assignment": f"a-{n}", "epoch": 1, "outcome": "succeeded", "evidence": "child", "final": 0}
        await self.records.finish(f"a-{n}", done)
        return f"run-{n}"

    async def backlog(self, n: int, events: int) -> str:
        await self.records.accept(manifests.assignment_frame(n))
        self.live = f"run-{n}"
        for seq in range(1, events + 1):
            await self.records.buffer_event({
                "run": self.live, "epoch": 1, "seq": seq, "device": "1", "inode": "2", "start": seq - 1,
                "end": seq, "sha256": "0" * 64, "chain": "0" * 64,
            })
        return self.live

    async def idle(self, *, open_queries: int = 0) -> None:
        """Until nothing the worker started still runs but `open_queries` held queries, and the
        ingestor has made each look it was woken for."""
        for _ in passes(1000, "the worker is idle"):
            for _ in range(5):
                await asyncio.sleep(0)
            if self.woken:
                self.woken = False
                await self.ingestor.ingest()
            elif not self.session._again:
                assert (getattr(self.session, "_asking", None) is not None) == bool(open_queries)
                return

    async def interval(self, *, open_queries: int = 0) -> None:
        self.clock.advance(INTERVAL)
        await self.idle(open_queries=open_queries)

    def events(self) -> list[dict]:
        return [one for one in self.sent if one["type"] == "events"]

    def reported(self) -> list[str]:
        return [one["tuple"]["assignment"] for one in self.sent if one["type"] == "finished"]

    async def link_ack(self, frame: dict) -> None:
        await self.handle("link_ack", dispositions=[{"number": frame["number"], "disposition": "applied"}])

    async def event_ack(self, position: int) -> None:
        await self.handle("event_ack", run=self.live, epoch=1, position=position, generation=6)


@pytest.fixture
async def worker(tmp_path):
    found = Worker(tmp_path)
    await found.records.bind(manifests.CATALOGUE, 5)
    yield found
    found.session.close()


async def test_no_acknowledgement_asks_a_query_that_failed_again_and_the_interval_does(worker) -> None:
    runs = [await worker.finished(n) for n in range(1, UNANSWERED + 1)]
    await worker.backlog(UNANSWERED + 1, EVENTS)
    worker.unable = set(runs)
    await worker.welcome()
    await worker.idle()
    at_the_welcome = Counter(worker.asked)
    worker.asked.clear()

    for k in range(ACKS // 2):
        await worker.link_ack(worker.events()[k])
        await worker.idle()
        await worker.event_ack(k + 1)
        await worker.idle()

    assert worker.asked == [], "no acknowledgement asks the launcher"
    assert at_the_welcome == {f"a-{n}": 1 for n in range(1, UNANSWERED + 1)}
    assert len(worker.events()) == 32 + ACKS // 2, "each link ack made room for an event"
    assert worker.records.watermark(worker.live, 1) == ACKS // 2
    await worker.interval()
    assert Counter(worker.asked) == {f"a-{n}": 1 for n in range(1, UNANSWERED + 1)}

    worker.unable.clear()
    worker.asked.clear()
    await worker.interval()
    assert sorted(worker.reported()) == sorted(worker.asked) == sorted(f"a-{n}" for n in range(1, UNANSWERED + 1))


async def test_a_failed_query_of_one_run_beside_an_open_one_of_another(worker) -> None:
    failing, open_ = await worker.finished(1), await worker.finished(2)
    live = await worker.backlog(3, 40)
    worker.unable, worker.held = {failing}, {open_: asyncio.Event()}
    await worker.welcome()
    await worker.idle(open_queries=1)
    assert worker.asked == ["a-1", "a-2"]

    for k in range(8):
        await worker.link_ack(worker.events()[k])
        await worker.event_ack(k + 1)
        await worker.idle(open_queries=1)
    for _ in range(3):
        await worker.interval(open_queries=1)

    assert worker.asked == ["a-1", "a-2"] and not worker.cancelled, "one thing is asked at a time"
    assert [one["events"][0]["seq"] for one in worker.events()][:40] == list(range(1, 41)) and live
    assert not worker.reported()

    worker.unable.clear()
    worker.held.pop(open_).set()
    await worker.idle()
    assert worker.reported() == ["a-2", "a-1"] and worker.asked == ["a-1", "a-2", "a-1"]


async def test_the_timer_repeats_frames_and_asks_positions_while_a_query_is_open(worker) -> None:
    held = await worker.finished(1)
    live = await worker.backlog(2, 3)
    worker.held = {held: asyncio.Event()}
    await worker.welcome()
    await worker.idle(open_queries=1)
    first, second, third = worker.events()
    await worker.link_ack(first)  # applied, and no event ack covers it
    await worker.idle(open_queries=1)

    for _ in range(3):
        worker.sent.clear()
        await worker.interval(open_queries=1)
        assert worker.sent[:2] == [second, third]
        assert [(one["type"], one["run"]) for one in worker.sent[2:]] == [("position_query", live)]

    assert worker.asked == ["a-1"] and not worker.cancelled


@pytest.mark.parametrize("ended", ["closed", "connection_gone"])
async def test_a_late_answer_to_a_session_that_is_over_causes_no_frame(worker, ended: str) -> None:
    run = await worker.finished(1)
    gate = worker.held[run] = asyncio.Event()
    worker.stubborn = True  # the answer comes whatever is done with the query
    await worker.welcome()
    await worker.idle(open_queries=1)
    query = worker.session._asking[1]

    if ended == "closed":
        worker.session.close()
    else:
        worker.session.over = lambda: True
    before = len(worker.sent), worker.session._number
    gate.set()
    await asyncio.wait([query])
    await worker.idle()

    assert (len(worker.sent), worker.session._number) == before and not worker.reported()
    await worker.session.publish()
    assert (len(worker.sent), worker.session._number) == before


@pytest.mark.parametrize("how", ["close", "let_go"])
async def test_the_end_of_a_link_cancels_its_open_query(worker, how: str) -> None:
    run = await worker.finished(1)
    worker.held = {run: asyncio.Event()}
    await worker.welcome()
    await worker.idle(open_queries=1)
    query = worker.session._asking[1]

    if how == "let_go":
        worker.session.over = lambda: True  # the connection is gone, and `close` is still to come
    getattr(worker.session, how)()
    await asyncio.wait([query])
    await worker.idle()

    assert query.cancelled() and worker.cancelled == ["a-1"] and not worker.reported()
