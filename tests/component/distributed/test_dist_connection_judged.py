"""The connection of a frame is judged first, at both ends (PRD P.4.1 to P.4.3).

The controller's end is the real link server over a connection in memory whose reads are the test's to
give, also once it is cut, as a frame still in the receive buffer is read after a newer link took over.
The worker's end is a real session.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

import pytest

from ralphd.testing.distfake import manifests, needs

needs.require_websockets()

from websockets.exceptions import ConnectionClosedOK

from ralphd.dist.controller import history, links, manifest_transition
from ralphd.dist.protocol import codec, frames
from ralphd.dist.store import journal
from ralphd.testing.distfake import opening
from tests.component.distributed import journalled
from tests.component.distributed.test_dist_dispatch import controlling  # noqa: F401 - fixture
from tests.component.distributed.test_dist_installations_apart import asked
from tests.component.distributed.test_dist_links import Wire, decoded
from tests.component.distributed.test_dist_manifest_limit import notice
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

ACCEPTS = "SELECT delivery FROM assignments ORDER BY run_id"


class Held:
    """The controller's end of one connection: it reads what the test gives it, cut or not."""

    def __init__(self, *messages: str) -> None:
        self.transport = self
        self.remote_address = ("127.0.0.1", 1)
        self.inbox: asyncio.Queue[str | bytes | None] = asyncio.Queue()
        self.asked = 0  # how many reads the server has begun
        self.sent: list[str] = []
        self.cut = False
        self.closed_with: str | None = None
        for message in messages:
            self.inbox.put_nowait(message)

    async def recv(self) -> str | bytes:
        self.asked += 1
        message = await self.inbox.get()
        if message is None:
            raise ConnectionClosedOK(None, None)
        return message

    async def send(self, message: str, **options: Any) -> None:
        self.sent.append(message)

    def abort(self) -> None:
        self.cut = True

    async def close(self, code: int, reason: str) -> None:
        self.closed_with = reason

    async def read(self, message: str | bytes) -> None:
        """Give one frame and wait until the server has done with it: it reads on."""
        await wait_for_event_async(lambda: self.inbox.empty() or None, what="the frames before it")
        before = self.asked
        self.inbox.put_nowait(message)
        await wait_for_event_async(lambda: self.asked > before or None, what="the next read")

    def kinds(self) -> list[str]:
        return [decoded(message)["type"] for message in self.sent]


class Server:
    """The link server of a `Controlling`, and the connections a test has on it."""

    def __init__(self, controlling, **options: Any) -> None:  # noqa: F811
        self.controlling = controlling
        self.controller, self.ledger = controlling.controller, controlling.ledger
        self.options = options
        self.tasks: list[asyncio.Task] = []

    def serve(self, connection: Held) -> asyncio.Task:
        task = asyncio.ensure_future(
            links.serve_link(self.controller, self.ledger, wait_bound(), connection, **self.options)
        )
        self.tasks.append(task)
        return task

    async def linked(self, attempt: int, identity: str = "inst-a", name: str = "node-a") -> Held:
        """A welcomed connection of `identity`, which the server reads from."""
        connection = Held(
            opening.connect(name, identity),
            manifests.hello(attempt=attempt, identity=identity, name=name, generation=1),
        )
        self.serve(connection)
        await wait_for_event_async(
            lambda: (link := self.controller.links.get(identity)) is not None
            and link.connection is connection and link.eligible and connection.asked > 2 or None,
            what=f"the welcomed link of attempt {attempt}",
        )
        return connection

    def frame(self, frame_type: str, identity: str = "inst-a", **fields: Any) -> str:
        """A worker's frame that names the current link and attempt of `identity`."""
        link = self.controller.links[identity]
        return frames.encode_frame(frame_type, link=link.link, attempt=link.attempt, **fields).decode()

    def accepted(self, number: int, identity: str = "inst-a") -> str:
        assignment = self.controlling.assignment("run-1")
        return self.frame("accepted", identity, number=number, run="run-1", epoch=1, assignment=assignment)

    async def close(self) -> None:
        for task in self.tasks:
            task.cancel()
        for task in self.tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task


@contextlib.asynccontextmanager
async def serving(controlling, **options: Any):  # noqa: F811
    server = Server(controlling, **options)
    try:
        yield server
    finally:
        await server.close()


def entries(controlling) -> tuple[journal.Entry, ...]:  # noqa: F811
    database = controlling.admin.catalogue
    return journal.read(journal.path_in(journalled.directories(database)["journal_dir"])).entries


def acceptances(controlling) -> int:  # noqa: F811
    return sum(fact["fact"] == "accept" for entry in entries(controlling) for fact in entry.facts)


def rows(controlling, sql: str) -> list:  # noqa: F811
    return controlling.ledger.read(lambda view: view.rows(sql))


def generation(controlling) -> int:  # noqa: F811
    return controlling.ledger.read(lambda view: view.generation)


def holds(controlling) -> list:  # noqa: F811
    return rows(controlling, "SELECT run_id, cause FROM holds")


async def reserved(server: Server) -> None:
    """run-1 is reserved for node-a's installation, and its assignment sent."""
    await server.controlling.submit("run-1", node="node-a")


# --- `accepted` (P.4.3) -------------------------------------------------------------------------------


async def test_an_accepted_is_journalled_from_the_current_connection_once(controlling) -> None:  # noqa: F811
    async with serving(controlling) as server:
        old = await server.linked(1)
        await reserved(server)
        new = await server.linked(2)

        await old.read(server.accepted(1))

        assert (acceptances(controlling), rows(controlling, ACCEPTS)) == (0, [("sent",)])

        await new.read(server.accepted(1))

        assert (acceptances(controlling), rows(controlling, ACCEPTS)) == (1, [("accepted",)])
        committed = (len(entries(controlling)), generation(controlling))

        await new.read(server.accepted(2))  # the same acceptance again, in a frame of its own

        assert (len(entries(controlling)), generation(controlling)) == committed
        assert acceptances(controlling) == 1 and holds(controlling) == []
        acks = [decoded(message) for message in new.sent if decoded(message)["type"] == "link_ack"]
        assert acks[-1]["dispositions"] == [{"number": 2, "disposition": "applied"}]


async def test_an_accepted_of_another_installation_is_not_journalled(controlling) -> None:  # noqa: F811
    async with serving(controlling) as server:
        await server.linked(1)
        await reserved(server)
        other = await server.linked(1, "inst-b", "node-b")

        await other.read(server.accepted(1, "inst-b"))

        assert (acceptances(controlling), rows(controlling, ACCEPTS)) == (0, [("sent",)])
        assert holds(controlling) == [("run-1", "conflicting_copy")]


# --- the controller's end (P.4.1) ---------------------------------------------------------------------


@pytest.mark.parametrize("what", ["a_heartbeat", "not_a_frame", "an_unknown_type", "binary"])
async def test_nothing_of_an_earlier_connection_is_looked_at(controlling, what: str) -> None:  # noqa: F811
    async with serving(controlling) as server:
        old = await server.linked(1)
        new = await server.linked(2)
        link = server.controller.links["inst-a"]
        message = {
            "a_heartbeat": server.frame("heartbeat"),
            "not_a_frame": "{",
            "an_unknown_type": server.frame("heartbeat").replace("heartbeat", "launch"),
            "binary": b"\x00",
        }[what]
        heard = (server.controller.heard.get("inst-a"), link.heard, generation(controlling))
        server.controller.clock.advance(1)

        await old.read(message)

        assert (server.controller.heard.get("inst-a"), link.heard, generation(controlling)) == heard
        assert server.controller.links["inst-a"] is link and not new.cut


@pytest.fixture
def decodes(monkeypatch) -> list[str]:
    """Every text frame that either end decodes whole, from here on."""
    decode, seen = frames.decode_frame, []

    def spied(data, **options: Any):
        seen.append(data if isinstance(data, str) else bytes(data).decode())
        return decode(data, **options)

    monkeypatch.setattr(frames, "decode_frame", spied)
    return seen


def renamed(message: str, **envelope: int) -> str:
    """`message` with other numbers in its envelope."""
    return codec.canonical_dumps({**decoded(message), **envelope}).decode()


@pytest.mark.parametrize("names", ["an_old_link", "an_old_attempt"])
@pytest.mark.parametrize("what", ["a_heartbeat", "an_accepted", "a_service_frame", "an_unknown_type"])
async def test_a_stale_envelope_on_the_current_connection_is_dropped_undecoded(
    controlling, decodes, what: str, names: str  # noqa: F811
) -> None:
    async with serving(controlling) as server:
        await server.linked(1)
        await reserved(server)
        earlier = server.controller.links["inst-a"]
        new = await server.linked(2)
        link = server.controller.links["inst-a"]
        current = {
            "a_heartbeat": server.frame("heartbeat"),
            "an_accepted": server.accepted(1),
            "a_service_frame": server.frame("end", call=1),
            "an_unknown_type": server.frame("heartbeat").replace("heartbeat", "launch"),
        }[what]
        stale = renamed(current, **({"link": earlier.link} if names == "an_old_link" else {"attempt": 1}))
        heard = (server.controller.heard.get("inst-a"), link.heard, generation(controlling))
        server.controller.clock.advance(1)
        decodes.clear()

        await new.read(stale)

        assert decodes == []
        assert (server.controller.heard.get("inst-a"), link.heard, generation(controlling)) == heard
        assert server.controller.links["inst-a"] is link and not new.cut

        await new.read(server.frame("heartbeat"))  # the connection's own frame is decoded, and heard

        assert server.frame("heartbeat") in decodes and link.heard != heard[1]


async def test_a_call_gets_the_data_of_its_own_connection_only(controlling) -> None:  # noqa: F811
    async with serving(controlling) as server:
        old = await server.linked(1)
        await reserved(server)
        new = await server.linked(2)
        await new.read(server.accepted(1))
        call = history.Read(server.controller, server.ledger, asked("run-1"), "iterations", {})._admit()
        opened = await wait_for_event_async(
            lambda: next((one for one in map(codec.decode, new.sent) if one["type"] == "open"), None),
            what="the call's open",
        )
        await new.read(server.frame("head", call=opened["call"], length=5, about={"run": "run-1"}))

        await old.read(frames.encode_data(opened["call"], b"stale"))

        assert not call.data

        await new.read(frames.encode_data(opened["call"], b"fresh"))

        assert list(call.data) == [b"fresh"]


# --- a `hello` (P.4.2) --------------------------------------------------------------------------------


def unbound(attempt: int) -> str:
    return manifests.hello([manifests.assignment_entry(1)], attempt=attempt, catalogue=None, generation=None)


# what a `hello` of attempt n says, and whether the installation's newer one leaves a count of a refusal
HELLOS = {
    "readable": (lambda n: manifests.hello(attempt=n, generation=1), None),
    "failed_scan": (lambda n: manifests.hello(attempt=n, generation=1, scan="failed"), None),
    "too_large": (lambda n: notice(attempt=n, generation=1), "manifest_too_large"),
    "bad_digest": (lambda n: manifests.hello(attempt=n, generation=1, digest="0" * 64), None),
    "unbound": (unbound, "unbound_manifest"),
    "under_the_stop": (lambda n: manifests.hello(attempt=n, generation=1), "stopped"),
}


def touched(controlling) -> tuple:  # noqa: F811
    """What a `hello` may leave behind."""
    return (
        rows(controlling, "SELECT name, contact_at, manifest_bytes, manifest_limit, manifest_refused FROM nodes"),
        rows(controlling, "SELECT installation, attempt FROM connection_attempts"),
        rows(controlling, "SELECT action, outcome, count FROM audit_log"),
        rows(controlling, "SELECT * FROM node_disconnects"),
        generation(controlling),
        len(entries(controlling)),
    )


@pytest.mark.parametrize("kind", HELLOS)
async def test_a_hello_not_above_the_highest_attempt_touches_nothing(
    controlling, monkeypatch, kind: str  # noqa: F811
) -> None:
    said, counted = HELLOS[kind]
    refusals: list[str] = []
    async with serving(controlling, record_contacts=True) as server:
        tally = server.controller.refusals.tally

        def tallied(ledger, request, reason):
            refusals.append(reason)
            tally(ledger, request, reason)

        monkeypatch.setattr(server.controller.refusals, "tally", tallied)
        live = await server.linked(5)
        link = server.controller.links["inst-a"]
        if kind == "under_the_stop":
            controlling.stop()

        for attempt in (4, 5):
            server.controller.clock.advance(7)
            before = touched(controlling)
            connection = Held(opening.connect("node-a", "inst-a"), said(attempt), None)

            await server.serve(connection)

            assert (connection.closed_with, connection.kinds()) == ("dropped", ["proceed"])
            assert touched(controlling) == before and refusals == []
            assert server.controller.links["inst-a"] is link and not live.cut

        server.controller.clock.advance(7)
        before = touched(controlling)
        await server.serve(Held(opening.connect("node-a", "inst-a"), said(6), None))

        assert touched(controlling)[0] != before[0], "the newer one is a contact"
        assert refusals == ([] if counted is None else [counted])


def test_a_dropped_hello_is_dropped_before_its_key_is_judged(controlling) -> None:  # noqa: F811
    ledger, other = controlling.ledger, manifest_transition.Proven("another key")
    assert manifest_transition.apply_hello(ledger, manifests.hello(attempt=5, generation=1)).outcome == "admitted"

    older, equal, newer = (
        manifest_transition.apply_hello(ledger, manifests.hello(attempt=n, generation=1), other) for n in (4, 5, 6)
    )

    assert (older.outcome, equal.outcome) == ("dropped", "dropped")
    assert not older.contact and not equal.contact
    assert (newer.outcome, newer.reason) == ("refused", "node_key_not_current")


# --- the worker's end (P.4.1) -------------------------------------------------------------------------


@pytest.fixture
def wire(tmp_path):
    one = Wire(tmp_path)
    yield one
    one.close()


async def two_links(wire: Wire) -> tuple[str, list[str]]:
    """run-1 assigned on a first link and then on a second: the first link's assignment, which the
    worker has not seen, and the second's frames, its welcome first."""
    await wire.submit("run-1")
    await wire.connect()
    [_, assignment] = wire.take_down()
    await wire.connect()
    return assignment, wire.take_down()


@pytest.mark.parametrize("what", ["an_assignment", "a_broken_frame", "a_second_welcome", "an_opening_frame"])
async def test_a_frame_of_an_earlier_link_is_dropped_before_it_is_looked_at(wire, decodes, what: str) -> None:
    await wire.submit("run-1")
    await wire.connect()
    welcome, assignment = wire.take_down()
    await wire.connect()
    await wire.session.handle(wire.take_down()[0])
    taken = wire.take_up()
    envelope = {name: decoded(welcome)[name] for name in ("link", "attempt")}
    message = {
        "an_assignment": assignment,
        "a_broken_frame": codec.canonical_dumps({"type": "launch", **envelope}).decode(),
        "a_second_welcome": welcome,
        "an_opening_frame": codec.canonical_dumps({"type": "proceed", "catalogue": "c", **envelope}).decode(),
    }[what]
    decodes.clear()

    await wire.session.handle(message)

    assert decodes == []
    assert (list(wire.records.assignments()), wire.take_up()) == ([], []) and taken == []


async def test_a_closed_session_looks_at_nothing(wire, decodes) -> None:
    await wire.submit("run-1")
    await wire.connect()
    frames_down = wire.take_down()
    wire.session.close()
    decodes.clear()

    for message in (*frames_down, "{"):
        await wire.session.handle(message)

    assert decodes == []
    assert list(wire.records.assignments()) == [] and wire.take_up() == []
