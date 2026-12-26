"""Event delivery under frame faults, on the fake clock (PRD B.1, in-process cases).

A `Rig` joins node-a's real worker records, ingestion and session to the controller's real link
handling through the frame fault proxy, so every frame of a link can be cut, dropped, held, doubled or
reordered. The controller, the session and the proxy share one fake clock, so a retransmit interval or
a six-hour cut passes when the test says so. Engines are fake engines that a test steps one event or
one command at a time. The worker's looks for what became of a command run on a second fake clock.

Every test draws its sizes, its fault probabilities and the order in which it serves the two
directions from a seed, which it logs; ``RALPHD_DIST_EVENTS_SEED`` replays one.
"""

from __future__ import annotations

import asyncio
import errno
import itertools
import logging
import os
import random
import zlib
from collections import deque
from pathlib import Path

import pytest

from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import assignments, delivery, links
from ralphd.dist.protocol import codec, engine_records, frames, seam
from ralphd.dist.protocol.durable import Filesystem, read_record
from ralphd.dist.worker.commands import REPLY_PAUSE, Commands
from ralphd.dist.worker.ingest import Ingestor, read_event
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.records import ScanFailed, WorkerRecords
from ralphd.dist.worker.scan import Scanner
from ralphd.dist.worker.session import EVENT_WINDOW, Session, Unacceptable
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.engine import FakeEngine, read_counter, read_oracle
from ralphd.testing.distfake.launcher_answers import live, reply
from ralphd.testing.distfake.proxy import FrameProxy, LinkRefused, of_type
from tests.component.distributed.test_dist_dispatch import Controlling

pytestmark = pytest.mark.component

SEED = os.environ.get("RALPHD_DIST_EVENTS_SEED", "")
# the retransmit interval of both ends, in seconds of the fake clock
INTERVAL = 5
# the most intervals a drain may take once the faults are lifted
DRAIN = 3
# the unchanging identity of what was assigned, and what only a verdict, a hold or the stop writes
IDENTITY = (
    "SELECT name, installation FROM nodes ORDER BY name",
    "SELECT run_id, owner_job, node, installation FROM runs ORDER BY run_id",
    (
        "SELECT assignment_id, run_id, job_id, epoch, node, installation, catalogue_id, payload_sha256"
        " FROM assignments ORDER BY run_id, epoch"
    ),
    "SELECT * FROM verdicts",
    "SELECT * FROM completion_pending",
    "SELECT run_id, cause FROM holds",
    "SELECT cause FROM stop",
)
TABLES = (
    "catalogue_meta", "nodes", "runs", "assignments", "events", "event_cursors", "verdicts", "holds", "stop",
)


@pytest.fixture
def seed(request) -> int:
    value = int(SEED) if SEED else zlib.crc32(request.node.name.encode("utf-8"))
    line = f"events-faults seed {value} (replay with RALPHD_DIST_EVENTS_SEED={value})"
    print(line)
    logging.getLogger(__name__).info(line)
    return value


class WorkerEnd:
    """The worker's end of one proxy link, as the proxy delivers to it."""

    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.link = None

    def frame(self, data: str) -> None:
        # whatever link it was sent on, it reaches the session the worker runs now
        self.rig.to_worker.append(data)

    def eof(self) -> None:
        self.closed()

    def closed(self) -> None:
        if self is self.rig.worker_end and self.rig.session is not None:
            self.rig.session.close()
            self.rig.to_worker.clear()  # what a lost connection had not yet handed over


class ControllerEnd:
    """The controller's end of one proxy link, which is also the connection it writes to."""

    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.transport = self
        self.link = None  # the proxy's
        self.id: int | None = None  # the controller's

    def frame(self, data: str) -> None:
        self.rig.to_controller.append((self, data))

    def eof(self) -> None:
        self.closed()

    def closed(self) -> None:
        if self.id is not None:
            delivery.end_link(self.rig.controller, self.rig.ledger, "node-a", self.id, "error")

    async def send(self, message: str, text=None) -> None:
        self.rig.sent.append((self.link.number, frames.CONTROLLER, message))  # the welcome
        self.link.send(frames.CONTROLLER, message)

    def abort(self) -> None:
        self.link.close(frames.CONTROLLER)


class Rig:
    """node-a's worker, a controller with node-a and node-b registered, and the proxy between them.

    `to_worker` and `to_controller` hold what the proxy delivered and nobody has handled yet. `sent`
    is every frame either end gave the proxy, with the number of the link it was given on.
    """

    def __init__(self, path: Path, seed: int, *, window: int = EVENT_WINDOW) -> None:
        self.random = random.Random(seed)
        self.database = path / "catalogue.db"
        self.controlling = Controlling(path)
        self.controller, self.ledger = self.controlling.controller, self.controlling.ledger
        self.clock: FakeClock = self.controller.clock
        self.proxy = FrameProxy(seed=seed, clock=self.clock)
        (path / "state").mkdir()
        self.run_root = path / "runs"
        self.run_root.mkdir()
        self.records = WorkerRecords(path / "state")
        self.window = window
        self.attempt = 0
        self.session: Session | None = None
        self.worker_end: WorkerEnd | None = None
        self.to_worker: deque[str] = deque()
        self.to_controller: deque[tuple[ControllerEnd, str]] = deque()
        self.sent: list[tuple[int, str, str]] = []  # proxy link number, sender, frame
        self.broken: list[str] = []  # why an end ended its link for a frame it was given
        self.engines: dict[str, FakeEngine] = {}
        self.pauses = FakeClock()  # between the worker's looks for what became of a command
        self.commands = Commands(  # one per worker process, whatever link it has
            store=self.records, run_root=self.run_root, query=lambda run, assignment: self._query(run, assignment),
            request=self._request, clock=self.pauses, answered=self._answered,
        )

    def close(self) -> None:
        self.commands.close()
        if self.session is not None:
            self.session.close()
        for engine in self.engines.values():
            engine.kill()
        self.controlling.conn.close()

    # ---- the worker's parts ------------------------------------------------------------------------

    async def _request(self, message) -> dict:
        return {"ok": True, "state": "starting", "reason": None}

    async def _query(self, run: str, assignment: str) -> dict:
        """The launcher's reading, made from the engine's identity record."""
        run_dir = str(self.run_root / run)
        identity = read_record(engine_records.identity_path(run_dir), engine_records.IDENTITY_FIELDS)
        if identity is None:
            return reply("none")
        ended = identity["exit"]
        if ended is None:
            return live(assignment)
        return reply("exited", outcome=ended["outcome"], evidence="record", mark=ended["mark"])

    async def _bind(self) -> None:
        return None

    async def _answered(self, command: str, binding, found) -> None:
        await self.session.result(command, binding, found)

    def _read(self, event):
        return read_event(str(self.run_root / event["run"]), event)

    async def _hello(self) -> str:
        self.attempt += 1
        sent: list[str] = []

        async def keep(message: str) -> None:
            sent.append(message)

        scanner = Scanner(
            store=self.records, bind=self._bind, query=self._query, run_root=self.run_root, node="node-a",
            identity="inst-a", clock=FakeClock(),
        )
        assert (await scanner.hello(self.attempt, keep)).failed is None
        [message] = sent
        return message

    # ---- the link ----------------------------------------------------------------------------------

    async def connect(self) -> None:
        """The worker's next dial: its hello, the welcome and what the controller queues after it.
        `LinkRefused` while the proxy's cut stands."""
        worker_end, controller_end = WorkerEnd(self), ControllerEnd(self)
        link = self.proxy.open("node-a", worker_end, controller_end)
        worker_end.link = controller_end.link = link
        if self.session is not None:
            self.session.close()
        self.worker_end = worker_end
        self.to_worker.clear()
        admission, number = links.accept_hello(self.controller, self.ledger, await self._hello(), controller_end)
        assert admission.outcome == "admitted", admission
        controller_end.id = number

        async def send(message: str) -> None:
            self.sent.append((link.number, frames.WORKER, message))
            link.send(frames.WORKER, message)

        self.session = Session(
            store=self.records,
            launches=Launches(store=self.records, request=self._request, clock=FakeClock(), delay=lambda n: 1),
            send=send,
            node="node-a",
            identity="inst-a",
            clock=self.clock,
            retransmit_interval=INTERVAL,
            read_event=self._read,
            window=self.window,
            read_launcher=self._query,
            attempt=self.attempt,
            commands=self.commands,
        )
        await links.admit(self.controller, self.ledger, admission, number, controller_end)

    @property
    def link(self):
        """The controller's current link of node-a, None without one."""
        return self.controller.links.get("node-a")

    def collect(self) -> None:
        """Give the proxy what the controller queued."""
        while (link := self.link) is not None and not link.outbox.empty():
            message = link.outbox.get_nowait()
            end: ControllerEnd = link.connection
            self.sent.append((end.link.number, frames.CONTROLLER, message))
            end.link.send(frames.CONTROLLER, message)

    def give_controller(self, end: ControllerEnd, message: str) -> None:
        """Deliver one frame to the controller, as the connection `end` would."""
        if links.receive(self.controller, self.ledger, "node-a", "inst-a", message):
            return
        self.broken.append(message)
        if end.id is not None:
            delivery.end_link(self.controller, self.ledger, "node-a", end.id, "error")
        end.abort()

    async def give_worker(self, message: str) -> None:
        try:
            await self.session.handle(message)
        except Unacceptable as exc:
            self.broken.append(str(exc))
            self.worker_end.link.close(frames.WORKER)

    async def pump(self, steps: int | None = None) -> None:
        """Deliver what is in flight, serving the two directions in a drawn order and each in its own,
        until nothing is, or after `steps` frames."""
        for step in itertools.count():
            if steps is not None and step >= steps:
                return
            assert step < 2000, "the link never fell quiet"
            self.collect()
            ways = [way for way, queue in (("worker", self.to_worker), ("controller", self.to_controller)) if queue]
            if not ways:
                return
            if self.random.choice(ways) == "worker":
                await self.give_worker(self.to_worker.popleft())
            else:
                self.give_controller(*self.to_controller.popleft())

    async def interval(self) -> None:
        """One retransmit interval, then whatever it sent is delivered."""
        self.clock.advance(INTERVAL)
        for _ in range(5):
            await asyncio.sleep(0)
        await self.pump()

    async def settle(self, *, within: int = DRAIN) -> int:
        """Run intervals until nothing is in flight or to be sent again, the proxy keeping nothing
        but what only a `release` delivers; how many it took."""
        await self.pump()
        for taken in range(within + 1):
            if self.clock.next_deadline() is None and all(
                one.why == "delay" and one.timer is None for one in self.proxy.held()
            ):
                return taken
            await self.interval()
        raise AssertionError(f"not quiet after {within} intervals: {self.proxy.held()}")

    # ---- the engines -------------------------------------------------------------------------------

    def assignment(self, run: str) -> dict:
        return next(dict(one) for one in self.records.assignments() if one["run"] == run)

    def start_engine(self, run: str, events: int, **script) -> None:
        """An engine that holds after `events` events, started and emitting none yet; `script` adds
        to what it is told."""
        engine = FakeEngine(
            self.run_root / run,
            assignment=self.assignment(run)["assignment"],
            epoch=1,
            marker="inst-a",
            payload=codec.canonical_dumps(
                {"events": events, "hold_at": events, "hold_timeout": 120, **script}
            ).decode(),
            clock=FakeClock(),
        )
        assert engine.start()
        self.engines[run] = engine

    async def emit(self, run: str, events: int) -> None:
        """The run's engine emits `events` more, and the worker takes what there is."""
        for _ in range(events):
            assert self.engines[run].step()
        await self.ingest()

    async def ingest(self) -> None:
        ingestor = Ingestor(
            store=self.records, query=self._query, report=self.session.report, run_root=self.run_root,
            clock=FakeClock(), buffered=self.session.publish, live=self.session.live,
        )
        await ingestor.ingest()

    async def end(self, run: str) -> None:
        """Let the run's engine, holding after its last event, exit, and the worker take what there
        is: its completion tuple."""
        self.engines[run].release()
        assert self.engines[run].step() and self.engines[run].done
        await self.ingest()

    # ---- the commands ------------------------------------------------------------------------------

    async def ask(
        self, command: str = "c-1", *, run: str = "run-1", kind: str = "note", arguments=None
    ) -> asyncio.Task[dict]:
        """A client's `command` request, run as far as it goes without an answer or the timeout."""
        line = socket_line.line({
            "verb": "command", "id": command, "run": run, "kind": kind,
            "arguments": {} if arguments is None else arguments,
        })
        request = asyncio.create_task(self.controlling.admin.handle(line))
        await turns()
        return request

    async def serve(self, run: str | None = "run-1", *, looks: int = 3) -> None:
        """Deliver what is in flight and let the worker look `looks` times for what became of its
        commands, the engine of `run`, unless None, stepping before each look."""
        for _ in range(looks):
            await self.pump()
            await turns()
            if run is not None:
                self.engines[run].step()
            self.pauses.advance(REPLY_PAUSE)
            await turns()
        await self.pump()
        await turns()

    def counted(self, run: str = "run-1") -> list[tuple[str, int]]:
        """The note counter's durable records: each id it counted and the count that made."""
        notes = [one for one in read_oracle(self.run_root / run) if one.get("kind") == "note"]
        assert read_counter(self.run_root / run) == len(notes)
        return [(one["command"], one["count"]) for one in notes]

    # ---- what there is -----------------------------------------------------------------------------

    def rows(self, sql: str) -> list:
        return self.ledger.read(lambda view: view.rows(sql))

    def identity(self) -> list:
        return [self.rows(sql) for sql in IDENTITY] + [self.records.binding()["catalogue"]]

    def catalogue(self) -> dict:
        return {name: self.rows(f"SELECT * FROM {name} ORDER BY rowid") for name in TABLES}

    def holds(self) -> list[tuple[str, str]]:
        return self.rows("SELECT run_id, cause FROM holds ORDER BY run_id")

    def held_runs(self) -> set[str]:
        """The runs under a hold. One held already also records what its later frames contradict: an
        event past one the hold refused is past the committed position."""
        return {run for run, _ in self.holds()}

    def committed(self, run: str = "run-1") -> list[int]:
        return [seq for (seq,) in self.rows(f"SELECT seq FROM events WHERE run_id = '{run}' ORDER BY seq")]

    def assert_history(self, run: str, events: int) -> None:
        """The catalogue holds positions 1 to `events` of `run` once each, each with the engine's
        line, and the worker was told so."""
        assert self.committed(run) == list(range(1, events + 1))
        contents = self.rows(f"SELECT seq, content FROM events WHERE run_id = '{run}' ORDER BY seq")
        assert [codec.decode(content)["n"] for _, content in contents] == list(range(1, events + 1))
        assert self.rows(f"SELECT cursor FROM event_cursors WHERE run_id = '{run}'") == [(events,)]
        assert self.records.watermark(run, 1) == events

    def frames_sent(self, sender: str, *types: str) -> list[dict]:
        found = (codec.decode(message) for _, by, message in self.sent if by == sender)
        return [frame for frame in found if frame["type"] in types]


async def turns() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.fixture
def make(tmp_path, seed):
    rigs: list[Rig] = []

    def build(**options) -> Rig:
        seam.reset_hits()
        path = tmp_path / f"rig-{len(rigs)}"
        path.mkdir()
        rigs.append(Rig(path, seed, **options))
        return rigs[-1]

    yield build
    for rig in rigs:
        rig.close()


async def running(rig: Rig, *runs: str, events: int = 64) -> None:
    """A link on which each of `runs` is assigned and accepted, with an engine that has emitted
    nothing and could emit `events`."""
    for run in runs:
        await rig.controlling.submit(run)
    await rig.connect()
    await rig.settle()
    for run in runs:
        rig.start_engine(run, events)


def lose(rig: Rig, *types: str, sender: str | None = None, count: int | None = None, match=None):
    """Drop frames of these types from now on."""
    wanted = of_type(*types)

    def matches(data) -> bool:
        return wanted(data) and (match is None or match(codec.decode(data)))

    return rig.proxy.set_mode("drop", sender=sender, count=count, match=matches)


def restore(rig: Rig) -> None:
    rig.proxy.set_mode("pass")


# ---- (1) cuts --------------------------------------------------------------------------------------


@pytest.mark.parametrize("seconds", [1, 30, 600, 6 * 3600], ids=["1s", "30s", "10min", "6h"])
async def test_a_cut_while_the_engine_emits_loses_and_doubles_nothing(make, seconds: int) -> None:
    rig = make(window=4)
    await running(rig, "run-1")
    before_cut, during, after = (rig.random.randint(2, 8) for _ in range(3))
    await rig.emit("run-1", before_cut)
    await rig.pump(rig.random.randint(0, 3 * before_cut))  # some of it is in flight when the link goes
    identity = rig.identity()

    rig.proxy.set_mode("cut", seconds=seconds)
    started = rig.clock.monotonic()
    assert rig.link is None
    for emitted in range(during):
        rig.clock.advance(seconds / (during + 1))
        await rig.emit("run-1", 1)
        with pytest.raises(LinkRefused):
            await rig.connect()
        assert rig.identity() == identity, emitted
    rig.clock.advance(started + seconds - rig.clock.monotonic())

    await rig.connect()
    await rig.pump(rig.random.randint(1, 10))
    await rig.emit("run-1", after)
    await rig.settle()

    rig.assert_history("run-1", before_cut + during + after)
    assert rig.identity() == identity
    assert rig.holds() == [] and rig.broken == []


# ---- (1) duplicated, reordered, delayed and superseded-link frames --------------------------------

# the welcome is the first frame of a link and unnumbered: a connection never repeats or delays it
NUMBERED_AND_ACKS = ("assignment", "accepted", "events", "link_ack", "event_ack", "nack", "position_query")


def shake(rig: Rig) -> list:
    """Double, reorder and delay frames of both directions, each with a drawn probability."""
    match = of_type(*NUMBERED_AND_ACKS)
    return [
        rig.proxy.set_mode("duplicate", match=match, probability=rig.random.uniform(0.2, 0.4)),
        rig.proxy.set_mode("reorder", match=match, probability=rig.random.uniform(0.3, 0.5), window=3),
        rig.proxy.set_mode("delay", match=match, probability=rig.random.uniform(0.3, 0.5), seconds=(0.5, 12.0)),
    ]


async def test_duplicated_reordered_and_delayed_frames_commit_each_event_once_in_order(make) -> None:
    rig = make(window=4)
    await running(rig, "run-1")
    identity = rig.identity()
    rules = shake(rig)

    total = 0
    for _ in range(12):
        step = rig.random.randint(1, 4)
        total += step
        await rig.emit("run-1", step)
        await rig.pump()
        await rig.interval()
        committed = rig.committed()
        assert committed == list(range(1, len(committed) + 1))
    applied = [rule.applied for rule in rules]
    restore(rig)
    await rig.settle(within=DRAIN + 2)

    assert all(applied), applied  # each fault took frames
    rig.assert_history("run-1", total)
    assert rig.identity() == identity
    assert rig.holds() == [] and rig.broken == []


async def test_frames_released_onto_a_superseded_link_change_nothing(make) -> None:
    rig = make()
    await running(rig, "run-1")
    count = rig.random.randint(3, 7)
    await rig.emit("run-1", count)
    await rig.pump()
    rig.proxy.set_mode("delay", sender=frames.WORKER, match=of_type("events"), count=2)
    rig.proxy.set_mode("delay", sender=frames.CONTROLLER, match=of_type("event_ack", "link_ack"), count=3)
    await rig.emit("run-1", 3)
    await rig.pump()
    old = rig.proxy.latest("node-a")
    held = rig.proxy.held()
    assert {one.sender for one in held} == {frames.WORKER, frames.CONTROLLER}

    rig.proxy.set_mode("cut", notify=(frames.WORKER,))  # the controller's end stays half-open
    restore(rig)
    await rig.connect()
    await rig.settle()
    rig.assert_history("run-1", count + 3)
    current, applied = rig.link.link, rig.link.inbound.applied
    catalogue, watermarks = rig.catalogue(), rig.records.watermarks()

    for one in rig.random.sample(held, len(held)):
        assert one.link is old and one.link.superseded
        rig.proxy.release(one)
    assert len(rig.to_controller) and len(rig.to_worker)
    await rig.settle()

    assert rig.catalogue() == catalogue and rig.records.watermarks() == watermarks
    assert rig.link.link == current and rig.link.inbound.applied == applied and rig.broken == []


# ---- (2) lost acks beyond a window ----------------------------------------------------------------


@pytest.mark.parametrize("beyond", ["one", "drawn", "window"])
async def test_lost_acks_beyond_a_window_are_recovered_from_the_welcome(make, seed, beyond: str) -> None:
    sizes = random.Random(seed)
    window = sizes.randint(2, 6)
    extra = {"one": 1, "drawn": sizes.randint(1, window), "window": window}[beyond]  # K, 1 <= K <= W
    rig = make(window=window)
    await running(rig, "run-1")
    lose(rig, "link_ack", "event_ack", sender=frames.CONTROLLER)

    await rig.emit("run-1", window + extra)
    await rig.pump()

    assert rig.committed() == list(range(1, window + 1))  # the window is full and nothing frees it
    assert rig.records.watermark("run-1", 1) == 0
    assert sorted({one["events"][0]["seq"] for one in rig.frames_sent(frames.WORKER, "events")}) == list(
        range(1, window + 1)
    )

    rig.proxy.set_mode("cut")
    restore(rig)
    await rig.connect()
    await rig.pump(1)  # the welcome is the first frame of the link

    assert rig.records.watermark("run-1", 1) == window
    await rig.settle()
    rig.assert_history("run-1", window + extra)
    assert rig.holds() == [] and rig.broken == []


# ---- (2) progress without a reconnect --------------------------------------------------------------


def of_seq(seq: int):
    return lambda frame: frame["events"][0]["seq"] == seq


async def progressed(rig: Rig, links_before: int, events: int, run: str = "run-1", *, within: int = DRAIN) -> int:
    """The link that lost the frame stayed, and on it everything arrived within `within` intervals."""
    taken = await rig.settle(within=within)
    assert len(rig.proxy.links) == links_before and rig.broken == []
    assert rig.rows("SELECT delivery FROM assignments") == [("accepted",)]
    rig.assert_history(run, events)
    assert rig.holds() == []
    return taken


async def test_a_dropped_last_event_frame_is_sent_again(make) -> None:
    rig = make()
    await running(rig, "run-1")
    count = rig.random.randint(2, 6)
    lose(rig, "events", count=1, match=of_seq(count))

    await rig.emit("run-1", count)
    await rig.pump()
    assert rig.committed() == list(range(1, count))  # and no later frame shows the loss

    assert await progressed(rig, 1, count) == 1
    assert [one.why for one in rig.proxy.lost] == ["drop"]


async def test_a_dropped_nack_is_covered_by_the_retransmission(make) -> None:
    rig = make()
    await running(rig, "run-1")
    lose(rig, "events", count=1, match=of_seq(2))
    lose(rig, "nack", sender=frames.CONTROLLER, count=1)

    await rig.emit("run-1", 3)
    await rig.pump()
    assert rig.committed() == [1]  # event 3 waits behind the gap, and its nack is lost

    assert await progressed(rig, 1, 3) == 1
    assert sorted(codec.decode(one.data)["type"] for one in rig.proxy.lost) == ["events", "nack"]


async def test_a_dropped_window_of_acks_does_not_stop_the_window(make) -> None:
    rig = make(window=3)
    await running(rig, "run-1")
    lose(rig, "link_ack", "event_ack", sender=frames.CONTROLLER)

    await rig.emit("run-1", 8)
    await rig.pump()
    assert rig.committed() == [1, 2, 3] and rig.records.watermark("run-1", 1) == 0
    lost = {codec.decode(one.data)["type"] for one in rig.proxy.lost}
    assert lost == {"link_ack", "event_ack"}
    restore(rig)

    await progressed(rig, 1, 8)


async def test_a_dropped_accepted_is_sent_again(make) -> None:
    rig = make()
    lose(rig, "accepted", sender=frames.WORKER, count=1)
    await rig.controlling.submit("run-1")
    await rig.connect()
    await rig.pump()
    assert rig.rows("SELECT delivery FROM assignments") == [("sent",)]

    await rig.interval()

    assert rig.rows("SELECT delivery FROM assignments") == [("accepted",)]
    rig.start_engine("run-1", 4)
    await rig.emit("run-1", 2)
    await progressed(rig, 1, 2)


async def test_a_dropped_assignment_frame_is_sent_again(make) -> None:
    rig = make()
    await rig.connect()
    lose(rig, "assignment", sender=frames.CONTROLLER, count=1)
    await rig.controlling.submit("run-1")
    await rig.pump()
    assert rig.records.assignments() == []

    await rig.interval()

    assert [one["state"] for one in rig.records.assignments()] == ["pending"]
    rig.start_engine("run-1", 4)
    await rig.emit("run-1", 2)
    await progressed(rig, 1, 2)


# ---- (2) link acks and event acks lost apart -------------------------------------------------------


async def test_link_acks_lost_while_event_acks_arrive(make) -> None:
    """Both ways: the worker's frames and the controller's stay unacknowledged and are sent again,
    applied once each, while the event acks move the watermark. Only the window waits."""
    rig = make(window=3)
    await running(rig, "run-1")
    lose(rig, "link_ack")

    await rig.emit("run-1", 7)
    await rig.controlling.submit("run-2")
    await rig.pump()

    assert rig.committed() == [1, 2, 3] and rig.records.watermark("run-1", 1) == 3
    assert rig.rows("SELECT run_id, delivery FROM assignments ORDER BY run_id") == [
        ("run-1", "accepted"), ("run-2", "accepted")
    ]
    catalogue = rig.catalogue()
    for _ in range(2):
        sent = len(rig.sent)
        await rig.interval()
        again = {codec.decode(message)["type"] for _, _, message in rig.sent[sent:]}
        assert {"events", "assignment", "accepted"} <= again
    assert rig.catalogue() == catalogue  # each applied once

    restore(rig)
    await rig.settle()
    rig.assert_history("run-1", 7)
    assert len(rig.proxy.links) == 1 and rig.broken == [] and rig.holds() == []


async def test_event_acks_lost_while_link_acks_arrive_are_recovered_by_position_queries(make) -> None:
    """A full window is disposed, and the window after it, with every event ack lost."""
    rig = make(window=3)
    await running(rig, "run-1")
    lose(rig, "event_ack", sender=frames.CONTROLLER)

    await rig.emit("run-1", 8)
    await rig.pump()

    assert rig.committed() == list(range(1, 9))  # the link acks free the window
    assert rig.records.watermark("run-1", 1) == 0
    for _ in range(2):
        sent = len(rig.sent)
        await rig.interval()
        again = [codec.decode(message)["type"] for _, by, message in rig.sent[sent:] if by == frames.WORKER]
        assert again == ["position_query"]  # no numbered frame is sent again
    restore(rig)

    await progressed(rig, 1, 8)
    assert seam.hits()["event_ack_recovery"] > 0


# ---- (3) several runs on one link ------------------------------------------------------------------


async def test_a_refused_a_committed_unacked_and_a_healthy_run_on_one_link(make) -> None:
    rig = make(window=4)
    await running(rig, "run-1", "run-2", "run-3")
    rig.controlling.hold("run-1")
    lose(rig, "event_ack", sender=frames.CONTROLLER, match=lambda frame: frame["run"] == "run-2")
    counts = {run: rig.random.randint(3, 9) for run in ("run-1", "run-2", "run-3")}

    for run, count in counts.items():
        await rig.emit(run, count)
    await rig.pump()

    assert rig.committed("run-1") == []
    rig.assert_history("run-3", counts["run-3"])
    assert rig.committed("run-2") == list(range(1, counts["run-2"] + 1))
    assert rig.records.watermark("run-2", 1) == 0
    for _ in range(2):
        await rig.interval()
    restore(rig)
    await rig.settle()  # the drain quiesces: nothing is left to send again

    rig.assert_history("run-2", counts["run-2"])
    queried = {one["run"] for one in rig.frames_sent(frames.WORKER, "position_query")}
    assert queried == {"run-2"}
    assert rig.records.watermark("run-1", 1) == 0
    assert [record["seq"] for record in rig.records.buffer("run-1", 1)] == list(range(1, counts["run-1"] + 1))
    assert rig.held_runs() == {"run-1"} and rig.broken == []


async def test_a_held_run_sharing_the_window_lets_the_other_run_progress(make) -> None:
    rig = make(window=2)
    await running(rig, "run-1", "run-2")
    rig.controlling.hold("run-1")
    held, others = rig.random.randint(6, 10), rig.random.randint(3, 6)
    await rig.emit("run-1", held)  # the held run's events fill the window
    await rig.emit("run-2", others)  # and the other run's wait behind it
    first = [one["run"] for one in rig.frames_sent(frames.WORKER, "events")]
    assert first == ["run-1", "run-1"]
    await rig.settle()

    rig.assert_history("run-2", others)
    assert rig.committed("run-1") == [] and rig.records.watermark("run-1", 1) == 0
    assert rig.held_runs() == {"run-1"} and rig.broken == []


async def test_a_link_number_gap_is_repaired_and_an_event_position_gap_holds_and_is_not(make) -> None:
    rig = make()
    await running(rig, "run-1", "run-2")
    lose(rig, "events", count=1, match=lambda frame: frame["run"] == "run-1" and frame["events"][0]["seq"] == 2)
    await rig.emit("run-2", 1)
    await rig.pump()
    real = rig.session.send

    async def skipping(message: str) -> None:
        """run-2's event 2 names position 3, the same bytes each time it is sent."""
        frame = codec.decode(message)
        if frame["type"] == "events" and frame["run"] == "run-2" and frame["events"][0]["seq"] == 2:
            frame["events"][0]["seq"] = 3
            message = codec.canonical_dumps(frame).decode()
        await real(message)

    rig.session.send = skipping
    await rig.emit("run-1", 3)
    await rig.emit("run-2", 1)
    await rig.pump()
    await rig.settle()

    rig.assert_history("run-1", 3)  # the link gap: sent again and applied once
    assert rig.holds() == [("run-2", "history_conflict")]
    assert rig.committed("run-2") == [1] and rig.broken == []

    rig.proxy.set_mode("cut")
    restore(rig)
    await rig.connect()  # the worker sends the run's real events from the committed position
    await rig.emit("run-2", 2)
    await rig.settle()

    assert rig.committed("run-2") == [1] and rig.holds() == [("run-2", "history_conflict")]
    rig.assert_history("run-1", 3)


# ---- (4) order on one link -------------------------------------------------------------------------

FIRST_FRAMES = ("accepted", "live", "events1", "events2")
ORDERS = list(itertools.permutations(range(len(FIRST_FRAMES))))


@pytest.mark.parametrize(
    "order", ORDERS, ids=["-".join(FIRST_FRAMES[n] for n in order) for order in ORDERS]
)
async def test_accepted_live_and_events_apply_in_link_order_however_they_arrive(make, monkeypatch, order) -> None:
    rig = make()
    applied: list[tuple[str, int]] = []
    receive = assignments.receive_frame

    def receiving(*arguments):
        classified = receive(*arguments)
        if classified.frame is not None and classified.frame.numbered:
            applied.append((classified.frame.type, classified.frame["number"]))
        return classified

    monkeypatch.setattr(assignments, "receive_frame", receiving)
    # the four frames' first sending is held; a nack is lost, so only the releases below deliver them
    rig.proxy.set_mode("delay", sender=frames.WORKER, match=of_type("accepted", "live", "events"), count=4)
    lose(rig, "nack", sender=frames.CONTROLLER)
    await rig.controlling.submit("run-1")
    await rig.connect()
    await rig.pump()
    rig.start_engine("run-1", 4)
    await rig.emit("run-1", 2)
    held = rig.proxy.held()
    assert [codec.decode(one.data)["type"] for one in held] == ["accepted", "live", "events", "events"]

    for index in order:
        rig.proxy.release(held[index])
        await rig.pump()
    await rig.settle()

    assert applied == [("accepted", 1), ("live", 2), ("events", 3), ("events", 4)]
    rig.assert_history("run-1", 2)
    assert rig.rows("SELECT delivery FROM assignments") == [("accepted",)]
    assert rig.holds() == [] and rig.broken == [] and len(rig.proxy.links) == 1


def spoken(rig: Rig, link: int) -> list[str]:
    """The `live` and `events` frames the worker gave the proxy's link, in order."""
    types = (codec.decode(message)["type"] for on, sender, message in rig.sent if (on, sender) == (link, frames.WORKER))
    return [one for one in types if one in ("live", "events")]


async def test_a_record_is_written_live_and_says_so_once_before_its_events(make) -> None:
    rig = make()
    await rig.controlling.submit("run-1")
    await rig.connect()
    await rig.pump()
    rig.start_engine("run-1", 4)

    await rig.emit("run-1", 2)
    await rig.pump()
    await rig.emit("run-1", 1)
    await rig.settle()

    assert rig.assignment("run-1")["state"] == "live"
    assert spoken(rig, rig.proxy.links[-1].number) == ["live", "events", "events", "events"]
    rig.assert_history("run-1", 3)
    assert rig.holds() == [] and rig.broken == []


@pytest.mark.parametrize("hello", ["sent", "next"])
async def test_a_record_written_live_without_a_welcomed_link(make, monkeypatch, hello: str) -> None:
    """Written after the link's `hello` went out and before its welcome, the frame follows the welcome;
    written before the next hello, that hello carries the state and no frame is sent."""
    rig = make()
    carried: list[list[str]] = []
    said = rig._hello

    async def saying() -> str:
        message = await said()
        carried.append([entry["state"] for entry in codec.decode(message)["entries"]])
        return message

    monkeypatch.setattr(rig, "_hello", saying)
    await rig.controlling.submit("run-1")
    await rig.connect()
    await rig.pump()
    rig.start_engine("run-1", 4)
    rig.proxy.set_mode("cut")
    rig.proxy.set_mode("pass")
    if hello == "sent":
        await rig.connect()  # the welcome is not yet delivered
        await rig.emit("run-1", 2)
    else:
        unlinked = Ingestor(
            store=rig.records, query=rig._query, report=rig.session.report, run_root=rig.run_root,
            clock=FakeClock(),
        )
        await unlinked.ingest()
        assert rig.assignment("run-1")["state"] == "live"
        await rig.connect()
        await rig.pump()
        await rig.emit("run-1", 2)
    await rig.settle()

    assert carried[-1] == ["pending" if hello == "sent" else "live"]
    assert rig.assignment("run-1")["state"] == "live"
    live_frames = ["live"] if hello == "sent" else []
    assert spoken(rig, rig.proxy.links[-1].number) == [*live_frames, "events", "events"]
    rig.assert_history("run-1", 2)
    assert rig.holds() == [] and rig.broken == []


class FailingAssignments(Filesystem):
    """Fails one step of every write under ``assignments/`` while `failing`, and counts the syncs of
    that directory that succeeded."""

    def __init__(self, step: str) -> None:
        self.step = step
        self.failing = True
        self.synced = 0

    def rename(self, source: str, target: str) -> None:
        if self.failing and self.step == "rename" and Path(target).parent.name == "assignments":
            raise OSError(errno.EIO, "no rename")
        super().rename(source, target)

    def fsync_dir(self, directory: str) -> None:
        if Path(directory).name == "assignments":
            if self.failing and self.step == "fsync_dir":
                raise OSError(errno.EIO, "no sync")
            self.synced += 1
        super().fsync_dir(directory)


@pytest.mark.parametrize("then", ["live", "exited"])
@pytest.mark.parametrize("step", ["rename", "fsync_dir"])
async def test_a_failed_live_write_is_made_again_before_the_live_frame_and_any_event(
    make, monkeypatch, step: str, then: str
) -> None:
    """Whether the record still reads ``pending`` or already ``live``, and whether or not its engine
    has exited by the next look."""
    rig = make()
    await running(rig, "run-1")
    link = rig.proxy.links[-1].number
    rig.records.fs = disk = FailingAssignments(step)

    for _ in range(2):
        await rig.emit("run-1", 1)
        assert rig.assignment("run-1")["state"] == ("pending" if step == "rename" else "live")
        assert spoken(rig, link) == [] and rig.records.buffer("run-1", 1) == []
    disk.failing, disk.synced = False, 0
    if then == "exited":
        rig.engines["run-1"].kill()

        async def exited(run: str, assignment: str) -> dict:
            return reply("exited", outcome="failed", evidence="killed")

        monkeypatch.setattr(rig, "_query", exited)
    said = rig.session.live

    async def saying(record) -> None:
        assert disk.synced == 1, "the frame ran ahead of the durable record"
        await said(record)

    monkeypatch.setattr(rig.session, "live", saying)
    await rig.ingest()
    await rig.settle()

    assert rig.assignment("run-1")["state"] == "live"
    assert spoken(rig, link) == ["live", "events", "events"]
    rig.assert_history("run-1", 2)
    assert rig.holds() == [] and rig.broken == []


async def test_a_hello_carries_live_only_once_a_failed_write_of_it_is_durable(make) -> None:
    rig = make()
    await running(rig, "run-1")
    rig.records.fs = disk = FailingAssignments("fsync_dir")
    await rig.emit("run-1", 1)
    rig.proxy.set_mode("cut")
    rig.proxy.set_mode("pass")

    async with rig.records.scan() as scan:
        with pytest.raises(ScanFailed):
            scan.snapshot()
    disk.failing, disk.synced = False, 0
    await rig.connect()
    assert disk.synced == 1
    await rig.pump()
    await rig.emit("run-1", 1)
    await rig.settle()

    # the hello said it, so no frame does
    assert spoken(rig, rig.proxy.links[-1].number) == ["events", "events"]
    rig.assert_history("run-1", 2)
    assert rig.holds() == [] and rig.broken == []


async def test_a_dead_assignment_frame_of_a_held_run_never_blocks_another_run(make) -> None:
    rig = make()
    await rig.connect()
    lose(rig, "assignment", sender=frames.CONTROLLER, count=1)
    lose(rig, "nack", sender=frames.WORKER)
    await rig.controlling.submit("run-1")
    await rig.controlling.submit("run-2")
    await rig.pump()  # run-2's assignment waits at the worker behind run-1's, which was lost
    assert rig.records.assignments() == []
    rig.controlling.hold("run-1")

    await rig.interval()

    assert rig.link is None  # the link ends rather than send the held run's assignment again
    assert seam.hits()["end_link_on_dead_frame"] > 0
    restore(rig)
    await rig.connect()
    await rig.settle()
    assert [record["run"] for record in rig.records.assignments()] == ["run-2"]
    rig.start_engine("run-2", 8)
    count = rig.random.randint(2, 6)
    await rig.emit("run-2", count)
    await rig.settle()
    rig.assert_history("run-2", count)
    assert rig.held_runs() == {"run-1"} and rig.broken == []


async def test_frames_of_a_held_run_never_block_the_frames_after_them(make) -> None:
    rig = make()
    await running(rig, "run-1", "run-2")
    rig.controlling.hold("run-1")
    total = 0
    for _ in range(4):
        step = rig.random.randint(1, 3)
        total += step
        await rig.emit("run-1", step)  # numbered before run-2's of the same round
        await rig.emit("run-2", step)
        await rig.pump()
        rig.assert_history("run-2", total)
    await rig.settle()

    assert rig.committed("run-1") == []
    assert rig.held_runs() == {"run-1"} and rig.broken == []
    assert len(rig.proxy.links) == 1


# ---- (4) stale frames ------------------------------------------------------------------------------


@pytest.mark.parametrize("sender", [frames.WORKER, frames.CONTROLLER])
async def test_every_frame_of_an_earlier_link_is_stale(make, sender: str) -> None:
    """Both ways: each frame a superseded link carried, delivered again to the current ends."""
    rig = make(window=3)
    await running(rig, "run-1")
    lose(rig, "events", count=1, match=of_seq(2))  # so that a nack is among them
    lose(rig, "event_ack", sender=frames.CONTROLLER)  # and a position query
    await rig.emit("run-1", 6)
    await rig.pump()
    await rig.interval()
    await rig.interval()
    restore(rig)
    await rig.settle()
    rig.proxy.set_mode("cut")
    restore(rig)
    await rig.connect()
    await rig.settle()
    earlier = [message for number, by, message in rig.sent if number == 1 and by == sender]
    earlier = [message for message in earlier if codec.decode(message)["type"] != "welcome"]
    types = {codec.decode(message)["type"] for message in earlier}
    expected = {
        frames.WORKER: {"accepted", "events", "link_ack", "position_query"},
        frames.CONTROLLER: {"assignment", "link_ack", "event_ack", "nack"},
    }[sender]
    assert expected <= types
    catalogue, watermarks = rig.catalogue(), rig.records.watermarks()
    records, sent, applied = rig.records.assignments(), len(rig.sent), rig.link.inbound.applied

    rig.random.shuffle(earlier)
    for message in earlier:
        if sender == frames.WORKER:
            rig.give_controller(rig.link.connection, message)
        else:
            await rig.give_worker(message)
    rig.collect()

    assert len(rig.sent) == sent  # nothing is answered
    assert rig.catalogue() == catalogue and rig.records.watermarks() == watermarks
    assert rig.records.assignments() == records
    assert rig.link.inbound.applied == applied and rig.broken == []


# ---- completion: the `finished` frame and what follows the verdict ---------------------------------

PENDING = "SELECT run_id, outcome, final_position FROM completion_pending"
VERDICTS = "SELECT run_id, outcome, final_position FROM verdicts"


async def test_a_dropped_finished_frame_is_sent_again(make) -> None:
    rig = make()
    count = rig.random.randint(2, 6)
    await running(rig, "run-1", events=count)
    await rig.emit("run-1", count)
    await rig.pump()
    rule = lose(rig, "finished", sender=frames.WORKER, count=1)

    await rig.end("run-1")
    await rig.pump()

    assert rule.applied == 1 and rig.rows(PENDING) == []  # and no later frame shows the loss
    assert await progressed(rig, 1, count) == 1
    assert rig.rows(PENDING) == [("run-1", "succeeded", count)] == rig.rows(VERDICTS)


LINK_FRAMES = ("accepted", "live", "events", "finished")
LINK_ORDERS = list(itertools.permutations(range(len(LINK_FRAMES))))


@pytest.mark.parametrize(
    "order", LINK_ORDERS, ids=["-".join(LINK_FRAMES[n] for n in order) for order in LINK_ORDERS]
)
async def test_accepted_live_events_and_finished_apply_in_link_order(make, monkeypatch, order) -> None:
    rig = make()
    applied: list[tuple[str, int]] = []
    receive = assignments.receive_frame

    def receiving(*arguments):
        classified = receive(*arguments)
        if classified.frame is not None and classified.frame.numbered:
            applied.append((classified.frame.type, classified.frame["number"]))
        return classified

    monkeypatch.setattr(assignments, "receive_frame", receiving)
    # the four frames' first sending is held; a nack is lost, so only the releases below deliver them
    rig.proxy.set_mode("delay", sender=frames.WORKER, match=of_type(*LINK_FRAMES), count=len(LINK_FRAMES))
    lose(rig, "nack", sender=frames.CONTROLLER)
    await rig.controlling.submit("run-1")
    await rig.connect()
    await rig.pump()
    rig.start_engine("run-1", 1)
    await rig.emit("run-1", 1)
    await rig.end("run-1")
    held = rig.proxy.held()
    assert [codec.decode(one.data)["type"] for one in held] == list(LINK_FRAMES)

    for index in order:
        rig.proxy.release(held[index])
        await rig.pump()
    await rig.settle()

    assert applied == [(kind, number) for number, kind in enumerate(LINK_FRAMES, 1)]
    rig.assert_history("run-1", 1)
    assert rig.rows("SELECT delivery FROM assignments") == [("accepted",)]
    assert rig.rows(PENDING) == [("run-1", "succeeded", 1)] == rig.rows(VERDICTS)
    assert rig.holds() == [] and rig.broken == [] and len(rig.proxy.links) == 1


def catalogue_files(rig: Rig) -> list[bytes]:
    """The catalogue, its ``-wal`` and its ``-shm``, byte for byte."""
    return [Path(f"{rig.database}{suffix}").read_bytes() for suffix in ("", "-wal", "-shm")]


@pytest.mark.parametrize("welcome_arrives", ["before_the_current_one", "after_the_current_one"])
async def test_stale_frames_both_ways_after_settlement_change_no_byte(make, judging, welcome_arrives: str) -> None:
    """Once the verdict stands: every frame of the first link, delivered again, and the `welcome` of a
    link that was superseded before it arrived, before the current link's `welcome` and after it."""
    rig = make(window=3)
    count = rig.random.randint(4, 7)
    await running(rig, "run-1", events=count)
    lose(rig, "events", count=1, match=of_seq(2))  # so that a nack is among them
    lose(rig, "event_ack", sender=frames.CONTROLLER)  # and a position query
    await rig.emit("run-1", count)
    await rig.end("run-1")
    await rig.pump()
    await rig.interval()
    await rig.interval()
    restore(rig)
    await rig.settle()
    assert rig.rows(PENDING) == [("run-1", "succeeded", count)] == rig.rows(VERDICTS)
    rig.proxy.set_mode("cut")
    restore(rig)
    rig.proxy.set_mode("delay", sender=frames.CONTROLLER, match=of_type("welcome"), count=1)
    await rig.connect()  # this link's welcome is kept
    [welcome] = rig.proxy.held()
    rig.proxy.set_mode("cut")
    restore(rig)
    await rig.connect()
    if welcome_arrives == "after_the_current_one":
        await rig.settle(within=DRAIN + 1)

    earlier = [(by, message) for number, by, message in rig.sent if number == 1]
    types = {(by, codec.decode(message)["type"]) for by, message in earlier}
    assert {(frames.WORKER, kind) for kind in ("accepted", "live", "events", "finished")} <= types
    assert {(frames.WORKER, kind) for kind in ("link_ack", "position_query")} <= types
    assert {(frames.CONTROLLER, kind) for kind in ("welcome", "assignment", "link_ack", "event_ack", "nack")} <= types

    def state() -> tuple:
        return (
            rig.catalogue(), rig.records.watermarks(), rig.records.assignments(), rig.records.binding(),
            rig.link.link, rig.link.inbound.applied,
        )

    before, sent = state(), len(rig.sent)
    judging.counting = False
    files = catalogue_files(rig)

    assert welcome.link.superseded
    if welcome_arrives == "after_the_current_one":
        rig.proxy.release(welcome)
        await rig.give_worker(rig.to_worker.popleft())
    else:
        await rig.give_worker(welcome.data)  # ahead of the current link's, which is on its way
    rig.random.shuffle(earlier)
    for by, message in earlier:
        if by == frames.WORKER:
            rig.give_controller(rig.link.connection, message)
        else:
            await rig.give_worker(message)
    rig.collect()

    assert catalogue_files(rig) == files
    assert state() == before and len(rig.sent) == sent and rig.broken == []  # nothing is answered

    await rig.settle(within=DRAIN + 1)  # the current link goes on

    assert rig.catalogue() == before[0] and rig.holds() == [] and rig.broken == []


# ---- (5) command frames ----------------------------------------------------------------------------

LINK_COMMANDED = ("command-c-1", "command-c-2", "live", "events")
COMMAND_ORDERS = list(itertools.permutations(range(len(LINK_COMMANDED))))


def answered(command: str, result: int) -> dict:
    return {"ok": True, "id": command, "state": "answered", "answer": "ok", "result": result}


async def commandable(rig: Rig, run: str = "run-1", **script) -> None:
    """A link on which `run` is assigned and live, its engine, told `script` too, holding with no
    event to emit."""
    await rig.controlling.submit(run)
    await rig.connect()
    await rig.settle()
    rig.start_engine(run, 0, **script)
    await rig.ingest()
    await rig.settle()
    assert rig.assignment(run)["state"] == "live"


async def intervals_until(rig: Rig, request: asyncio.Task) -> int:
    """Retransmit intervals, at most `DRAIN`, until the client has its reply; how many it took."""
    for taken in range(1, DRAIN + 1):
        await rig.interval()
        await rig.serve()
        if request.done():
            return taken
    raise AssertionError(f"no reply after {DRAIN} intervals")


@pytest.mark.parametrize(
    ("lost", "sender"), [("command", frames.CONTROLLER), ("result", frames.WORKER)], ids=["command", "result"]
)
async def test_a_dropped_command_frame_or_result_is_sent_again(make, lost: str, sender: str) -> None:
    rig = make()
    await commandable(rig)
    rule = lose(rig, lost, sender=sender, count=1)

    request = await rig.ask()
    await rig.serve()

    assert rule.applied == 1 and not request.done()  # and no later frame shows the loss
    assert rig.counted() == ([] if lost == "command" else [("c-1", 1)])
    assert await intervals_until(rig, request) == 1
    assert await request == answered("c-1", 1)
    await rig.settle()
    assert rig.counted() == [("c-1", 1)]
    assert len(rig.proxy.links) == 1 and rig.broken == [] and rig.holds() == []


@pytest.mark.parametrize(
    "order", COMMAND_ORDERS, ids=["-".join(LINK_COMMANDED[n] for n in order) for order in COMMAND_ORDERS]
)
async def test_command_frames_reordered_with_live_and_events_apply_in_link_order(make, monkeypatch, order) -> None:
    """Both directions of one link: two `command` frames on their way down while the run's `live` and
    `events` frames are on their way up, released in every order."""
    rig = make()
    up: list[tuple[str, int]] = []  # the worker's numbered frames, as the controller applies them
    down: list[str] = []  # the command ids, as the worker takes them
    receive, take = assignments.receive_frame, rig.commands.receive

    def receiving(*arguments):
        classified = receive(*arguments)
        if classified.frame is not None and classified.frame.numbered:
            up.append((classified.frame.type, classified.frame["number"]))
        return classified

    async def taking(frame_type, command, *rest):
        down.append(command)
        return await take(frame_type, command, *rest)

    monkeypatch.setattr(assignments, "receive_frame", receiving)
    monkeypatch.setattr(rig.commands, "receive", taking)
    await running(rig, "run-1", events=1)
    # the first sending of the four is held; a nack is lost, so only the releases deliver them
    rig.proxy.set_mode("delay", match=of_type("command", "live", "events"), count=len(LINK_COMMANDED))
    lose(rig, "nack")
    requests = [await rig.ask("c-1"), await rig.ask("c-2")]
    rig.collect()
    await rig.emit("run-1", 1)
    held = rig.proxy.held()
    assert [codec.decode(one.data)["type"] for one in held] == ["command", "command", "live", "events"]
    assert [codec.decode(one.data).get("command") for one in held[:2]] == ["c-1", "c-2"]

    for index in order:
        rig.proxy.release(held[index])
        await rig.pump()
    await rig.serve(looks=5)

    assert down == ["c-1", "c-2"]
    assert up == [(kind, number) for number, kind in enumerate(("accepted", "live", "events", "result", "result"), 1)]
    replies = [await request for request in requests]
    assert sorted(one["result"] for one in replies) == [1, 2]
    assert replies == [answered(one["id"], one["result"]) for one in replies]
    assert sorted(rig.counted()) == sorted((one["id"], one["result"]) for one in replies)
    await rig.settle()
    rig.assert_history("run-1", 1)
    assert len(rig.proxy.links) == 1 and rig.broken == [] and rig.holds() == []
