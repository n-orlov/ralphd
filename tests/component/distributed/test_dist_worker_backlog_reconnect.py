"""A backlog of 1000 events survives a reconnect (PRD B.4, B.5, B.6): the events are committed once and
in order, the buffer is read a fixed number of times, a watermark never moves down and one ahead of the
controller is still refused. Event acks that are all lost cost no event.

The worker and its controller are those of ``test_dist_worker_backlog``.
"""

from __future__ import annotations

import os

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import links
from ralphd.dist.protocol import frames
from ralphd.dist.protocol.durable import Filesystem
from ralphd.dist.worker.scan import Scanner
from ralphd.testing.distfake import manifests
from tests.component.distributed.test_dist_worker_backlog import LONG, Backed
from tests.component.distributed.test_dist_worker_looks import RETRANSMIT
from tests.component.distributed.test_dist_worker_trim_crashes import Held

pytestmark = pytest.mark.component

RUN = "run-1"
# how often the buffer, at the size it has at the reconnect, is read from the reconnect until every
# event is committed: by the scan of the `hello`, forward by the sending, and by the trims on the way
READS = 6


class Reads(Filesystem):
    """The bytes read of each file."""

    def __init__(self) -> None:
        self.of: dict[str, int] = {}
        self._open: dict[int, str] = {}

    def open_read(self, path: str) -> tuple[int, os.stat_result]:
        fd, status = super().open_read(path)
        self._open[fd] = path
        return fd, status

    def read_open(self, fd: int) -> bytes:
        return self._counted(fd, super().read_open(fd))

    def read_range(self, fd: int, start: int, stop: int) -> bytes:
        return self._counted(fd, super().read_range(fd, start, stop))

    def _counted(self, fd: int, data: bytes) -> bytes:
        path = self._open[fd]
        self.of[path] = self.of.get(path, 0) + len(data)
        return data


@pytest.fixture
async def backed(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "fsync", lambda fd: None)  # thousands of appends: durability is not asked
    found = Backed(tmp_path, monkeypatch)
    yield found
    await found.stop()


async def ingested(backed: Backed, reads: Filesystem | None = None) -> None:
    """A serving worker with no link yet that has buffered the whole history of its run."""
    backed.assigned(1)
    records = await backed.open(reads or Filesystem())
    await records.bind(manifests.CATALOGUE, 5)
    await records.accept(manifests.assignment_frame(1))
    backed.ran(1, LONG)
    await backed.serve()
    assert len(backed.records.buffer(RUN, 1)) == LONG


def buffered(backed: Backed) -> list[int]:
    return [record["seq"] for record in backed.records.buffer(RUN, 1)]


def size(backed: Backed) -> int:
    return os.path.getsize(backed.records._buffer_path(RUN, 1))


async def until_cut(backed: Backed, watermark: int, committed: int) -> None:
    """A link on which the controller commits up to `committed` and the worker hears of no position
    past `watermark`. It is cut once that is committed, with what is on its way."""
    backed.lost = lambda frame: frame["type"] == "event_ack" and frame["position"] > watermark
    backed.severed = lambda: backed.cursor(1) >= committed
    await backed.link()
    await backed.until(backed.pumping.done, f"event {committed} is committed")
    await backed.cut()
    backed.lost, backed.severed = lambda frame: False, lambda: False
    await backed.settled()  # a trim that the last acks made due


@pytest.mark.parametrize("welcomed", ["at_the_watermark", "above_it"])
@pytest.mark.parametrize("trimmed", [True, False], ids=["trimmed", "untrimmed"])
async def test_a_reconnect_with_a_backlog_commits_each_event_once_and_reads_the_buffer_a_fixed_number_of_times(
    backed: Backed, trimmed: bool, welcomed: str
) -> None:
    reads = Reads()
    await ingested(backed, reads)
    watermark = 700 if trimmed else 100  # past half of the buffer, or far short of it
    committed = watermark if welcomed == "at_the_watermark" else watermark + 100
    await until_cut(backed, watermark, committed)
    assert backed.records.watermark(RUN, 1) == watermark
    assert backed.cursor(1) == committed
    assert buffered(backed) == list(range(watermark if trimmed else 1, LONG + 1))

    before, reads.of = size(backed), {}
    path = backed.records._buffer_path(RUN, 1)
    sent = len(backed.sent)
    await backed.link()
    await backed.settled()

    events = [one["seq"] for frame in backed.sent[sent:] if frame["type"] == "events" for one in frame["events"]]
    assert events == list(range(committed + 1, LONG + 1))
    assert backed.committed(1) == list(enumerate(backed.emitted(1), 1)) and len(backed.committed(1)) == LONG
    assert backed.cursor(1) == LONG and backed.verdicts() == {RUN: LONG}
    assert backed.records.watermark(RUN, 1) == LONG and buffered(backed) == [LONG]
    assert not backed.plane.rows("SELECT * FROM holds") and not backed.plane.rows("SELECT * FROM stop")
    assert before <= reads.of[path] <= READS * before, reads.of[path] / before


async def test_a_watermark_above_the_controllers_position_is_refused(backed: Backed) -> None:
    await ingested(backed)
    await until_cut(backed, 100, 100)
    await backed.records.move_watermark(RUN, 1, 101, 5)  # the catalogue is behind what was acknowledged

    scanner = Scanner(
        store=backed.records, bind=backed.launcher.bind, query=backed.launcher.query, run_root=backed.runs,
        node="node-a", identity="inst-a", clock=backed.clock,
    )
    said: list[str] = []

    async def dialled(attempt: int) -> int:
        return attempt

    async def say(message: str) -> None:
        said.append(message)

    scanned = await scanner.hello(await backed.records.dial(dialled), say)
    assert scanned.failed is None, scanned.failed
    admission, link = links.accept_hello(backed.plane.controller, backed.plane.ledger, said[0], Held())

    assert admission.outcome != "admitted" and link is None, admission
    assert [row[0] for row in backed.plane.rows("SELECT cause FROM stop")] == ["watermark_ahead"]
    assert backed.cursor(1) == 100


async def test_a_stale_lower_welcome_moves_no_watermark_down(backed: Backed) -> None:
    await ingested(backed)
    await until_cut(backed, 700, 700)
    held = buffered(backed)
    assert held[0] == 700

    await backed.records.next_attempt()
    sent = len(backed.sent)
    backed.session = backed.factory(backed.send)
    stale = frames.encode_frame(
        "welcome", link=1, attempt=backed.records.attempt(), version=frames.PROTOCOL_VERSION,
        catalogue=manifests.CATALOGUE, generation=5, positions=[{"run": RUN, "epoch": 1, "position": 10}],
    )
    await backed.session.handle(stale.decode())

    assert backed.records.watermark(RUN, 1) == 700 and buffered(backed) == held
    events = [one["seq"] for frame in backed.sent[sent:] if frame["type"] == "events" for one in frame["events"]]
    assert events and events[0] == 701, "what is at or below the watermark gets no new frame"


async def test_events_whose_event_acks_are_all_lost_are_committed_once_when_the_acks_return(
    backed: Backed,
) -> None:
    await ingested(backed)
    backed.lost = lambda frame: frame["type"] == "event_ack"
    await backed.link()
    await backed.settled()

    assert backed.events_sent == {RUN: LONG}, "link acks made room for each, and none was sent again"
    assert backed.cursor(1) == LONG
    assert backed.records.watermark(RUN, 1) == 0 and len(buffered(backed)) == LONG

    backed.lost = lambda frame: False
    backed.clock.advance(RETRANSMIT)  # the worker asks after what is applied and not covered
    await backed.settled()

    assert backed.records.watermark(RUN, 1) == LONG and buffered(backed) == [LONG]
    assert backed.events_sent == {RUN: LONG}
    assert backed.committed(1) == list(enumerate(backed.emitted(1), 1)) and len(backed.committed(1)) == LONG
    assert backed.verdicts() == {RUN: LONG}
    assert not backed.plane.rows("SELECT * FROM holds") and not backed.plane.rows("SELECT * FROM stop")
