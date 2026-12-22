"""Event delivery between real processes: across kills with SIGKILL, over a link that loses frames
and stays up, and from a torn or replaced file (PRD B.1, E.5).

The controller, the worker, the launcher and the engine are real processes; the link runs through the
frame relay. The engine emits no further than the test lets it, so a test says how far the stream has
come when a process dies, and a killed process is stopped first at one of these points, each a named
barrier only the process that reaches it writes:

* ``committed_<seq>``: the controller has committed the event and sent no ``event_ack`` for it;
* ``sent_<seq>``: the worker has sent the event and read no answer;
* ``before_fsync_<seq>``, ``after_fsync_<seq>``: the worker has appended the event's buffer record and
  is about to make it durable, or just has, and has not sent the event;
* ``torn_mid_record_<seq>``, ``torn_newline_<seq>``: the worker has appended part of that record.

Two more points alter what a process does: ``skip_<seq>`` has the worker send that event of the first
run one position past its own, and while the FIFO ``tear`` is there the engine writes its next line in
two halves, the second once the test opens the FIFO.

Each worker process keeps a journal of the reads of its ingestion, of the buffer records it appends
and of the events it sends, in the order it does them.

Run as a program, this module is the controller (``controller <dir> <point> <config>``), the worker
(``worker <dir> <point>``) or the engine (``engine <dir> <point> <launch argument>``). The launcher is
that of ``test_dist_redelivery_processes``.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import os
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.protocol import codec, engine_records, frames, transport
from ralphd.dist.protocol.clock import SystemClock
from ralphd.dist.protocol.durable import Filesystem
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.ingest import Ingestor
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.worker import Worker
from ralphd.testing.distfake import children as fake
from ralphd.testing.distfake.engine import FakeEngine
from ralphd.testing.distfake.proxy import Data, Match, of_type
from tests.component.distributed.test_dist_ledger_barriers import Node, node
from tests.component.distributed.test_dist_redelivery_processes import FAULTED, HEALTHY, Armed, Quick, lines
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

MODULE = [sys.executable, "-m", "tests.component.distributed.test_dist_events_processes"]

EVENTS = 20
# the engine holds after its last event, so it stays live to the end of a test
SCRIPT = {"events": EVENTS, "hold_at": EVENTS, "hold_timeout": 600}
ALLOWED = "allowed"  # how far the engine may emit
JOURNAL = "journal"
TEAR = "tear"


# --- the processes ----------------------------------------------------------------------------------


class Tearing(Filesystem):
    """The engine's filesystem: while the FIFO is there, a line of the source is written in two
    halves, the second once the test opens the FIFO."""

    def __init__(self, fifo: str, source: Callable[[], int | None]) -> None:
        self.fifo = fifo
        self.source = source  # the engine's open source

    def write(self, fd: int, data: bytes) -> None:
        if fd != self.source() or not os.path.exists(self.fifo):
            super().write(fd, data)
            return
        super().write(fd, data[: len(data) // 2])
        with open(self.fifo, "rb") as release:
            release.read()
        os.unlink(self.fifo)
        super().write(fd, data[len(data) // 2 :])


class Paced(FakeEngine):
    """The fake engine, emitting no event past what the test allows."""

    def __init__(self, directory: str, run_dir: str, **launch: Any) -> None:
        fs = Tearing(os.path.join(directory, TEAR), lambda: self._source)
        super().__init__(run_dir, fs=fs, **launch)
        self.allowed = os.path.join(directory, ALLOWED)

    def step(self) -> bool:
        try:
            allowed = int(Path(self.allowed).read_text(encoding="ascii"))
        except FileNotFoundError:
            allowed = 0
        if allowed <= self.count < self.script.events:
            return False
        return super().step()


def engine_process(directory: str, point: str, argument: str) -> int:
    launch = engine_records.read_launch_argument(argument)
    run_dir = launch.pop("run_dir")
    return asyncio.run(Paced(directory, run_dir, clock=SystemClock(), **launch).run())


def controller_process(directory: str, point: str, config: str) -> int:
    """``python -m ralphd.dist.controller`` over its ``committed_<seq>`` barrier."""
    barrier = Armed(directory, point)

    class Trapped(sqlite3.Connection):
        event: int | None = None  # the position the running transaction adds

        def execute(self, sql, *parameters):
            if sql.startswith("BEGIN"):
                self.event = None
            elif sql.startswith("INSERT INTO events "):
                self.event = parameters[0][2]
            done = super().execute(sql, *parameters)
            if sql == "COMMIT" and self.event is not None:
                barrier.reach(f"committed_{self.event}")
            return done

    connect = functools.partial(sqlite3.connect, factory=Trapped, check_same_thread=False)
    return start.main([config], connect=connect)


def journal(directory: str, *entry: object) -> None:
    with open(os.path.join(directory, JOURNAL), "a", encoding="ascii") as handle:
        handle.write(json.dumps(entry) + "\n")


class Watched(Filesystem):
    """The real filesystem of a worker's records and its ingestion, journalled, with the barriers of
    a buffer append."""

    def __init__(self, directory: str, barrier: Armed) -> None:
        self.directory = directory
        self.barrier = barrier
        self._buffers: set[int] = set()  # the open buffer files
        self._appended: dict[int, int] = {}  # buffer file -> the seq of the record written to it

    def _opened(self, path: str, fd: int) -> int:
        if os.path.basename(os.path.dirname(path)) == "events":
            self._buffers.add(fd)
        return fd

    def create(self, path: str) -> int:
        return self._opened(path, super().create(path))

    def open_append(self, path: str) -> int:
        return self._opened(path, super().open_append(path))

    def close(self, fd: int) -> None:
        self._buffers.discard(fd)
        self._appended.pop(fd, None)
        super().close(fd)

    def write(self, fd: int, data: bytes) -> None:
        if fd not in self._buffers:
            super().write(fd, data)
            return
        record = json.loads(data)
        seq = self._appended[fd] = record["seq"]
        for point, length in ((f"torn_mid_record_{seq}", len(data) // 2), (f"torn_newline_{seq}", len(data) - 1)):
            if self.barrier.name == point:
                super().write(fd, data[:length])
                self.barrier.reach(point)
                data = data[length:]  # reached only by a barrier that was not armed
        super().write(fd, data)
        journal(self.directory, "buffer", seq, record["start"], record["end"])

    def fsync(self, fd: int) -> None:
        seq = self._appended.get(fd)
        if seq is not None:
            self.barrier.reach(f"before_fsync_{seq}")
        super().fsync(fd)
        if seq is not None:
            self.barrier.reach(f"after_fsync_{seq}")

    def read_range(self, fd: int, start: int, stop: int) -> bytes:
        journal(self.directory, "read", start, stop)
        return super().read_range(fd, start, stop)


def worker_process(directory: str, point: str) -> int:
    """The worker's start, as ``python -m ralphd.dist.worker`` makes it, over its barriers."""
    barrier = Armed(directory, point)
    watched = Watched(directory, barrier)
    worker_start.Ingestor = functools.partial(Ingestor, fs=watched)
    send = transport.send_text

    async def send_text(connection: Any, data: Any) -> None:
        frame = codec.decode(data)
        seqs = [event["seq"] for event in frame["events"]] if frame["type"] == "events" else []
        for seq in seqs:
            journal(directory, "send", seq)
            if frame["run"] == FAULTED and barrier.name == f"skip_{seq}":
                frame["events"][0]["seq"] += 1  # the same bytes each time it is sent
                data = codec.canonical_dumps(frame).decode()
        await send(connection, data)
        for seq in seqs:
            barrier.reach(f"sent_{seq}")

    transport.send_text = send_text
    config = worker_start.load_config(os.path.join(directory, "worker.json"))
    with worker_start.sole_worker(config["state_dir"]):
        installation = worker_start.check_installation(config["state_dir"], config["run_root"])
        worker = Worker(clock=Quick(), store=WorkerRecords(config["state_dir"], fs=watched))
        asyncio.run(worker_start.serve_forever(worker, config, installation))
    return 0


# --- the test's side --------------------------------------------------------------------------------


class Streaming(Node):
    """node-a's processes with one run whose engine emits as far as `allow` says, keeping every frame
    either end gave the relay."""

    module = MODULE

    def __init__(self, directory: Path, identity: str, point: str) -> None:
        self.heard: list[dict] = []
        super().__init__(directory, identity, point)

    def _tap(self, data: Data) -> bool:
        self.heard.append(codec.decode(data))
        return super()._tap(data)

    def lose(self, sender: str, match: Match) -> Any:
        """Drop `sender`'s matching frames from now on, the link staying up."""
        return self.proxy.set_mode("drop", sender=sender, match=match)

    def restore(self, sender: str) -> None:
        self.proxy.set_mode("pass", sender=sender)

    def watermark(self) -> int:
        return WorkerRecords(self.directory / "state").watermark(FAULTED, 1)

    async def covered(self, count: int) -> None:
        """Wait for the worker to hold an event ack of position `count`."""
        await wait_for_event_async(lambda: self.watermark() == count or None, what=f"the event ack of {count}")

    def holds(self) -> list[tuple]:
        return self.rows("SELECT run_id, cause, evidence FROM holds")

    def source(self) -> Path:
        return Path(engine_records.source_path(self.run_dir(FAULTED), 1))

    def allow(self, count: int) -> None:
        temporary = self.directory / f"{ALLOWED}.new"
        temporary.write_text(str(count), encoding="ascii")
        temporary.replace(self.directory / ALLOWED)

    def emitted(self) -> int:
        return len(self.oracle(FAULTED, "event"))

    async def engine_at(self, count: int) -> None:
        await wait_for_event_async(lambda: self.emitted() >= count or None, what=f"the engine to emit {count}")
        assert self.emitted() == count

    def positions(self) -> list[int]:
        return [seq for (seq,) in self.rows(f"SELECT seq FROM events WHERE run_id = '{FAULTED}' ORDER BY seq")]

    async def committed(self, count: int) -> None:
        """Wait for position `count`; the catalogue then holds 1 to `count`, each once."""
        await wait_for_event_async(lambda: count in self.positions() or None, what=f"position {count}")
        assert self.positions() == list(range(1, count + 1))

    def assert_history(self, count: int) -> None:
        """The catalogue holds the engine's events 1 to `count` at their positions, and nothing is
        held or stopped."""
        rows = self.rows(f"SELECT epoch, seq, content FROM events WHERE run_id = '{FAULTED}' ORDER BY seq")
        emitted = [(one["epoch"], one["seq"], one["content"]) for one in self.oracle(FAULTED, "event")]
        assert [(epoch, seq, codec.decode(content)) for epoch, seq, content in rows] == emitted[:count]
        assert [seq for _, seq, _ in rows] == list(range(1, count + 1))
        assert self.rows("SELECT cursor FROM event_cursors") == [(count,)]
        assert self.rows("SELECT * FROM holds") == [] and self.rows("SELECT * FROM stop") == []

    def kill_worker(self) -> None:
        assert self.worker.poll() is None, self.log("worker")
        self.kill(self.worker)

    def buffer_file(self) -> Path:
        return self.directory / "state" / "events" / f"{hashlib.sha256(FAULTED.encode()).hexdigest()}.1.jsonl"

    def journalled(self) -> list[list]:
        # without a line a process is still writing
        return [json.loads(line) for line in lines(self.directory, JOURNAL) if line.endswith("]")]


async def submit(one: Streaming) -> None:
    await one.admin("submit", run=FAULTED, payload=SCRIPT, node="node-a")


def streaming(point: str):
    return node(point, kind=Streaming, engine=MODULE)


async def test_worker_kill_mid_stream_resumes() -> None:
    async with streaming("sent_6") as (one, _):
        await submit(one)
        one.allow(10)
        await one.at_barrier()
        one.kill_worker()
        assert 6 <= one.emitted() <= 10  # the stream is not over

        one.allow(15)
        await one.engine_at(15)
        one.start_worker("none")
        one.allow(EVENTS)
        await one.committed(EVENTS)
        await one.engine_at(EVENTS)
        one.assert_history(EVENTS)


async def test_controller_kill_mid_stream_resumes() -> None:
    async with streaming("committed_6") as (one, port):
        await submit(one)
        one.allow(10)
        await one.at_barrier()
        one.kill_controller()
        assert 6 <= one.emitted() <= 10
        assert one.positions() == list(range(1, 7))

        one.allow(15)
        await one.engine_at(15)
        await one.start_controller("none", port)
        one.allow(EVENTS)
        await one.committed(EVENTS)
        await one.engine_at(EVENTS)
        one.assert_history(EVENTS)


async def killed_appending_the_third(one: Streaming) -> None:
    """Commit two events, then kill the worker at its barrier as it buffers the third."""
    await submit(one)
    one.allow(2)
    await one.committed(2)
    # the ack is taken and the buffer trimmed, so what follows is the third event's append alone
    records = WorkerRecords(one.directory / "state")
    await wait_for_event_async(lambda: records.watermark(FAULTED, 1) == 2 or None, what="the event ack")
    one.allow(3)
    await one.at_barrier()
    one.kill_worker()
    assert one.emitted() == 3 and one.positions() == [1, 2]


async def resumed(one: Streaming) -> None:
    """Restart the worker: the third event commits at its position, and the stream goes on."""
    one.start_worker("none")
    await one.committed(3)
    one.assert_history(3)
    one.allow(6)
    await one.committed(6)
    one.assert_history(6)


async def killed_at_the_fsync(point: str) -> None:
    async with streaming(point) as (one, _):
        await killed_appending_the_third(one)
        whole = one.buffer_file().read_bytes()
        assert whole.endswith(b"\n") and json.loads(whole.splitlines()[-1])["seq"] == 3
        assert ["send", 3] not in one.journalled()
        await resumed(one)


async def test_worker_kill_before_buffer_fsync() -> None:
    await killed_at_the_fsync("before_fsync_3")


async def test_worker_kill_after_buffer_fsync() -> None:
    await killed_at_the_fsync("after_fsync_3")


async def test_events_written_while_worker_dead_commit() -> None:
    async with streaming("none") as (one, _):
        await submit(one)
        one.allow(3)
        await one.committed(3)
        one.kill_worker()

        one.allow(8)
        await one.engine_at(8)
        assert one.positions() == [1, 2, 3]
        one.start_worker("none")
        await one.committed(8)
        one.assert_history(8)


@pytest.mark.parametrize("tear", ["mid_record", "newline"])
async def test_torn_last_buffer_record_rereads_previous_offset(tear: str) -> None:
    """``newline`` leaves every field of the record there, so a reader that took the unterminated
    line for a record could."""
    async with streaming(f"torn_{tear}_3") as (one, _):
        await killed_appending_the_third(one)
        previous, torn = one.buffer_file().read_bytes().split(b"\n")
        previous = json.loads(previous)
        assert previous["seq"] == 2 and torn.startswith(b"{")
        if tear == "newline":
            assert json.loads(torn)["seq"] == 3
        else:
            with pytest.raises(ValueError):
                json.loads(torn)
        before = len(one.journalled())

        await resumed(one)

        after = one.journalled()[before:]
        # the source is read again from the previous record, which the read checks, and on past its end
        _, start, stop = next(entry for entry in after if entry[0] == "read")
        assert start == previous["start"] and stop > previous["end"]
        # the third record is made again from the previous one's end, before anything is sent
        first = next(entry for entry in after if entry[0] in ("buffer", "send"))
        assert first[:3] == ["buffer", 3, previous["end"]]
        source = Path(engine_records.source_path(one.run_dir(FAULTED), 1)).read_bytes()
        assert first[3] == previous["end"] + len(source.splitlines(keepends=True)[2])
        assert after.index(first) < after.index(["send", 3])


def of_seq(seq: int) -> Match:
    """A `match` for the `events` frame of position `seq`."""
    events = of_type("events")
    return lambda data: events(data) and codec.decode(data)["events"][0]["seq"] == seq


async def test_link_loss_without_disconnect() -> None:
    """Acks lost apart from frames, then a worker frame lost, on one link that never ends; then an
    event sent past its position, which holds the run and no other."""
    async with streaming("skip_12") as (one, _):
        await submit(one)
        one.allow(3)
        await one.committed(3)
        await one.covered(3)
        # the worker may have dialled more than once while its launcher came up
        links = len(one.proxy.links)

        # link acks lost, event acks delivered: the frames are sent again and apply once
        lost = one.lose(frames.CONTROLLER, of_type("link_ack"))
        one.allow(5)
        await one.committed(5)
        await one.covered(5)
        await wait_for_event_async(
            lambda: one.journalled().count(["send", 4]) >= 3 or None, what="event 4 to be sent again"
        )
        assert lost.applied > 0
        one.assert_history(5)
        one.restore(frames.CONTROLLER)

        # event acks lost, link acks delivered: the worker asks for the position
        lost = one.lose(frames.CONTROLLER, of_type("event_ack"))
        before = len(one.heard)
        one.allow(7)
        await one.committed(7)
        await wait_for_event_async(
            lambda: [frame["type"] for frame in one.heard[before:]].count("position_query") >= 2 or None,
            what="position queries",
        )
        assert lost.applied > 0 and one.watermark() == 5
        one.restore(frames.CONTROLLER)
        await one.covered(7)

        # the worker's frame of event 8 lost: what follows waits for it on the same link
        lost = one.lose(frames.WORKER, of_seq(8))
        assert not any(frame["type"] == "nack" for frame in one.heard)
        one.allow(10)
        await wait_for_event_async(
            lambda: any(frame["type"] == "nack" for frame in one.heard) or None, what="the nack of the gap"
        )
        assert lost.applied > 0 and one.positions() == list(range(1, 8))
        one.restore(frames.WORKER)
        await one.committed(10)
        await one.covered(10)
        one.assert_history(10)

        # a seq gap, in link order: event 12 arrives as position 13 and no retransmission repairs it
        one.allow(14)
        await wait_for_event_async(lambda: one.holds() or None, what="the hold")
        [(run, cause, evidence)] = one.holds()
        recorded = codec.decode(evidence)
        assert (run, cause, recorded["check"], recorded["seq"]) == (FAULTED, "history_conflict", "gap", 13)

        # the link lives on: another run is assigned over it and all its events commit
        await one.admin("submit", run=HEALTHY, payload=SCRIPT, node="node-a")
        healthy = f"SELECT seq FROM events WHERE run_id = '{HEALTHY}' ORDER BY seq"
        await wait_for_event_async(
            lambda: len(one.rows(healthy)) == 14 or None, what="the other run's events"
        )
        assert one.rows(healthy) == [(seq,) for seq in range(1, 15)]
        assert one.positions() == list(range(1, 12)) and one.watermark() == 11
        assert one.rows(f"SELECT cursor FROM event_cursors WHERE run_id = '{FAULTED}'") == [(11,)]
        assert [(run, cause) for run, cause, _ in one.holds()] == [(FAULTED, "history_conflict")]
        assert len(one.proxy.links) == links and one.rows("SELECT * FROM stop") == []


async def test_torn_line_waits_replaced_source_holds() -> None:
    async with streaming("none") as (one, _):
        await submit(one)
        one.allow(2)
        await one.committed(2)
        whole = one.source().read_bytes()

        # half of the third line: looked at again and again, and never read
        os.mkfifo(one.directory / TEAR)
        one.allow(3)
        await wait_for_event_async(
            lambda: len(one.source().read_bytes()) > len(whole) or None, what="the torn line"
        )
        torn = one.source().read_bytes()
        assert torn.startswith(whole + b"{") and not torn.endswith(b"\n")
        before = len(one.journalled())

        def reads() -> list[list] | None:
            found = [entry for entry in one.journalled()[before:] if entry[0] == "read"]
            return found if len(found) >= 3 else None

        looks = await wait_for_event_async(reads, what="the worker to look at the torn source")
        assert {stop for _, _, stop in looks} == {len(whole)}
        assert one.emitted() == 2
        one.assert_history(2)

        await wait_for_event_async(lambda: fake.open_fifo(one.directory / TEAR), what="the engine to go on")
        await one.committed(3)
        one.assert_history(3)
        await one.covered(3)

        # another file with the same bytes under the source's name
        other = one.source().with_suffix(".other")
        other.write_bytes(one.source().read_bytes())
        other.replace(one.source())
        await wait_for_event_async(lambda: one.holds() or None, what="the hold")
        [(run, cause, evidence)] = one.holds()
        assert (run, cause) == (FAULTED, "history_unavailable")
        assert codec.decode(evidence)["case"] == "source_replaced"
        one.allow(6)  # written to the file that is no longer the source
        await one.engine_at(6)
        assert one.positions() == [1, 2, 3] and one.watermark() == 3
        assert one.rows("SELECT cursor FROM event_cursors") == [(3,)]
        assert one.rows("SELECT * FROM stop") == []


def main(argv: list[str]) -> int:
    role, arguments = argv[0], argv[1:]
    return {"controller": controller_process, "worker": worker_process, "engine": engine_process}[role](*arguments)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
