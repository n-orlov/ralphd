"""Link order, retransmission and event acks (PRD P.11).

`Wire` joins the real controller's link handling and the real worker session over two queues that the
test moves, drops and reorders by hand. Each end has its own fake clock, so a retransmit interval
passes when the test says so. Events are written by the fake engine and taken by the real ingestion.
"""

from __future__ import annotations

import asyncio
import errno
import os
from collections import deque
from collections.abc import Callable
from pathlib import Path

import pytest

from ralphd.testing.distfake import manifests
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import audit, commands, delivery, links
from ralphd.dist.protocol import codec, engine_records, frames, seam
from ralphd.dist.protocol.durable import Filesystem, read_record
from ralphd.dist.protocol.manifest import ACK_REFUSAL_KIND, HISTORY_KIND
from ralphd.dist.worker.commands import Commands
from ralphd.dist.worker.ingest import HistoryUnavailable, Ingestor, read_event
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.scan import Scanner
from ralphd.dist.worker.session import EVENT_WINDOW, Session, Unacceptable
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.engine import FakeEngine
from ralphd.testing.distfake.launcher_answers import live, reply
from tests.component.distributed.test_dist_dispatch import Controlling

pytestmark = pytest.mark.component

# the retransmit interval of both ends
INTERVAL = 5
DELIVERY = "SELECT run_id, delivery FROM assignments ORDER BY run_id"


class Connection:
    """What the controller writes to: the welcome, and whether it was cut."""

    def __init__(self) -> None:
        self.transport = self
        self.cut = False
        self.sent: list[str] = []

    async def send(self, message, text=None) -> None:
        self.sent.append(message)

    def abort(self) -> None:
        self.cut = True


ANSWERS = "SELECT command_id, answer FROM command_bindings ORDER BY rowid"


def decoded(message: str) -> dict:
    return codec.decode(message)


def kinds(messages) -> list[str]:
    return [decoded(message)["type"] for message in messages]


def of_type(messages, kind: str) -> list[dict]:
    return [fields for message in messages if (fields := decoded(message))["type"] == kind]


class Wire:
    """A node's worker, node-a's unless named, and a controller with node-a and node-b registered.
    `up` holds what the worker sent and was not delivered yet, `down` what the controller did.
    `controlling` is another wire's controller, for the second node's worker beside it."""

    def __init__(
        self,
        path: Path,
        *,
        window: int = EVENT_WINDOW,
        node: str = "node-a",
        identity: str = "inst-a",
        controlling: Controlling | None = None,
    ) -> None:
        self.node, self.identity = node, identity
        self._owns_catalogue = controlling is None
        if controlling is None:
            controlling = Controlling(path)
        else:
            path.mkdir()
        self.controlling = controlling
        self.controller, self.ledger = self.controlling.controller, self.controlling.ledger
        (path / "state").mkdir()
        self.run_root = path / "runs"
        self.run_root.mkdir()
        self.records = WorkerRecords(path / "state")
        self.clock = FakeClock()  # the worker's
        self.window = window
        self.up: deque[str] = deque()
        self.down: deque[str] = deque()
        self.connection = Connection()
        self.session: Session | None = None
        self.attempt = 0
        self.reads_launcher = False  # whether a link's session reports completion tuples
        self.commands: Commands | None = None  # the worker process's command handling, if a test gives it one
        self.engines: dict[str, FakeEngine] = {}

    def close(self) -> None:
        if self.session is not None:
            self.session.close()
        if self._owns_catalogue:
            self.controlling.conn.close()

    # ---- the worker's parts ------------------------------------------------------------------------

    async def request(self, message) -> dict:
        return {"ok": True, "state": "starting", "reason": None}

    async def query(self, run: str, assignment: str) -> dict:
        """The launcher's reading, made from the engine's identity record."""
        run_dir = str(self.run_root / run)
        identity = read_record(engine_records.identity_path(run_dir), engine_records.IDENTITY_FIELDS)
        if identity is None:
            return reply("none")
        ended = identity["exit"]
        if ended is None:
            return live(assignment, marker=self.identity)
        return reply("exited", outcome=ended["outcome"], evidence="record", mark=ended["mark"])

    async def bind(self) -> None:
        return None

    async def _send(self, message: str) -> None:
        self.up.append(message)

    def _read(self, event):
        return read_event(str(self.run_root / event["run"]), event)

    # ---- the link ----------------------------------------------------------------------------------

    async def hello(self) -> str:
        """The worker's next dial: its scan and hello, not yet delivered."""
        self.attempt += 1
        sent: list[str] = []

        async def keep(message: str) -> None:
            sent.append(message)

        scanner = Scanner(
            store=self.records, bind=self.bind, query=self.query, run_root=self.run_root, node=self.node,
            identity=self.identity, clock=FakeClock(),
        )
        assert (await scanner.hello(self.attempt, keep)).failed is None
        [message] = sent
        return message

    async def connect(self, alter: Callable[[str], str] | None = None) -> None:
        """A new link: hello, welcome and what the controller queues after it. With `alter`, the
        `hello` reaches the controller as that returns it."""
        if self.session is not None:
            self.session.close()
        message = await self.hello()
        if alter is not None:
            message = alter(message)
        self.connection = Connection()
        admission, link = links.accept_hello(self.controller, self.ledger, message, self.connection)
        assert admission.outcome == "admitted", admission
        await links.admit(self.controller, self.ledger, admission, link, self.connection)
        self.session = Session(
            store=self.records,
            launches=Launches(store=self.records, request=self.request, clock=FakeClock(), delay=lambda n: 1),
            send=self._send,
            node=self.node,
            identity=self.identity,
            clock=self.clock,
            retransmit_interval=INTERVAL,
            read_event=self._read,
            read_launcher=self.query if self.reads_launcher else None,
            window=self.window,
            commands=self.commands,
        )
        self.up, self.down = deque(), deque(self.connection.sent)

    @property
    def linked(self) -> bool:
        return self.identity in self.controller.links

    def collect(self) -> None:
        """Move what the controller queued onto the wire."""
        link = self.controller.links.get(self.identity)
        while link is not None and not link.outbox.empty():
            self.down.append(link.outbox.get_nowait())

    def give_up(self, message: str) -> bool:
        """Deliver one frame to the controller; false when that ended the link."""
        if links.receive(self.controller, self.ledger, self.node, self.identity, message):
            return True
        delivery.end_link(self.controller, self.ledger, self.identity, decoded(message)["link"], "error")
        self.connection.abort()
        return False

    async def give_down(self, message: str) -> None:
        await self.session.handle(message)

    async def pump(self, lose: tuple[str, ...] = ()) -> None:
        """Deliver everything, both ways, until nothing is in flight. The controller's frames of the
        types in `lose` are lost."""
        for _ in range(1000):
            self.collect()
            if self.down:
                message = self.down.popleft()
                if decoded(message)["type"] not in lose:
                    await self.give_down(message)
            elif self.up:
                self.give_up(self.up.popleft())
            else:
                return
        raise AssertionError("the link never fell quiet")

    def take_up(self) -> list[str]:
        """What the worker sent, taken off the wire."""
        found, self.up = list(self.up), deque()
        return found

    def take_down(self) -> list[str]:
        self.collect()
        found, self.down = list(self.down), deque()
        return found

    async def interval(self) -> None:
        """One retransmit interval at both ends."""
        self.clock.advance(INTERVAL)
        self.controller.clock.advance(INTERVAL)
        for _ in range(5):
            await asyncio.sleep(0)

    # ---- the catalogue -----------------------------------------------------------------------------

    def rows(self, sql: str) -> list:
        return self.ledger.read(lambda view: view.rows(sql))

    async def submit(self, *runs: str) -> None:
        for run in runs:
            await self.controlling.submit(run)

    def committed(self, run: str = "run-1") -> list[int]:
        """The seqs of the run's events in the catalogue."""
        return [seq for (seq,) in self.rows(f"SELECT seq FROM events WHERE run_id = '{run}' ORDER BY seq")]

    # ---- the engine and the buffer -----------------------------------------------------------------

    def engine(self, run: str, events: int, *, emitted: int | None = None, outcome: str = "succeeded") -> None:
        """Run `run`'s engine of `events` events, holding after the last, and have it emit `emitted`
        of them now (all without one)."""
        assignment = next(one for one in self.records.assignments() if one["run"] == run)["assignment"]
        engine = FakeEngine(
            self.run_root / run,
            assignment=assignment,
            epoch=1,
            marker=self.identity,
            payload=codec.canonical_dumps(
                {"events": events, "hold_at": events, "hold_timeout": 120, "outcome": outcome}
            ).decode(),
            clock=FakeClock(),
        )
        assert engine.start()
        self.engines[run] = engine
        self.emit(run, events if emitted is None else emitted)

    def emit(self, run: str, events: int) -> None:
        """`run`'s engine emits `events` more."""
        for _ in range(events):
            assert self.engines[run].step()

    def end(self, run: str = "run-1") -> None:
        """Let `run`'s engine, holding after its last event, exit."""
        self.engines[run].release()
        assert self.engines[run].step() and self.engines[run].done

    async def ingest(self) -> None:
        ingestor = Ingestor(
            store=self.records, query=self.query, report=self.session.report, run_root=self.run_root,
            clock=FakeClock(), buffered=self.session.publish,
        )
        await ingestor.ingest()

    def buffered(self, run: str = "run-1") -> list[int]:
        return [record["seq"] for record in self.records.buffer(run, 1)]

    def watermark(self, run: str = "run-1") -> int:
        return self.records.watermark(run, 1)


@pytest.fixture
def wire(tmp_path):
    seam.reset_hits()
    one = Wire(tmp_path)
    yield one
    one.close()


async def assigned(wire: Wire, *runs: str) -> None:
    """A link on which every run of `runs` is assigned and accepted, all acks delivered."""
    await wire.submit(*runs)
    await wire.connect()
    await wire.pump()


def numbers(messages) -> list[tuple[str, int]]:
    return [(one["type"], one["number"]) for message in messages if "number" in (one := decoded(message))]


# ---- (1) numbers and order ------------------------------------------------------------------------


async def test_each_end_numbers_its_frames_from_1_after_each_welcome(wire) -> None:
    await wire.submit("run-1", "run-2")
    for _ in range(2):
        await wire.connect()
        down = wire.take_down()
        for message in down:
            await wire.give_down(message)

        assert numbers(down) == [("assignment" if wire.attempt == 1 else "resend", n) for n in (1, 2)]
        assert numbers(wire.up) == [("accepted", 1), ("accepted", 2)]
        wire.take_up()  # lost: the next welcome resends the two, still `sent`


async def test_the_controller_applies_frames_in_number_order(wire) -> None:
    await wire.submit("run-1", "run-2")
    await wire.connect()
    for message in wire.take_down():
        await wire.give_down(message)
    first, second = [message for message in wire.take_up() if decoded(message)["type"] == "accepted"]

    assert wire.give_up(second)

    assert wire.rows(DELIVERY) == [("run-1", "sent"), ("run-2", "sent")]
    [nack] = wire.take_down()
    assert (decoded(nack)["type"], decoded(nack)["missing"]) == ("nack", 1)

    assert wire.give_up(first)

    assert wire.rows(DELIVERY) == [("run-1", "accepted"), ("run-2", "accepted")]
    [ack] = of_type(wire.take_down(), "link_ack")
    assert ack["dispositions"] == [{"number": n, "disposition": "applied"} for n in (1, 2)]
    assert seam.hits()["link_order"] > 0


async def test_the_worker_applies_frames_in_number_order(wire) -> None:
    await wire.submit("run-1", "run-2")
    await wire.connect()
    welcome, first, second = wire.take_down()
    await wire.give_down(welcome)

    await wire.give_down(second)

    assert wire.records.assignments() == []
    assert [(one["type"], one["missing"]) for one in map(decoded, wire.take_up())] == [("nack", 1)]

    await wire.give_down(first)

    sent = wire.take_up()
    assert [one["run"] for one in of_type(sent, "accepted")] == ["run-1", "run-2"]
    [ack] = of_type(sent, "link_ack")
    assert ack["dispositions"] == [{"number": n, "disposition": "applied"} for n in (1, 2)]


def changed(message: str, **fields) -> str:
    return codec.canonical_dumps({**decoded(message), **fields}).decode()


async def test_a_repeat_at_the_controller_is_acked_again_and_an_unequal_one_ends_the_link(wire) -> None:
    await wire.submit("run-1")
    await wire.connect()
    for message in wire.take_down():
        await wire.give_down(message)
    [accepted] = [message for message in wire.take_up() if decoded(message)["type"] == "accepted"]
    assert wire.give_up(accepted)
    acked = of_type(wire.take_down(), "link_ack")

    assert wire.give_up(accepted)

    assert of_type(wire.take_down(), "link_ack") == acked and wire.linked

    assert not wire.give_up(changed(accepted, epoch=2))

    assert not wire.linked and wire.rows("SELECT * FROM stop") == []


async def test_a_repeat_at_the_worker_is_acked_again_and_an_unequal_one_ends_the_link(wire) -> None:
    await wire.submit("run-1")
    await wire.connect()
    welcome, assignment = wire.take_down()
    await wire.give_down(welcome)
    await wire.give_down(assignment)
    sent = wire.take_up()

    await wire.give_down(assignment)

    assert wire.take_up() == [one for one in sent if decoded(one)["type"] == "link_ack"]

    with pytest.raises(Unacceptable):
        await wire.give_down(changed(assignment, generation=decoded(assignment)["generation"] + 1))


# ---- (2) retransmission ---------------------------------------------------------------------------


async def test_the_worker_retransmits_the_same_bytes_every_interval_until_the_link_ack(wire) -> None:
    await wire.submit("run-1")
    await wire.connect()
    for message in wire.take_down():
        await wire.give_down(message)
    [accepted] = [message for message in wire.take_up() if decoded(message)["type"] == "accepted"]

    for _ in range(4):
        await wire.interval()
        assert wire.take_up() == [accepted]

    wire.give_up(accepted)
    await wire.pump()
    await wire.interval()

    assert wire.take_up() == [] and wire.clock.next_deadline() is None


async def test_the_controller_retransmits_the_same_bytes_every_interval_until_the_link_ack(wire) -> None:
    await wire.submit("run-1")
    await wire.connect()
    welcome, assignment = wire.take_down()
    await wire.give_down(welcome)

    for _ in range(4):
        await wire.interval()
        assert wire.take_down() == [assignment]

    await wire.give_down(assignment)
    await wire.pump()
    await wire.interval()

    assert wire.take_down() == [] and wire.controller.clock.next_deadline() is None
    assert wire.rows(DELIVERY) == [("run-1", "accepted")]


async def test_a_nack_has_the_missing_frame_sent_at_once(wire) -> None:
    await wire.submit("run-1", "run-2")
    await wire.connect()
    welcome, first, second = wire.take_down()
    await wire.give_down(welcome)
    await wire.give_down(second)  # `first` is lost
    [nack] = wire.take_up()

    wire.give_up(nack)

    assert wire.take_down() == [first]


def settle(wire: Wire) -> None:
    """A verdict on run-1's assignment."""
    [assignment] = wire.rows("SELECT assignment_id FROM assignments")[0]
    wire.controlling.write("INSERT INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position, committed_generation) VALUES ('run-1', 1, ?, 'failed', '{}', 0, 2)", (assignment,))


def abort_bound(wire: Wire) -> None:
    """An abort bound to run-1's assignment, after which its launch authority is never sent again."""
    [assignment] = wire.rows("SELECT assignment_id FROM assignments")[0]
    for statement in manifests.bound("c-1", run="run-1", assignment=assignment, generation=9, kind="abort"):
        wire.controlling.write(*statement)


DEATHS = {
    "held": lambda wire: wire.controlling.hold("run-1"),
    "stopped": lambda wire: wire.controlling.stop(),
    "settled": settle,
    "abort_bound": abort_bound,
}


@pytest.mark.parametrize("death", DEATHS)
async def test_a_frame_that_would_now_be_refused_ends_the_link_and_is_not_sent_again(wire, death: str) -> None:
    await wire.submit("run-1")
    await wire.connect()
    welcome, _ = wire.take_down()  # the assignment is lost
    await wire.give_down(welcome)
    DEATHS[death](wire)

    await wire.interval()

    assert wire.take_down() == [] and not wire.linked and wire.connection.cut
    assert wire.rows("SELECT node, cause FROM node_disconnects") == [("node-a", "closed")]
    assert wire.controller.clock.next_deadline() is None
    assert seam.hits()["end_link_on_dead_frame"] > 0


async def test_a_superseded_link_retransmits_nothing(wire) -> None:
    await wire.submit("run-1")
    await wire.connect()
    old = wire.controller.links["inst-a"]

    await wire.connect()

    assert old.unacked == {} and old.timer is None


# ---- (3) events -----------------------------------------------------------------------------------


class Answering(Wire):
    """A `Wire` whose worker handles commands, its answers going out on the newest link. An
    assignment's record stays ``pending``, so a command for it is answered `superseded` at once."""

    def __init__(self, path: Path, **kwargs) -> None:
        super().__init__(path, **kwargs)

        async def answered(command, binding, reply) -> None:
            await self.session.result(command, binding, reply)

        self.commands = Commands(
            store=self.records, run_root=self.run_root, query=self.query, request=self.request,
            clock=FakeClock(), answered=answered,
        )

    def bind_command(self, command: str, run: str = "run-1") -> None:
        """The client's command, bound and queued for the worker."""
        commands.request(self.controller, self.ledger, command, run, "note", "{}", principal=audit.LOCAL)

    async def told(self, *bindings: tuple[str, str]) -> list[str]:
        """The runs of `bindings` assigned and accepted, and each (id, run) bound: the command frames,
        taken off the wire."""
        await assigned(self, *dict.fromkeys(run for _, run in bindings))
        for command, run in bindings:
            self.bind_command(command, run)
        return self.take_down()


async def emitted(wire: Wire, events: int = 3, runs: tuple[str, ...] = ("run-1",)) -> None:
    """Assigned runs whose engines have emitted `events` events each, ingested and sent."""
    await assigned(wire, *runs)
    for run in runs:
        wire.engine(run, events)
    await wire.ingest()


async def test_events_are_sent_from_the_buffer_and_stay_until_an_event_ack(wire) -> None:
    await emitted(wire)

    sent = of_type(wire.up, "events")
    assert [(one["number"], one["events"]) for one in sent] == [
        (n + 1, [{"seq": n, "content": {"assignment": sent[0]["assignment"], "epoch": 1, "n": n}}]) for n in (1, 2, 3)
    ]
    await wire.pump(lose=("event_ack",))  # committed, and no event ack arrives

    assert wire.committed() == [1, 2, 3]
    assert (wire.watermark(), wire.buffered()) == (0, [1, 2, 3])


async def test_applied_events_are_asked_after_until_an_event_ack_covers_them(wire) -> None:
    await emitted(wire)
    for message in wire.take_up():
        wire.give_up(message)
    acks = []
    for message in wire.take_down():
        if decoded(message)["type"] == "event_ack":
            acks.append(message)  # held back
        else:
            await wire.give_down(message)
    assert [decoded(message)["position"] for message in acks] == [1, 2, 3]

    for covering, watermark, kept in ((None, 0, [1, 2, 3]), (acks[1], 2, [2, 3])):
        if covering is not None:
            await wire.give_down(covering)
        for _ in range(2):
            await wire.interval()
            sent = wire.take_up()
            assert [(one["run"], one["epoch"]) for one in of_type(sent, "position_query")] == [("run-1", 1)]
            assert kinds(sent) == ["position_query"]  # no numbered frame is sent again
            wire.give_up(sent[0])
            assert [one["position"] for one in of_type(wire.take_down(), "event_ack")] == [3]  # lost
        assert (wire.watermark(), wire.buffered()) == (watermark, kept)

    await wire.interval()
    await wire.pump()
    await wire.interval()

    assert (wire.watermark(), wire.buffered(), wire.take_up()) == (3, [3], [])
    assert wire.clock.next_deadline() is None
    assert seam.hits()["event_ack_recovery"] > 0


async def test_a_lost_event_ack_is_recovered_by_a_position_query(wire) -> None:
    await emitted(wire)
    await wire.pump(lose=("event_ack",))
    assert wire.watermark() == 0

    await wire.interval()
    await wire.pump()

    assert wire.watermark() == 3


async def test_an_event_equal_to_the_committed_one_is_acked_and_changes_nothing(wire) -> None:
    await emitted(wire)
    first, second, third = wire.take_up()
    wire.give_up(first)
    wire.give_up(second)
    wire.take_down()
    before = wire.rows("SELECT * FROM events"), wire.rows("SELECT * FROM event_cursors")

    assert wire.give_up(changed(third, events=decoded(first)["events"]))  # event 1 again, a new number

    down = wire.take_down()
    assert [one["disposition"] for ack in of_type(down, "link_ack") for one in ack["dispositions"]] == ["applied"]
    assert [one["position"] for one in of_type(down, "event_ack")] == [2]
    assert (wire.rows("SELECT * FROM events"), wire.rows("SELECT * FROM event_cursors")) == before
    assert wire.rows("SELECT * FROM holds") == []


async def test_a_refused_event_stays_buffered_and_is_not_asked_after(wire) -> None:
    await assigned(wire, "run-1", "run-2")
    wire.engine("run-1", 2)
    wire.engine("run-2", 2)
    wire.controlling.hold("run-1")
    await wire.ingest()

    refused = {one["number"] for one in of_type(wire.up, "events") if one["run"] == "run-1"}
    held, others = [], []
    while wire.up:
        wire.give_up(wire.up.popleft())
        for message in wire.take_down():
            for ack in of_type([message], "link_ack"):
                for one in ack["dispositions"]:
                    (held if one["number"] in refused else others).append(one["disposition"])
            if decoded(message)["type"] != "event_ack":  # run-2's are lost: it is asked after
                await wire.give_down(message)

    assert held == ["refused", "refused"] and others == ["applied", "applied"]  # run-2 goes on behind them
    assert (wire.committed("run-1"), wire.committed("run-2")) == ([], [1, 2])
    for _ in range(2):
        await wire.interval()
        sent = wire.take_up()
        assert [one["run"] for one in of_type(sent, "position_query")] == ["run-2"]
        assert of_type(sent, "events") == []
    assert (wire.buffered("run-1"), wire.watermark("run-1")) == ([1, 2], 0)


async def test_at_most_a_window_of_event_frames_is_unacknowledged(tmp_path) -> None:
    wire = Wire(tmp_path, window=2)
    try:
        await emitted(wire, 5)

        sent = []
        while wire.up:
            batch = wire.take_up()
            sent.append([one["events"][0]["seq"] for one in of_type(batch, "events")])
            for message in batch:
                wire.give_up(message)
            for message in wire.take_down():
                await wire.give_down(message)

        assert [seqs for seqs in sent if seqs] == [[1, 2], [3, 4], [5]]
    finally:
        wire.close()


async def test_a_reconnect_resends_from_the_position_the_welcome_carries(wire) -> None:
    await emitted(wire)
    for message in wire.take_up()[:2]:  # the third never arrives
        wire.give_up(message)
    wire.take_down()  # and no ack comes back

    await wire.connect()
    welcome = wire.down.popleft()
    assert decoded(welcome)["positions"] == [{"run": "run-1", "epoch": 1, "position": 2}]
    await wire.give_down(welcome)

    assert wire.watermark() == 2
    assert [one["events"][0]["seq"] for one in of_type(wire.up, "events")] == [3]


async def test_a_buffered_event_whose_source_is_gone_is_reported(wire) -> None:
    await assigned(wire, "run-1")
    wire.engine("run-1", 2)
    session, wire.session.read_event = wire.session, None  # buffered, and nothing sent
    await wire.ingest()
    assert wire.take_up() == []
    os.unlink(engine_records.source_path(str(wire.run_root / "run-1"), 1))

    session.read_event = wire._read
    await session.publish()
    await session.publish()

    assert [(one["kind"], one["body"]["case"]) for one in map(decoded, wire.up)] == [(HISTORY_KIND, "source_missing")]
    await wire.pump()
    assert wire.rows("SELECT run_id, cause FROM holds") == [("run-1", "history_unavailable")]


@pytest.mark.parametrize(
    ("change", "case"),
    [
        (lambda event: {**event, "inode": "0"}, "source_replaced"),
        (lambda event: {**event, "end": 1 << 20}, "shorter_than_offset"),
        (lambda event: {**event, "start": event["start"] + 1}, "hash_differs"),
    ],
    ids=["another_file", "shorter", "other_bytes"],
)
async def test_an_event_is_read_back_only_as_it_was_verified(wire, change, case: str) -> None:
    await emitted(wire, 1)
    [event] = wire.records.buffer("run-1", 1)

    with pytest.raises(HistoryUnavailable) as lost:
        wire._read(change(event))

    assert lost.value.case == case


async def test_a_frame_of_a_superseded_link_reaches_neither_order(wire) -> None:
    await wire.submit("run-1")
    await wire.connect()
    for message in wire.take_down():
        await wire.give_down(message)
    [accepted] = [message for message in wire.take_up() if decoded(message)["type"] == "accepted"]
    await wire.connect()
    wire.take_down()

    assert wire.give_up(accepted)

    assert wire.take_down() == [] and wire.controller.links["inst-a"].inbound.applied == 0


# ---- (4) positions the worker refuses -------------------------------------------------------------

# run-1 has a record at epoch 1 and three events
REFUSED = {
    "above_produced": ("run-1", 1, 4, "above_produced"),
    "another_epoch": ("run-1", 2, 0, "not_held"),
    "another_run": ("run-2", 1, 0, "not_held"),
}


def position_frame(wire: Wire, via: str, run: str, epoch: int, position: int) -> str:
    """The frame of the current link, or of the next welcome, that gives the worker `position`."""
    if via == "welcome":
        positions = [{"run": run, "epoch": epoch, "position": position}]
        return changed(wire.down.popleft(), positions=positions)
    link = wire.controller.links["inst-a"]
    return frames.encode_frame(
        "event_ack", link=link.link, attempt=link.attempt, run=run, epoch=epoch, position=position, generation=2
    ).decode()


def kept(wire: Wire) -> tuple:
    return wire.records.watermarks(), wire.buffered(), wire.records.buffer("run-2", 1)


@pytest.mark.parametrize("via", ["event_ack", "welcome"])
@pytest.mark.parametrize("name", REFUSED)
async def test_a_position_that_cannot_be_the_workers_is_refused(wire, via: str, name: str) -> None:
    run, epoch, position, case = REFUSED[name]
    await emitted(wire)
    if via == "welcome":
        await wire.connect()
    before = kept(wire)
    queued = numbers(wire.up)

    await wire.give_down(position_frame(wire, via, run, epoch, position))

    assert kept(wire) == before
    body = {"run": run, "epoch": epoch, "position": position, "case": case}
    assert [(one["kind"], one["body"]) for one in wire.records.evidence()] == [(ACK_REFUSAL_KIND, body)]
    [report] = of_type(wire.up, "evidence")
    assert (report["kind"], report["body"]) == (ACK_REFUSAL_KIND, body)
    # it takes the next number, behind the frames queued already
    assert report["number"] == 1 + max((number for _, number in queued), default=0)
    assert seam.hits()["ack_range_check"] > 0


async def test_a_refusal_logged_but_not_durable_is_synced_before_it_is_reported(wire) -> None:
    """Its first write failed at the directory's sync; the same position comes again."""

    class FailingEvidence(Filesystem):
        failing = True

        def fsync_dir(self, directory: str) -> None:
            if self.failing and Path(directory).name == "evidence":
                raise OSError(errno.EIO, "no sync")
            super().fsync_dir(directory)

    await emitted(wire)
    wire.records.fs = fs = FailingEvidence()
    again = position_frame(wire, "event_ack", "run-1", 1, 9)
    for _ in range(2):
        with pytest.raises(OSError, match="no sync"):
            await wire.give_down(again)
        assert len(wire.records.evidence()) == 1 and of_type(wire.up, "evidence") == []

    fs.failing = False
    await wire.give_down(again)

    [report] = of_type(wire.up, "evidence")
    assert (report["id"], report["kind"]) == (1, ACK_REFUSAL_KIND)


async def test_the_position_of_the_last_event_produced_is_taken(wire) -> None:
    await emitted(wire)

    await wire.give_down(position_frame(wire, "event_ack", "run-1", 1, 3))

    assert (wire.watermark(), wire.buffered(), wire.records.evidence()) == (3, [3], [])


async def test_a_position_given_again_is_logged_once(wire) -> None:
    await emitted(wire)

    for _ in range(3):
        await wire.give_down(position_frame(wire, "event_ack", "run-1", 1, 9))

    assert len(wire.records.evidence()) == 1
    assert len(of_type(wire.up, "evidence")) == 1


@pytest.mark.parametrize("delivery", ["frame", "hello"])
async def test_a_delivered_refusal_holds_its_run_after_a_verdict_too(wire, delivery: str) -> None:
    await emitted(wire)
    await wire.pump()
    settle(wire)
    await wire.give_down(position_frame(wire, "event_ack", "run-1", 1, 9))
    assert wire.rows("SELECT run_id, cause FROM holds") == []  # not before it is delivered

    if delivery == "hello":
        wire.take_up()  # the frame is lost with its link: the next hello carries the entry
        await wire.connect()
    else:
        await wire.pump()

    # a new hello also finds the live record beside the verdict, which is a cause of its own
    assert ("run-1", "history_conflict") in wire.rows("SELECT run_id, cause FROM holds")
    assert wire.rows("SELECT run_id FROM verdicts") == [("run-1",)]
