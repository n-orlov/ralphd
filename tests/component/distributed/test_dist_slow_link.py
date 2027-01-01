"""The slow link, and the limits it shows (PRD E.2, E.3).

The controller's `serve_link` and the worker's start sequence are joined by a scripted transport in
place of the websockets, and both run on one fake clock. Of each direction the test says when a frame
that was begun is delivered whole, and when the next one may be handed over. So a frame is as slow as a
scenario wants it, and nothing depends on how fast a kernel drains.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import tempfile
from collections import deque
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from websockets.exceptions import ConnectionClosedError
from websockets.protocol import State

from ralphd.dist.controller import admin_server, calling, config, links
from ralphd.dist.protocol import codec, engine_records, frames, transport, writer
from ralphd.dist.protocol.durable import read_record
from ralphd.dist.store import consistency
from ralphd.dist.worker import link as worker_link
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.ingest import Ingestor
from ralphd.dist.worker.serving import ServedCall
from tests.component.distributed.test_dist_dispatch import ENGINE, ask
from tests.component.distributed.test_dist_worker_start import Admitting, Node
from tests.event_wait import wait_for_event_async
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

INTERVAL = 5  # both ends' heartbeat interval
DEADLINE = 15  # the controller's heartbeat deadline, and the worker's unless a test says
MIB = 1 << 20
LARGE = 900_000  # the padding of an event that is large without being the largest
TURNS = 200  # turns of the loop: enough for every task that a frame or a timer woke to block again
ANY = "*"


def kind_of(frame: str | bytes) -> str:
    return json.loads(frame)["type"]  # neither end sends a data frame here


class Pipe:
    """One direction of a connection. A frame is *begun* when its writer hands it over and *delivered*
    when the other end's reader gets it whole; in between it is in flight, and what follows it waits
    behind it. Once a frame of kind `hold` is begun it stays in flight. After a frame of kind `bar` the
    next one is not handed over until `allow`."""

    def __init__(self, clock: Any, into: asyncio.Queue) -> None:
        self.clock = clock
        self.into = into
        self.hold: str | None = None
        self.bar: str | None = None
        self.begun: list[tuple[float, str, int]] = []  # when, the kind and the size of each
        self.flying: deque[tuple[str, str]] = deque()
        self.room = asyncio.Event()
        self.room.set()

    def begin(self, frame: str) -> None:
        kind = kind_of(frame)
        self.begun.append((self.clock.monotonic(), kind, len(frame.encode())))
        if kind == self.bar:
            self.bar = None
            self.room.clear()
        if self.flying or self.hold in (kind, ANY):
            self.flying.append((kind, frame))
        else:
            self.into.put_nowait(frame)

    def allow(self) -> None:
        self.room.set()

    def deliver(self) -> str:
        kind, frame = self.flying.popleft()
        self.into.put_nowait(frame)
        return kind

    def release(self) -> None:
        self.hold = None
        while self.flying:
            self.deliver()

    def times(self, kind: str) -> list[float]:
        return [at for at, one, _ in self.begun if one == kind]

    def in_flight(self, kind: str) -> int:
        return sum(one == kind for one, _ in self.flying)


class End:
    """One end of a scripted connection, with what the two adapters ask of a websocket and its
    transport."""

    remote_address = ("127.0.0.1", 1)
    peer: End
    out: Pipe

    def __init__(self) -> None:
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.closed = False
        self.transport = self

    async def send(self, data: str | bytes, text: bool = False) -> None:
        if self.closed:
            raise ConnectionClosedError(None, None)
        self.out.begin(data if isinstance(data, str) else data.decode())

    async def recv(self) -> str:
        if (frame := await self.inbox.get()) is None:
            self.inbox.put_nowait(None)
            raise ConnectionClosedError(None, None)
        return frame

    async def drain(self) -> None:
        await self.out.room.wait()

    def get_write_buffer_size(self) -> int:
        return 0 if self.out.room.is_set() else writer.BUFFER_LIMIT

    def is_closing(self) -> bool:
        return self.closed

    @property
    def state(self) -> State:
        return State.CLOSED if self.closed else State.OPEN

    def abort(self) -> None:
        """Both ends are over, and what is in flight is lost."""
        for end in (self, self.peer):
            if not end.closed:
                end.closed = True
                end.out.flying.clear()
                end.out.room.set()
                end.inbox.put_nowait(None)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.abort()


class Timed(Node):
    deadline = DEADLINE

    def config(self, url: str) -> dict:
        configured = super().config(url)
        configured.update(
            heartbeat_interval=INTERVAL, heartbeat_deadline=self.deadline, retransmit_interval=INTERVAL,
            backoff_base=1, backoff_ceiling=1,
        )
        return configured


async def settle() -> None:
    for _ in range(TURNS):
        await asyncio.sleep(0)


class Slow:
    """node-a's worker, the controller and the scripted connections between them, on one clock."""

    def __init__(self, node: Timed, controller: Admitting, configured: dict, path: Path) -> None:
        self.node = node
        self.clock = node.clock
        self.controller = controller
        self.configured = configured
        self.catalogue = path / "catalogue.db"
        self.admin = admin_server.Admin(controller.controller, controller.ledger, catalogue=str(self.catalogue))
        self.ends: list[End] = []  # the worker's end of each connection dialled
        self.serving: list[asyncio.Task] = []
        self.hold_up: str | None = None  # what each new connection holds on its way up
        self.served: list[ServedCall] = []
        self.ingestors: list[Ingestor] = []

    async def dial(self, url: str, **kwargs: Any) -> End:
        worker, controller = End(), End()
        worker.peer, controller.peer = controller, worker
        worker.out, controller.out = Pipe(self.clock, controller.inbox), Pipe(self.clock, worker.inbox)
        worker.out.hold = self.hold_up
        self.ends.append(worker)
        serving = links.serve_link(
            self.controller.controller, self.controller.ledger, self.configured["heartbeat_deadline"], controller,
            interval=self.configured["heartbeat_interval"],
        )
        self.serving.append(asyncio.ensure_future(serving))
        return worker

    @property
    def up(self) -> Pipe:
        return self.ends[-1].out

    @property
    def down(self) -> Pipe:
        return self.ends[-1].peer.out

    @property
    def link(self) -> Any:
        """The controller's."""
        return self.controller.controller.links.get("inst-a")

    def account(self) -> tuple[int, int, int, int]:
        account = self.link.credit
        return account.free, account.unreceived, account.untaken, account.taken_places

    def rows(self, sql: str) -> list:
        return self.controller.ledger.read(lambda view: view.rows(sql))

    def disconnects(self) -> list:
        return self.rows("SELECT cause FROM node_disconnects ORDER BY id")

    async def until(self, at: float) -> None:
        """Run the clock to `at`, one deadline at a time, letting what each woke run before the next."""
        await settle()
        while (due := self.clock.next_deadline()) is not None and due <= at:
            self.clock.advance_to_next_deadline()
            await settle()
        self.clock.advance(at - self.clock.monotonic())
        await settle()

    async def welcomed(self, number: int = 1) -> None:
        def both():
            link = self.link
            return (link is not None and link.eligible and link.link >= number and len(self.ends) >= number) or None

        await wait_for_event_async(both, what="a welcomed link")
        await settle()

    async def follower(self) -> calling.Call:
        """A stream the controller opens, its head handed over by the worker."""
        calls = len(self.served)
        call = self.link.service.open("unserved", {"run": "run-1"})
        await wait_for_event_async(lambda: len(self.served) > calls or None, what="the open")
        self.served[-1].head(None, {})
        await settle()
        return call

    async def submit(self, run: str, payload: dict) -> None:
        await ask(self.admin, "submit", run=run, payload=payload)

    async def events_in_flight(self, count: int) -> None:
        """Wait until `count` `events` frames are in flight, having the worker look for them at once: no
        time passes on its clock."""

        def there():
            if self.up.in_flight("events") == count:
                return True
            self.ingestors[-1].wake()
            return None

        await wait_for_event_async(there, what=f"{count} events")
        await settle()

    def assignment(self) -> str:
        [(assignment,)] = self.rows("SELECT assignment_id FROM assignments")
        return assignment

    async def engine_wrote(self, events: int) -> None:
        """Wait until run-1's engine has marked `events` of them."""
        mark = Path(engine_records.mark_path(self.node.run_root / "run-1", 1))
        await wait_for_event_async(
            lambda: (mark.exists() and read_record(mark, engine_records.MARK_FIELDS)["count"] == events) or None,
            what=f"{events} events of the engine",
        )

    def release_engine(self) -> None:
        """Let run-1's engine go on, by its inbox and no link."""
        engine_records.send_command(
            self.node.run_root / "run-1", inbox=1, command="release", assignment=self.assignment(), epoch=1,
            kind="release",
        )


@contextlib.asynccontextmanager
async def slow_link(
    path: Path, monkeypatch: pytest.MonkeyPatch, *, worker_deadline: int = DEADLINE
) -> AsyncIterator[Slow]:
    """A welcomed link at time 0, the controller's `call_limit` left unset."""
    configured = path / "controller.json"
    configured.write_bytes(
        codec.canonical_dumps(
            {
                "listen_host": "127.0.0.1",
                "listen_port": 0,
                "catalogue": str(path / "catalogue.db"), **journalled.directories(str(path / "catalogue.db")),
                "admin_socket": str(path / "admin.sock"),
                "heartbeat_interval": INTERVAL,
                "heartbeat_deadline": DEADLINE,
            }
        )
    )
    loaded = config.load_config(str(configured))
    with tempfile.TemporaryDirectory(prefix="sl-") as short:
        node = Timed(path, Path(short), engine_command=ENGINE)
        node.deadline = worker_deadline
        controller = Admitting(path, monkeypatch, seed=False)
        controller.controller.clock = node.clock
        controller.controller.call_limit = loaded["call_limit"]
        controller.controller.retransmit_interval = loaded["heartbeat_interval"]
        one = Slow(node, controller, loaded, path)

        class Link(worker_link.SocketLink):
            def opener(self, opening: frames.Frame):
                take = super().opener(opening)
                one.served.append(take.__self__)
                return take

        class Looking(Ingestor):
            def __init__(self, **kwargs: Any) -> None:
                super().__init__(**kwargs)
                one.ingestors.append(self)

        monkeypatch.setattr(worker_start, "Ingestor", Looking)
        monkeypatch.setattr(worker_link, "SocketLink", Link)
        monkeypatch.setattr(transport, "dial", one.dial)
        try:
            await ask(one.admin, "register", node="node-a", identity="inst-a")
            async with node.launching(), node.running("ws://127.0.0.1:1"):
                await one.welcomed()
                try:
                    yield one
                finally:
                    for task in one.serving:
                        task.cancel()
                    await asyncio.gather(*one.serving, return_exceptions=True)
        finally:
            for launcher in node.launchers:
                for child in launcher.children.values():
                    child.process.kill()
                    child.process.wait()
                launcher.close()
            controller.conn.close()


def pad_events(monkeypatch: pytest.MonkeyPatch, size: int | None = None) -> None:
    """Make each `events` frame `size` bytes encoded, or its content `LARGE` bytes more."""
    encode = frames.encode_frame

    def padded(frame_type: str, **fields: Any) -> bytes:
        if frame_type != "events":
            return encode(frame_type, **fields)
        [event] = fields["events"]

        def holding(length: int) -> bytes:
            content = {**event["content"], "pad": "x" * length}
            return encode(frame_type, **{**fields, "events": [{**event, "content": content}]})

        return holding(LARGE if size is None else size - len(holding(0)))

    monkeypatch.setattr(frames, "encode_frame", padded)


# --- the writer has no deadline ------------------------------------------------------------------------


async def writer_has_no_deadline(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with slow_link(path, monkeypatch, worker_deadline=30) as slow:
        assert (slow.controller.controller.call_limit, slow.clock.monotonic()) == (15, 0)
        link = slow.link
        empty = slow.account()
        call = await slow.follower()
        charged = slow.account()
        assert charged[3] == 1 and charged[1] > 0

        # an assignment begins at 0, and the next frame may be handed over only when the test says
        slow.down.hold = slow.down.bar = "assignment"
        await slow.submit("run-1", {"events": 1, "hold_at": 1, "hold_timeout": 600})
        await wait_for_event_async(lambda: slow.down.times("assignment") or None, what="the assignment begun")
        await slow.until(5)
        call.leave()

        await slow.until(21)
        assert slow.link is link and not slow.disconnects(), "the link is live at 21"
        assert call.cancel_waits and not slow.down.times("cancel")
        await slow.until(25)
        assert slow.link is link and not slow.disconnects(), "the link is live at 25"
        assert not slow.down.times("cancel") and slow.account() == charged

        slow.down.hold = ANY
        slow.down.allow()
        assert slow.down.deliver() == "assignment"
        await wait_for_event_async(lambda: slow.down.times("cancel") or None, what="the cancel")
        assert slow.down.times("cancel") == [25]
        await slow.until(25.5)
        assert slow.account() == charged  # its place and credit wait for the answer
        await slow.until(26)
        slow.down.release()  # the cancel arrives, and the worker answers it at once
        await settle()

        assert slow.account() == empty and len(link.service) == 0 and call.outcome == calling.LEFT
        assert slow.up.times("error") == [26]
        assert slow.link is link and not slow.disconnects()


async def test_a_writer_that_cannot_hand_over_for_25_seconds_keeps_the_link(tmp_path, monkeypatch) -> None:
    await writer_has_no_deadline(tmp_path, monkeypatch)


async def test_the_writer_s_scenario_fails_with_a_deadline_of_the_call_limit_on_the_writer(
    tmp_path, monkeypatch
) -> None:
    wait = transport.Wire.writable

    async def bounded(wire: transport.Wire) -> None:
        connection = wire.connection
        timer = connection.out.clock.call_later(DEADLINE, connection.abort)
        try:
            await wait(wire)
        finally:
            timer.cancel()

    monkeypatch.setattr(transport.Wire, "writable", bounded)
    with pytest.raises(AssertionError, match="the link is live at 21"):
        await writer_has_no_deadline(tmp_path, monkeypatch)


# --- large frames, and silence -------------------------------------------------------------------------


async def test_an_assignment_and_an_event_of_1_mib_keep_the_link(tmp_path, monkeypatch) -> None:
    pad_events(monkeypatch, MIB)
    async with slow_link(tmp_path, monkeypatch) as slow:
        link = slow.link
        slow.up.hold = "events"
        small = {"events": 1, "hold_at": 1, "hold_timeout": 600}
        await slow.submit("run-1", small)
        await slow.engine_wrote(1)
        await slow.events_in_flight(1)
        await slow.until(10)
        slow.up.release()
        await wait_for_event_async(lambda: slow.rows("SELECT seq FROM events") or None, what="the event")

        # what the frame of an assignment holds beside its payload, which is JSON text in it
        [(_, _, first)] = [one for one in slow.down.begun if one[1] == "assignment"][:1]
        envelope = first - len(codec.canonical_dumps(codec.canonical_dumps(small).decode()))
        unpadded = envelope + len(codec.canonical_dumps(codec.canonical_dumps({"events": 0, "pad": ""}).decode()))
        slow.down.begun.clear()
        slow.down.hold = "assignment"
        await slow.submit("run-2", {"events": 0, "pad": "x" * (MIB - unpadded)})
        await wait_for_event_async(lambda: slow.down.times("assignment") or None, what="the assignment begun")
        await slow.until(20)
        slow.down.release()
        await wait_for_event_async(
            lambda: slow.rows("SELECT 1 FROM assignments WHERE run_id = 'run-2' AND delivery = 'accepted'") or None,
            what="the acceptance",
        )
        await slow.until(30)

        sizes = {kind: size for _, kind, size in slow.down.begun + slow.up.begun if kind in ("assignment", "events")}
        assert sizes == {"assignment": MIB, "events": MIB}
        assert slow.link is link and len(slow.ends) == 1 and not slow.disconnects()


@pytest.mark.parametrize("worker_deadline", [10, 30], ids=["the_worker_s_shorter", "the_worker_s_longer"])
@pytest.mark.parametrize("silent", ["controller", "worker"])
async def test_silence_past_a_side_s_deadline_ends_the_link_by_that_side(
    tmp_path, monkeypatch, capsys, silent: str, worker_deadline: int
) -> None:
    """`silent` is the side that hears nothing more, from 7 seconds on."""
    async with slow_link(tmp_path, monkeypatch, worker_deadline=worker_deadline) as slow:
        link = slow.link
        await slow.until(7)
        (slow.up if silent == "controller" else slow.down).hold = ANY
        heard = 5  # the last heartbeat before
        deadline = DEADLINE if silent == "controller" else worker_deadline

        await slow.until(heard + deadline - 0.5)
        assert slow.link is link and not slow.disconnects() and not slow.ends[0].closed
        capsys.readouterr()
        await slow.until(heard + deadline)

        assert slow.ends[0].closed
        # the controller records its own silence as such, and a connection the worker cut as an error
        assert slow.disconnects() == [("heartbeat_timeout" if silent == "controller" else "error",)]
        said = capsys.readouterr().err
        assert ("worker: link 1 ended: heartbeat_timeout" in said) == (silent == "worker"), said


# --- the limits ----------------------------------------------------------------------------------------


async def test_a_large_event_behind_a_cancel_cuts_at_the_limit_although_other_traffic_came(
    tmp_path, monkeypatch, capsys
) -> None:
    pad_events(monkeypatch)
    async with slow_link(tmp_path, monkeypatch) as slow:
        link = slow.link
        await slow.submit("run-1", {"events": 2, "hold_at": 1, "hold_timeout": 600})
        await slow.engine_wrote(1)
        await wait_for_event_async(
            lambda: slow.ingestors[-1].wake() or slow.rows("SELECT seq FROM events") or None, what="the first event"
        )
        call = await slow.follower()
        await slow.until(4.5)

        slow.up.hold = slow.down.hold = ANY
        call.leave()
        await wait_for_event_async(lambda: slow.down.times("cancel") or None, what="the cancel")
        assert slow.down.times("cancel") == [4.5]
        await slow.until(5)
        assert slow.up.in_flight("heartbeat") == 1
        slow.release_engine()
        await slow.engine_wrote(2)
        await slow.events_in_flight(1)  # begun behind the heartbeat, and due at 20.5
        await slow.until(6.5)
        assert slow.up.deliver() == "heartbeat"
        assert slow.down.deliver() == "cancel"  # the worker's answer is behind the event
        await wait_for_event_async(lambda: slow.up.in_flight("error") or None, what="the answer")
        await slow.until(19)
        assert (slow.link is link, link.heard, slow.disconnects()) == (True, 6.5, [])
        capsys.readouterr()

        await slow.until(19.5)

        assert "controller: link 1 of node-a ended: cancel_unanswered" in capsys.readouterr().err
        assert slow.disconnects() == [("error",)]


async def test_a_backlog_that_comes_back_cuts_the_link_again_after_the_reconnect(
    tmp_path, monkeypatch, capsys
) -> None:
    pad_events(monkeypatch)
    async with slow_link(tmp_path, monkeypatch) as slow:
        slow.up.hold = slow.hold_up = "events"
        await slow.submit("run-1", {"events": 7, "hold_at": 4, "hold_timeout": 600})
        kept = (
            "SELECT run_id, owner_job, node, installation FROM runs",
            "SELECT assignment_id, run_id, epoch, node, installation, payload_sha256 FROM assignments",
            "SELECT * FROM holds",
            "SELECT * FROM stop",
        )
        await slow.engine_wrote(4)
        await slow.events_in_flight(4)
        before = [slow.rows(sql) for sql in kept]

        for number in (1, 2):
            link, began = slow.link, slow.clock.monotonic()
            call = await slow.follower()  # its head is behind the four events
            assert slow.up.in_flight("events") == 4 and slow.up.in_flight("head") == 1
            for delivered in (1, 2, 3):
                await slow.until(began + 8 * delivered)
                if delivered == 2:  # the head missed the limit at 15
                    assert (call.outcome, slow.down.times("cancel")) == (calling.WORKER_SILENT, [began + 15])
                assert slow.up.deliver() == "events"
                await settle()
            await slow.until(began + 29.5)
            assert slow.link is link and len(slow.disconnects()) == number - 1
            capsys.readouterr()

            await slow.until(began + 30)

            assert f"controller: link {link.link} of node-a ended: cancel_unanswered" in capsys.readouterr().err
            assert slow.disconnects() == [("error",)] * number
            if number == 1:
                await slow.until(began + 31)  # the backoff
                await slow.welcomed(link.link + 1)
                await slow.events_in_flight(1)  # the one that never arrived
                slow.release_engine()
                await slow.engine_wrote(7)
                await slow.events_in_flight(4)

        slow.hold_up = None
        await slow.until(slow.clock.monotonic() + 1)
        await slow.welcomed(link.link + 1)
        await wait_for_event_async(
            lambda: len(slow.rows("SELECT seq FROM events")) == 7 or None, what="the events that were cut off"
        )
        assert slow.rows("SELECT run_id, epoch, seq FROM events ORDER BY seq") == [
            ("run-1", 1, seq) for seq in range(1, 8)
        ]
        assert [slow.rows(sql) for sql in kept] == before
        assert consistency.classify_with_consistency(slow.catalogue).ok
