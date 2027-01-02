"""A delayed frame changes nothing (PRD P.4.1, C.1, R1).

The controller's end is the real link server and the worker's the real link and session, each over a
connection in memory whose reads are the test's to give, also once a newer link has taken over, as a
frame still in a receive buffer is read. Both ends of an old connection are read on, the worker's behind
its loss (`Linked.cut`), though a real worker has read it out before it dials again. The test moves every
frame between the two.

The cases are every type of ``frames.FRAME_TYPES`` from each end that sends it, so a new type joins by
itself, each after one reconnect, after two and after a restart of the controller. A frame of the first
link is made to do harm if it were taken for the current one's: it names the run that is going on, the
number its receiver waits for and call 1, which the current link has open. It is then given to its
receiver: on the connection it belongs to, and on the current one with its own envelope. So that the
frame does arrive after a restart too, the new controller process goes on reading the connections of the
one before it (`Linked.restart`), which no real one can.

A type of the opening has no envelope, so only its connection says whose it is. It is given on that one,
through the same reader as the others, and those that can begin a connection also begin one of the new
process. A `proof` or an `enrol` cannot: a connection that says one unasked is a new opening that is
refused, and the refusal of that connection is counted (``test_dist_opening.py``, ``test_dist_enrolment.py``).
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from ralphd.testing.distfake import manifests, needs

needs.require_websockets()

from ralphd.dist.controller import audit, commands, following, history, links
from ralphd.dist.controller.start import open_catalogue
from ralphd.dist.protocol import cursors, frames
from ralphd.dist.protocol.manifest import HISTORY_KIND
from ralphd.dist.store import journal
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.link import SocketLink
from ralphd.dist.worker.serving import ServedCall
from ralphd.dist.worker.session import Session
from ralphd.testing.distfake import opening
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed import journalled
from tests.component.distributed.test_dist_connection_judged import Held
from tests.component.distributed.test_dist_links import INTERVAL, Wire, decoded
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

RUN, NODE, INSTALLATION = "run-1", "node-a", "inst-a"
INTERRUPTIONS = {"one_reconnect": 1, "two_reconnects": 2, "a_restart": 1}  # the links after the first


async def settle() -> None:
    """Let the writers and what a frame woke run."""
    for _ in range(20):
        await asyncio.sleep(0)


class End(Held):
    """One end of a connection in memory, as the link server or the worker's link uses it. `got` is all
    that was read from it."""

    def __init__(self, *messages: str) -> None:
        super().__init__(*messages)
        self.got: list[str | bytes] = []
        self.state = self
        self.name = "OPEN"
        self.closing = False  # lost, with what is in its receive buffer still to be read

    async def recv(self) -> str | bytes:
        message = await super().recv()
        self.got.append(message)
        return message

    def is_closing(self) -> bool:
        return self.closing


class Leg:
    """One link: the controller's connection and the worker's, and the frames in flight between them."""

    def __init__(self) -> None:
        self.c: End  # the controller reads and writes it
        self.w = End()  # the worker does
        self.link: SocketLink
        self.session: Session
        self.serving_controller: asyncio.Task
        self.serving_worker: asyncio.Task
        self.handled: list[str] = []
        self.served: list[ServedCall] = []
        self.down: deque[str] = deque()  # sent by the controller, not delivered
        self.up: deque[str | bytes] = deque()  # sent by the worker
        self.hello = ""
        self._collected = [2, 0]  # of each end's `sent`; the `proceed` and the `welcome` are given apart

    def collect(self) -> None:
        for end, at, queue in ((self.c, 0, self.down), (self.w, 1, self.up)):
            queue.extend(end.sent[self._collected[at]:])
            self._collected[at] = len(end.sent)


class Linked(Wire):
    """`Wire` with the real link server and the real worker's link between its ends."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.database = path / "catalogue.db"
        self.state_dir = path / "state"
        self.legs: list[Leg] = []
        self.controller_tasks: list[asyncio.Task] = []
        self.worker_clock = FakeClock()

    @property
    def leg(self) -> Leg:
        return self.legs[-1]

    # ---- the link ----------------------------------------------------------------------------------

    def serve(self, connection: End) -> asyncio.Task:
        task = asyncio.ensure_future(links.serve_link(self.controller, self.ledger, wait_bound(), connection))
        self.controller_tasks.append(task)
        return task

    async def cut(self) -> None:
        """The worker loses its connection and its session is over, but the link goes on reading what the
        test gives it. The controller's end stays open: it has not met the end."""
        if self.legs:
            self.leg.w.closing = True
            self.leg.session.close()
            await settle()

    async def connect(self) -> None:
        """The worker's next dial, up to its handled `welcome`."""
        await self.cut()
        leg = Leg()
        leg.hello = await self.hello()
        leg.c = End(opening.connect(NODE, INSTALLATION), leg.hello)
        leg.serving_controller = self.serve(leg.c)
        await wait_for_event_async(
            lambda: (link := self.controller.links.get(INSTALLATION)) is not None
            and link.connection is leg.c and link.eligible and leg.c.asked > 2 or None,
            what=f"the welcomed link of attempt {self.attempt}",
        )
        leg.link = SocketLink(clock=self.worker_clock, deadline=wait_bound(), attempt=self.attempt)
        leg.link.connection = leg.w

        def opener(opening_frame: frames.Frame):
            leg.served.append(leg.link.served.add(opening_frame["call"]))
            return leg.served[-1].take

        leg.link.opener = opener
        leg.session = self.session = Session(
            store=self.records,
            launches=Launches(store=self.records, request=self.request, clock=FakeClock(), delay=lambda n: 1),
            send=leg.link.send,
            node=NODE,
            identity=INSTALLATION,
            clock=self.clock,
            retransmit_interval=INTERVAL,
            read_event=self._read,
            read_launcher=self.query,
            attempt=self.attempt,
        )
        leg.session.over = leg.link.over

        async def handle(message: str) -> None:
            await leg.session.handle(message)
            leg.handled.append(message)

        leg.w.inbox.put_nowait(leg.c.sent[1])
        welcome = await leg.link.welcome()
        leg.serving_worker = asyncio.ensure_future(leg.link.serve(handle, welcome))
        self.legs.append(leg)
        await wait_for_event_async(lambda: leg.handled or None, what="the welcome to be handled")
        await settle()

    async def to_worker(self, message: str) -> None:
        """Deliver one current frame to the worker, and wait until it is done with it."""
        before = len(self.leg.handled)
        await self.leg.w.read(message)
        if frames.service_type(message) is None:
            await wait_for_event_async(lambda: len(self.leg.handled) > before or None, what=f"handling {message}")

    async def pump(self) -> None:
        """Deliver everything on the current link, both ways, until nothing is in flight."""
        for _ in range(1000):
            await settle()
            self.leg.collect()
            if self.leg.down:
                await self.to_worker(self.leg.down.popleft())
            elif self.leg.up:
                await self.leg.c.read(self.leg.up.popleft())
            else:
                return
        raise AssertionError("the link never fell quiet")

    async def take_down(self, *types: str) -> list[str]:
        """Take the controller's frames of `types` off the wire."""
        await settle()
        self.leg.collect()
        found = [message for message in self.leg.down if decoded(message)["type"] in types]
        for message in found:
            self.leg.down.remove(message)
        return found

    async def restart(self) -> None:
        """A new controller process over the same stores: nothing of the last one's memory is left. The
        controller and the ledger are begun again in place, so what the old connections still bring is
        read by the new process's."""
        self.controlling.conn.close()
        self.controlling.conn = open_catalogue(str(self.database))
        for part in (self.ledger, self.controller):
            vars(part).clear()
        self.ledger.__init__(self.controlling.conn, die=pytest.fail)
        self.controller.__init__(clock=FakeClock(), node_auth="none")
        assert self.controller.links == {}

    async def interrupt(self, interruption: str) -> None:
        """The first link is over, and the worker is linked again as `interruption` says."""
        await self.cut()
        if interruption == "a_restart":
            await self.restart()
        for _ in range(INTERRUPTIONS[interruption]):
            await self.connect()

    async def stop_serving(self) -> None:
        for task in self.controller_tasks:
            task.cancel()
        for task in self.controller_tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self.controller_tasks = []

    async def shut(self) -> None:
        await self.cut()
        for leg in self.legs:
            leg.w.inbox.put_nowait(None)
            await leg.serving_worker
        await self.stop_serving()
        self.controlling.conn.close()

    # ---- what a delayed frame might change ---------------------------------------------------------

    def kept(self) -> dict[str, Any]:
        """The catalogue (links' attempts, outages, verdicts and all records), the journal and the
        worker's files."""
        with contextlib.closing(sqlite3.connect(f"file:{self.database}?mode=ro", uri=True)) as conn:
            catalogue = list(conn.iterdump())
        entries = journal.read(journal.path_in(journalled.directories(self.database)["journal_dir"])).entries
        files = {
            str(path): path.read_bytes()
            for directory in (self.state_dir, self.run_root)
            for path in sorted(directory.rglob("*"))
            if path.is_file()
        }
        return {"catalogue": catalogue, "journal": len(entries), "files": files}

    def standing(self) -> dict[str, Any]:
        """Both ends of the current link, its calls and their credit among it."""
        link, leg = self.controller.links[INSTALLATION], self.leg
        return {
            "link": (id(link), link.link, link.attempt, link.eligible, link.numbered, sorted(link.unacked),
                     link.outbox.qsize(), link.heard, link.heard_at, len(link.service)),
            "heard": dict(self.controller.heard),
            "controller sent": len(leg.c.sent),
            "worker sent": len(leg.w.sent),
            "session": (leg.session._number, sorted(leg.session._unacked), dict(leg.session._sent)),
            "worker heard": leg.link.heard,
            "served": [(one.call, one.credit, one.cancelled, one.ending, one.waiting) for one in leg.served],
            "open": (leg.c.cut, leg.w.cut, leg.serving_controller.done(), leg.serving_worker.done()),
        }

    def rows_of(self, table: str) -> list:
        return self.rows(f"SELECT * FROM {table}")


@pytest.fixture
async def linked(tmp_path):
    one = Linked(tmp_path)
    yield one
    await one.shut()


def state_of(call) -> tuple:
    """A call of the controller's, and what its link has lent it."""
    return (call.id, call.head, list(call.data), call.mark, call.outcome, call.ended, call.received,
            call.charge.sent, call.charge.unsent)


class Armed(NamedTuple):
    assignment: str
    call: Any  # open on the current link


async def armed(linked: Linked) -> Armed:
    """The current link with all that a frame could move still in flight: the worker's `accepted` and an
    event, a command to it, and a call that is open at both ends."""
    assert [decoded(message)["type"] for message in await linked.take_down("resend")] == ["resend"]
    resend = linked.leg.c.sent[-1]
    await linked.to_worker(resend)
    await settle()
    linked.engine(RUN, 3, emitted=1)
    await linked.ingest()
    commands.request(linked.controller, linked.ledger, "c-1", RUN, "note", "{}", principal=audit.LOCAL)
    call = linked.controller.links[INSTALLATION].service.open("iterations", {"run": RUN, "assignments": []})
    await settle()
    linked.leg.collect()
    for message in await linked.take_down("open", "grant"):
        await linked.to_worker(message)
    await settle()
    linked.leg.collect()
    assert [decoded(message)["type"] for message in linked.leg.down] == ["command"]
    assert [decoded(message)["type"] for message in linked.leg.up] == ["accepted", "link_ack", "events"]
    assert linked.rows("SELECT delivery FROM assignments") == [("sent",)] and linked.leg.served[0].credit > 0
    return Armed(linked.controlling.assignment(RUN), call)


async def runs_on(linked: Linked) -> None:
    """The run goes on to its verdict over the current link."""
    await linked.pump()
    linked.emit(RUN, 2)
    linked.end()
    await linked.ingest()
    await linked.pump()
    assert linked.rows("SELECT outcome FROM verdicts") == [("succeeded",)]
    assert linked.committed() == [1, 2, 3]
    assert linked.rows_of("holds") == [] and linked.rows_of("stop") == []
    assert linked.rows_of("outages") == []


# ---- every type, delayed ----------------------------------------------------------------------------


# a value for each field name; a type whose field means something else says so in `OF_TYPE`
def named(assignment: str) -> dict[str, Any]:
    return {
        "run": RUN, "assignment": assignment, "epoch": 1, "job": "job-9", "node": NODE,
        "installation": INSTALLATION, "catalogue": manifests.CATALOGUE, "generation": 1,
        "payload": manifests.PAYLOAD.decode(), "sha256": manifests.SHA, "principal": manifests.PRINCIPAL,
        "command": "c-1", "arguments": "{}", "version": frames.PROTOCOL_VERSION, "name": NODE,
        "identity": INSTALLATION, "key": None, "random": "0" * 64, "signature": "s", "public_key": "p",
        "token": "t", "positions": [{"run": RUN, "epoch": 1, "position": 1}], "position": 1, "missing": 1,
        "dispositions": [{"number": n, "disposition": "applied"} for n in (1, 2)],
        "call": 1, "operation": "iterations", "budget": 1000, "credit": 5, "length": 4, "about": {},
        "cursor": "c", "complete": None, "reason": "stale",
    }


OF_TYPE: dict[str, Callable[[str], dict[str, Any]]] = {
    # another assignment than the one the worker has: taken, it would be recorded
    "assignment": lambda assignment: {"assignment": "a-9", "run": "run-9"},
    "resend": lambda assignment: {"assignment": "a-9", "run": "run-9"},
    "command": lambda assignment: {"command": "c-9", "kind": "abort"},
    "lookup": lambda assignment: {"command": "c-9", "kind": "abort"},
    "events": lambda assignment: {"events": [{"seq": 1, "content": {"stale": True}}]},
    "finished": lambda assignment: {
        "tuple": manifests.completion(1, outcome="failed") | {"assignment": assignment},
        "launcher": manifests.launcher("exited", outcome="failed", evidence="child"),
    },
    "result": lambda assignment: {"answers": "c-1", "answer": "applied", "result": {}, "source": "stale"},
    "evidence": lambda assignment: {
        "id": 1, "kind": HISTORY_KIND,
        "body": {"run": RUN, "epoch": 1, "assignment": assignment, "case": "missing"},
    },
    "evidence_ack": lambda assignment: {"id": 1},
    "open": lambda assignment: {"arguments": {}},
}
# a value for a field of a new type, by the field's own type, when its name says nothing
BY_KIND: dict[str, Any] = {
    "str": "x", "pos": 1, "uint": 0, "bool": True, "any": {}, "object": {}, "array": [], "judged": None,
    "arguments": "{}", "hex_64": "0" * 64,
}


def delayed(frame_type: str, sender: str, old: Leg, assignment: str) -> str:
    """A frame of `frame_type` that `sender` sent on the link of `old`, which would do harm if it were the
    current one's."""
    if frame_type == "hello":
        return old.hello
    spec = frames.SPECS[frame_type]
    values = named(assignment) | OF_TYPE.get(frame_type, lambda _: {})(assignment)
    fields = {
        name: values[name] if name in values else None if field.name.startswith("nullable") else BY_KIND[field.name]
        for name, field in spec.fields.items()
    }
    if spec.linked:
        first = decoded(old.c.sent[1])
        fields |= {"link": first["link"], "attempt": first["attempt"]}
    if spec.numbered:
        fields["number"] = 1 if sender == frames.WORKER else 2  # the one its receiver waits for
    return frames.encode_frame(frame_type, **fields).decode()


SENDERS = {name: (spec.sender,) if spec.sender != frames.BOTH else (frames.WORKER, frames.CONTROLLER)
           for name, spec in frames.SPECS.items()}


BEGIN = ("connect", "join")  # a worker's connection begins with one of these


async def first_connection(linked: Linked, message: str) -> None:
    """`message` is the first frame of a new connection."""
    connection = End(message, None)
    await linked.serve(connection)
    assert connection.got[0] == message


async def a_late_hello(linked: Linked, message: str) -> None:
    """`message` is the `hello` of a connection that has passed its opening only now."""
    connection = End(opening.connect(NODE, INSTALLATION), message, None)
    await linked.serve(connection)
    assert message in connection.got and connection.closed_with == "dropped"


async def to_the_controller(linked: Linked, old: Leg, message: str, frame_type: str) -> None:
    """Give a delayed frame of the worker's to the controller every way it can come."""
    await old.c.read(message)  # on its own connection, which is read still
    assert old.c.got[-1] == message and not old.serving_controller.done()
    if frames.SPECS[frame_type].linked:
        current = linked.leg.c
        await current.read(message)  # on the current one, with its own envelope
        assert current.got[-1] == message
    elif frame_type == "hello":
        await a_late_hello(linked, message)
    elif frame_type in BEGIN:
        await first_connection(linked, message)


async def behind_the_loss(old: Leg, message: str) -> None:
    """The worker reads `message` from the connection of `old`, which it has lost."""
    assert old.w.closing and not old.serving_worker.done()
    old.w.inbox.put_nowait(message)
    await wait_for_event_async(lambda: message in old.w.got or None, what=f"the read of {message}")
    if frames.service_type(message) is None:
        # through the link's reader to its session, neither of which ends for it
        await wait_for_event_async(lambda: message in old.handled or None, what=f"handling {message}")
        await settle()
        assert not old.serving_worker.done()
    # one of the run service's goes to the calls of its own link, and may end that link there


async def to_the_worker(linked: Linked, old: Leg, message: str, frame_type: str) -> None:
    """Give a delayed frame of the controller's to the worker: on the connection it belongs to, which is
    read still, and on the current one."""
    await behind_the_loss(old, message)
    if frames.SPECS[frame_type].linked:
        await linked.leg.w.read(message)
        assert linked.leg.w.got[-1] == message
        await settle()


@pytest.mark.parametrize("interruption", INTERRUPTIONS)
@pytest.mark.parametrize("frame_type", frames.FRAME_TYPES)
async def test_a_delayed_frame_changes_nothing(linked, frame_type: str, interruption: str) -> None:
    linked.reads_launcher = True
    await linked.submit(RUN)
    await linked.connect()
    first = linked.leg
    await linked.interrupt(interruption)
    state = await armed(linked)

    for sender in SENDERS[frame_type]:
        message = delayed(frame_type, sender, first, state.assignment)
        linked.controller.clock.advance(0.5)
        linked.worker_clock.advance(0.5)
        kept, standing, call = linked.kept(), linked.standing(), state_of(state.call)

        if sender == frames.WORKER:
            await to_the_controller(linked, first, message, frame_type)
        else:
            await to_the_worker(linked, first, message, frame_type)
        await settle()

        assert state_of(state.call) == call
        assert linked.standing() == standing
        assert linked.kept() == kept

    await runs_on(linked)


# ---- the binary data frames -------------------------------------------------------------------------


@pytest.mark.parametrize("interruption", INTERRUPTIONS)
async def test_a_delayed_data_frame_reaches_no_new_call(linked, interruption: str) -> None:
    linked.reads_launcher = True
    await linked.submit(RUN)
    await linked.connect()
    first = linked.leg
    await linked.interrupt(interruption)
    state = await armed(linked)
    linked.leg.served[0].head(4, {"run": RUN})
    await settle()
    linked.leg.collect()
    head = linked.leg.up.pop()
    assert decoded(head)["type"] == "head"
    await linked.leg.c.read(head)
    message = frames.encode_data(state.call.id, b"stale")  # a call id of the first link too
    kept, standing, call = linked.kept(), linked.standing(), state_of(state.call)

    await first.c.read(message)
    assert first.c.got[-1] == message
    await settle()

    assert (state_of(state.call), linked.standing(), linked.kept()) == (call, standing, kept)

    await linked.leg.c.read(frames.encode_data(state.call.id, b"new!"))  # the link's own reaches it

    assert list(state.call.data) == [b"new!"]


# ---- what was dropped is given again ----------------------------------------------------------------


async def accepted_run(linked: Linked) -> str:
    """run-1 accepted on a first link, its engine holding after its one event."""
    linked.reads_launcher = True
    await linked.submit(RUN)
    await linked.connect()
    await linked.pump()
    linked.engine(RUN, 1)
    await linked.ingest()
    await linked.pump()
    assert linked.rows("SELECT delivery FROM assignments") == [("accepted",)] and linked.committed() == [1]
    return linked.controlling.assignment(RUN)


async def nothing_of_it(linked: Linked, deliver) -> None:
    kept, standing = linked.kept(), linked.standing()
    await deliver()
    await settle()
    assert (linked.standing(), linked.kept()) == (standing, kept)


@pytest.mark.parametrize("interruption", INTERRUPTIONS)
async def test_a_dropped_abort_is_given_again_on_the_new_connection(linked, interruption: str) -> None:
    await accepted_run(linked)
    first = linked.leg
    commands.request(linked.controller, linked.ledger, "c-1", RUN, "abort", "{}", principal=audit.LOCAL)
    [dropped] = await linked.take_down("command")

    await linked.interrupt(interruption)

    [again] = await linked.take_down("command")
    assert {name: decoded(again)[name] for name in ("command", "kind")} == {"command": "c-1", "kind": "abort"}
    assert decoded(again)["attempt"] == linked.attempt
    await nothing_of_it(linked, lambda: behind_the_loss(first, dropped))
    await nothing_of_it(linked, lambda: linked.leg.w.read(dropped))
    assert linked.leg.w.got[-1] == dropped

    await linked.to_worker(again)
    await linked.pump()

    assert linked.controller.links[INSTALLATION].unacked == {}


@pytest.mark.parametrize("interruption", INTERRUPTIONS)
async def test_a_dropped_verdict_is_given_again_on_the_new_connection(linked, interruption: str) -> None:
    await accepted_run(linked)
    first = linked.leg
    linked.end()
    await linked.ingest()
    await settle()
    first.collect()
    [dropped] = [message for message in first.up if decoded(message)["type"] == "finished"]
    assert linked.rows_of("verdicts") == []  # the frame that says it is dropped

    await linked.interrupt(interruption)
    await settle()
    linked.leg.collect()

    # given again from the worker's record: by the new link's `hello`, and as a `finished` frame of its own
    [entry] = decoded(linked.leg.hello)["entries"]
    assert entry["completion"] == decoded(dropped)["tuple"]
    [again] = [message for message in linked.leg.up if decoded(message)["type"] == "finished"]
    assert decoded(again)["tuple"] == decoded(dropped)["tuple"]
    assert linked.rows("SELECT outcome FROM verdicts") == [("succeeded",)]
    await nothing_of_it(linked, lambda: first.c.read(dropped))
    assert first.c.got[-1] == dropped
    await nothing_of_it(linked, lambda: linked.leg.c.read(dropped))
    assert linked.leg.c.got[-1] == dropped

    await linked.pump()

    assert linked.rows("SELECT outcome FROM verdicts") == [("succeeded",)]


# ---- an open follower and a waiting call ------------------------------------------------------------


class Client:
    """The web server's side of one read: what the controller sent as the response."""

    def __init__(self, read: history.Read) -> None:
        self.sent: list[dict] = []
        self.task = asyncio.ensure_future(read({"headers": []}, self._receive, self._send))

    async def _receive(self) -> dict:
        await asyncio.get_running_loop().create_future()
        raise AssertionError("unreachable")

    async def _send(self, message: dict) -> None:
        self.sent.append(message)


def asked() -> audit.Request:
    return audit.Request(audit.LOCAL, "api", "history", RUN, b"{}", None)


async def test_a_follower_goes_on_and_a_waiting_call_ends_at_a_reconnect(linked) -> None:
    await accepted_run(linked)
    first = linked.leg
    follower = following.Follower(linked.controller, linked.ledger, asked())
    told = asyncio.ensure_future(follower.next())
    try:
        await settle()
        for message in await linked.take_down("open", "grant"):
            await linked.to_worker(message)
        start, after = cursors.in_log(RUN, 1, 0), cursors.in_log(RUN, 1, 4)
        served = first.served[0]
        served.head(None, {"start": start})
        served.data(frames.encode_record(1, 0, after, frames.LINE, False, b"one\n"))
        await linked.pump()
        assert (await told).data == b"one\n" and follower.cursor == after
        told = asyncio.ensure_future(follower.next())

        waiting = Client(history.Read(linked.controller, linked.ledger, asked(), "iterations", {}))
        await settle()
        for message in await linked.take_down("open", "grant"):
            await linked.to_worker(message)
        # what the first link's calls had still to say, and what the controller to them
        late = [
            frames.encode_frame(kind, link=decoded(first.c.sent[1])["link"], attempt=1, call=call, **fields).decode()
            for call in (1, 2)
            for kind, fields in (
                ("head", {"length": 5, "about": {}}), ("mark", {"cursor": after, "complete": 1}),
                ("end", {}), ("error", {"reason": "not_found"}),
            )
        ]
        data = [frames.encode_data(call, b"stale") for call in (1, 2)]
        grants = [message for message in first.c.sent if frames.service_type(message) in ("open", "grant")]

        await linked.interrupt("one_reconnect")
        await waiting.task

        # the waiting call ends as b1 has it: its client is refused, the link lost
        [head, body] = waiting.sent
        assert (head["status"], b"link_lost" in body["body"]) == (503, True)

        # the follower goes on from its cursor with a new call
        await wait_for_event_async(
            lambda: follower._call is not None and follower._call.id is not None or None,
            what="the follower's new call",
        )
        [opened, granted] = await linked.take_down("open", "grant")
        assert decoded(opened)["arguments"]["place"] == [1, 4]
        await linked.to_worker(opened)
        await linked.to_worker(granted)
        await linked.pump()
        call = follower._call
        # both links number their calls from 1
        assert call.id == 1 and [one.call for one in linked.leg.served] == [1]

        kept, standing, state = linked.kept(), linked.standing(), state_of(call)
        for message in (*late, *data):
            await first.c.read(message)
        for message in late:
            await linked.leg.c.read(message)
        for message in grants:
            if frames.service_type(message) == "grant":  # a second `open` of a call ends that link
                await behind_the_loss(first, message)
            await linked.leg.w.read(message)
        await settle()

        assert (state_of(call), linked.standing(), linked.kept()) == (state, standing, kept)
        assert not told.done()

        linked.leg.served[0].head(None, {"start": after})
        linked.leg.served[0].data(
            frames.encode_record(1, 4, cursors.in_log(RUN, 1, 8), frames.LINE, False, b"two\n")
        )
        await linked.pump()

        assert (await told).data == b"two\n"
    finally:
        told.cancel()
        follower.close()
