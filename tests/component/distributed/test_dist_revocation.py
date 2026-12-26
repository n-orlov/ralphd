"""A node's revocation (C.5): what it writes in each state of a name, that no run moves, and that a
worker revoked at each point of its link is refused and completes its run after a new enrolment.

The second half runs a real worker and launcher with the fake engine against a controller of this
process, which alone can be asked to revoke and to issue a token: no interface offers either yet.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import socket
import sqlite3
import tempfile
import threading
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist import admin
from ralphd.dist.controller import admin_server, audit, enrolment, links, opening, start
from ralphd.dist.controller.controller import Controller, NodeLink
from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.protocol import codec, frames, transport
from ralphd.dist.protocol.clock import SystemClock
from ralphd.dist.worker import keys
from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import opening as played
from ralphd.testing.distfake.engine import barrier_reached, read_counter, release_barrier
from ralphd.testing.distfake.proxy import FrameProxy, Held, of_type
from ralphd.testing.distfake.relay import FrameRelay, own_host
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixture
from tests.component.distributed.test_dist_enrolment import (
    FIRST,
    SECOND,
    Cut,
    asked_for,
    audit_after,
    enrol,
    issue,
    keys_of,
    last_number,
    nodes_of,
    register,
    served,  # noqa: F401 - fixture
    tokens_of,
)
from tests.component.distributed.test_dist_loopback import HELD, HOLD_AT, NODE, RUN, Loopback
from tests.component.distributed.test_dist_under_the_stop import assert_starts_again
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

_ids = iter(range(1, 1_000_000))


def asked_revocation(node: str, request_id: str | None = None) -> audit.Request:
    """The request of a node's revocation, as an interface makes it."""
    return audit.Request(
        audit.LOCAL, "api", "node_revoke", node, codec.canonical_dumps({}), request_id or f"v-{next(_ids)}"
    )


def revoke(served, node: str = "node-a", request_id: str | None = None) -> dict:  # noqa: F811
    return enrolment.revoke(served.controller, served.ledger, asked_revocation(node, request_id))


def stale_frame_after_a_revocation(served) -> tuple[str, int]:  # noqa: F811
    """node-a's link is up with a sent assignment, the node is revoked, and then the `accepted` of
    that link is taken: the assignment's delivery and how often the link was cut."""
    register(served, key=FIRST)
    assignment = served.assign()
    served.write(("UPDATE assignments SET delivery = 'sent'", ()))
    connection = Cut()
    served.controller.links["node-a"] = NodeLink(100, eligible=True, attempt=1, connection=connection)
    revoke(served)
    frame = frames.encode_frame(
        "accepted", link=100, attempt=1, number=1, run="run-1", epoch=1, assignment=assignment
    ).decode()
    links.receive(served.controller, served.ledger, "node-a", "inst-a", frame)
    return served.rows("SELECT delivery FROM assignments")[0][0], connection.aborted


# ---- what a revocation writes ---------------------------------------------------------------------


def _linked(served) -> Cut:  # noqa: F811
    connection = Cut()
    served.controller.links["node-a"] = NodeLink(100, eligible=True, attempt=1, connection=connection)
    return connection


@pytest.mark.parametrize("key", [FIRST, None], ids=["keyed", "keyless"])
def test_a_node_becomes_revoked_its_token_closed_and_its_link_cut(served, key) -> None:  # noqa: F811
    register(served, key=key)
    register(served, "node-b", "inst-b", key=SECOND)
    token, other = issue(served)["token"], issue(served, "node-b")["token"]
    connection, mark, generation = _linked(served), last_number(served), served.generation()

    assert revoke(served) == {"node": "node-a"}

    # one transition for the node, its key and its token; the ended link's history row is the other
    assert served.generation() == generation + 2
    assert nodes_of(served) == [("node-a", "inst-a", generation + 1), ("node-b", "inst-b", None)]
    assert keys_of(served) == ([] if key is None else [(FIRST.key_id, 0)])
    assert keys_of(served, "node-b") == [(SECOND.key_id, 1)]
    assert tokens_of(served) == [("node-a", "closed", None), ("node-b", "open", None)]
    assert (served.controller.links, connection.aborted) == ({}, 1)
    assert served.rows("SELECT node, cause FROM node_disconnects") == [("node-a", "closed")]
    assert audit_after(served, mark) == [("local", "api", "node_revoke", "node-a", "accepted", None)]
    assert enrol(served, SECOND if key is None else keys.generate(), token) == "enrolment_token_revoked"
    assert served.consistent() == [] and other


def test_of_a_revoked_node_only_the_open_token_is_closed(served) -> None:  # noqa: F811
    register(served, key=FIRST)
    revoke(served)
    before = (nodes_of(served), keys_of(served))
    token = issue(served)["token"]

    assert revoke(served) == {"node": "node-a"}

    assert (nodes_of(served), keys_of(served)) == before
    assert tokens_of(served) == [("node-a", "closed", None)]
    assert enrol(served, SECOND, token) == "enrolment_token_revoked"
    assert revoke(served) == {"node": "node-a"}  # and with no token at all there is nothing to close
    assert (nodes_of(served), keys_of(served)) == before


def test_of_a_name_that_has_only_a_token_nothing_is_registered(served) -> None:  # noqa: F811
    token = issue(served)["token"]
    mark = last_number(served)

    assert revoke(served) == {"node": "node-a"}

    assert (nodes_of(served), keys_of(served), tokens_of(served)) == ([], [], [("node-a", "closed", None)])
    assert audit_after(served, mark) == [("local", "api", "node_revoke", "node-a", "accepted", None)]
    assert enrol(served, FIRST, token) == "enrolment_token_revoked"
    assert served.consistent() == []


@pytest.mark.parametrize("name", ["node-z", "node-a"], ids=["never_heard_of", "only_a_closed_token"])
def test_a_name_without_node_or_open_token_is_not_found(served, name: str) -> None:  # noqa: F811
    register(served, "node-b", "inst-b")
    issue(served)
    revoke(served)  # node-a's token is closed, and it has no node
    before, mark = (nodes_of(served), tokens_of(served)), last_number(served)

    with pytest.raises(admin.Refused) as caught:
        revoke(served, name)

    assert (caught.value.reason, admin.STATUS[caught.value.reason]) == ("node_not_found", 404)
    assert (nodes_of(served), tokens_of(served)) == before
    assert audit_after(served, mark) == [("local", "api", "node_revoke", name, "refused", "node_not_found")]


def test_a_revocation_works_under_the_stop(served, short) -> None:  # noqa: F811
    register(served, key=FIRST)
    issue(served)
    served.stop()
    connection = _linked(served)

    assert revoke(served) == {"node": "node-a"}

    assert [row[2] is not None for row in nodes_of(served)] == [True]
    assert (keys_of(served), tokens_of(served)) == ([(FIRST.key_id, 0)], [("node-a", "closed", None)])
    assert (served.controller.links, connection.aborted) == ({}, 1)
    assert served.consistent() == []
    with contextlib.closing(served.conn):
        pass
    assert_starts_again(served.path, short)


def test_a_retry_of_a_revocation_changes_nothing(served) -> None:  # noqa: F811
    register(served, key=FIRST)
    register(served, "node-b", "inst-b")
    revoke(served, request_id="r-1")
    assert enrol(served, SECOND, issue(served)["token"]) == "enrolled"
    issue(served)
    connection, mark = _linked(served), last_number(served)
    before = (nodes_of(served), keys_of(served), tokens_of(served))

    assert revoke(served, request_id="r-1") == {"node": "node-a"}

    assert (nodes_of(served), keys_of(served), tokens_of(served)) == before
    assert (list(served.controller.links), connection.aborted) == (["node-a"], 0)
    assert audit_after(served, mark) == [("local", "api", "node_revoke", "node-a", "replayed", None)]
    with pytest.raises(admin.Refused) as caught:
        revoke(served, "node-b", request_id="r-1")
    assert caught.value.reason == "command_id_reused"
    assert (nodes_of(served), keys_of(served), tokens_of(served)) == before


# ---- the node's runs ------------------------------------------------------------------------------

# what a revocation may write: everything else is a run's, a job's or the catalogue's and stays as it is
REVOCATION_S = (
    "nodes", "node_keys", "enrolment_tokens", "audit_log", "request_bindings", "node_disconnects",
    "sqlite_sequence",  # the history row's number
)


def _other_tables(served) -> dict[str, list[tuple]]:  # noqa: F811
    names = [name for (name,) in served.rows("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    return {name: served.rows(f"SELECT * FROM {name}") for name in names if name not in REVOCATION_S}


def test_the_node_s_runs_are_not_settled_moved_or_held(served) -> None:  # noqa: F811
    register(served, key=FIRST)
    register(served, "node-b", "inst-b")
    served.assign("run-1")
    served.assign("run-2")
    served.hold("run-2")
    served.write(("UPDATE assignments SET delivery = 'sent' WHERE run_id = 'run-2'", ()))
    assert served.ask("submit", run="run-3", payload={}, node="node-a")["ok"]  # queued for the node
    assert served.ask("submit", run="run-4", payload={})["ok"]  # queued for any node
    served.write(("INSERT INTO events (run_id, epoch, seq, content) VALUES ('run-1', 1, 1, '{}')", ()))
    _linked(served)
    served.controller.links["node-b"] = NodeLink(101, eligible=False, attempt=1, connection=Cut())
    before = _other_tables(served)
    before.pop("catalogue_meta")
    assert before["assignments"] and before["events"] and before["queue"] and before["holds"] and before["runs"]

    revoke(served)

    after = _other_tables(served)
    after.pop("catalogue_meta")  # its generation alone moved
    assert after == before
    nodes = {one["node"]: one for one in served.ask("nodes")["items"]}
    assert (nodes["node-a"]["revoked"], nodes["node-a"]["eligible"], nodes["node-a"]["link"]) == (True, False, None)
    assert (nodes["node-b"]["revoked"], nodes["node-b"]["link"]) == (False, 101)


# ---- a worker revoked at each point of its link ---------------------------------------------------

EVENTS = 40  # more than the worker's window of unacknowledged frames (32)


class _Controller(threading.Thread):
    """The controller of a loopback world, on a loop of its own: a test reads its admin socket with a
    blocking call."""

    def __init__(self, directory: Path) -> None:
        super().__init__(daemon=True)
        self.directory = directory
        self.ready = threading.Event()
        self.url = ""

    def run(self) -> None:
        asyncio.run(self._serve())

    async def _serve(self) -> None:
        config = codec.decode((self.directory / "controller.json").read_bytes())
        catalogue, deadline = config["catalogue"], config["heartbeat_deadline"]
        conn = start.open_catalogue(catalogue)
        try:
            self.loop, self.stopping = asyncio.get_running_loop(), asyncio.Event()
            interval = config["heartbeat_interval"]
            self.controller = Controller(clock=SystemClock(), retransmit_interval=interval, node_auth="key")
            self.ledger = Ledger(conn)
            handler = functools.partial(links.serve_link, self.controller, self.ledger, deadline, interval=interval)
            watcher = opening.Openings(self.controller, self.ledger, deadline)
            async with transport.listen(handler, own_host(), 0, watcher=watcher) as listener:
                served = admin_server.Admin(self.controller, self.ledger, catalogue=catalogue)
                async with await admin_server.serve(served, config["admin_socket"]):
                    self.url = f"ws://{own_host()}:{next(iter(listener.sockets)).getsockname()[1]}"
                    self.ready.set()
                    await self.stopping.wait()
        finally:
            conn.close()

    async def do(self, call: Callable[[Controller, Ledger], Any]) -> Any:
        """`call` as one step of the controller's loop."""

        async def step() -> Any:
            return call(self.controller, self.ledger)

        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(step(), self.loop))

    def close(self) -> None:
        self.loop.call_soon_threadsafe(self.stopping.set)
        self.join(wait_bound())


class Revocable(Loopback):
    served: _Controller

    async def start_controller(self) -> None:
        self.served = _Controller(self.directory)
        self.served.start()
        await wait_for_event_async(lambda: self.served.ready.is_set() or None, what="the controller to listen")
        self.relay.target = self.served.url

    def read(self, query: str, *parameters: Any) -> list[tuple]:
        with contextlib.closing(sqlite3.connect(self.directory / "catalogue.db")) as conn:
            return conn.execute(query, parameters).fetchall()

    def refusals(self, reason: str) -> list[tuple]:
        """The audit rows of openings of node-a that were refused `reason`. The relay passes a
        controller's close on without its reason, so the worker cannot say it."""
        return self.read(
            "SELECT action, target FROM audit_log WHERE interface = 'worker' AND reason = ?", reason
        )

    async def refused(self, reason: str) -> None:
        found = await wait_for_event_async(
            lambda: self.refusals(reason) or None, what=f"the worker to be refused {reason}"
        )
        assert found[0] == ("connect", NODE)

    async def revoke(self) -> None:
        answer = await self.served.do(
            lambda controller, ledger: enrolment.revoke(controller, ledger, asked_revocation(NODE))
        )
        assert answer == {"node": NODE}
        shown = next(one for one in self.look("nodes")["items"] if one["node"] == NODE)
        assert (shown["revoked"], shown["eligible"], shown["link"]) == (True, False, None)

    async def enrol_again(self) -> None:
        """A new token and, on the worker's installation, a new key: kept as the candidate `join` will
        keep it, and enrolled by the helper's own `join` and `enrol`. The running worker then dials
        with it."""
        key = keys.generate()
        keys.write(self.directory / "state" / keys.CANDIDATE_FILE, key)
        identity = next(one for one in self.look("nodes")["items"] if one["node"] == NODE)["identity"]
        token = await self.served.do(
            lambda controller, ledger: enrolment.issue(controller, ledger, asked_for(NODE))["token"]
        )
        async with transport.dial(self.served.url) as worker:
            assert await played.enrol(worker, NODE, identity, key=key, token=token) == "enrolled"
        await self.linked()

    async def send(self, ident: str, kind: str) -> socket.socket:
        """A command whose answer nobody waits for, once it is bound; the open connection."""
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(wait_bound())
        client.connect(self.admin)
        client.sendall(socket_line.line(
            {"verb": "command", "id": ident, "run": RUN, "kind": kind, "arguments": {}}
        ) + b"\n")
        await wait_for_event_async(lambda: self.bindings_of(ident) or None, what=f"{ident} bound")
        return client

    def bindings_of(self, ident: str) -> list[tuple]:
        return self.read("SELECT answer FROM command_bindings WHERE command_id = ?", ident)

    async def submit(self, **payload: Any) -> None:
        await self.join()
        await self.linked()
        await self.ask("submit", run=RUN, payload={**HELD, **payload}, node=NODE)
        await self.held()

    async def completes(self, final: int) -> None:
        await self.command("go-on", "release")
        await self.completed(final=final)


@contextlib.asynccontextmanager
async def revocable() -> AsyncIterator[Revocable]:
    with tempfile.TemporaryDirectory(prefix="dr-") as short_:  # a socket path is short
        async with FrameRelay(FrameProxy(seed=21), "", name=NODE) as relay:
            one = Revocable(Path(short_).resolve(), relay, node_auth="key")
            try:
                status, output = await one.run(*one.command_line("controller", "--init"))
                assert status == 0, output
                await one.start_controller()
                yield one
            except BaseException:
                print(one.logs())
                raise
            finally:
                one.close()
                if hasattr(one, "served"):
                    # in a thread: the relay, on this loop, carries the controller's closes
                    await asyncio.to_thread(one.served.close)


def _numbered(data: bytes | str) -> bool:
    return "number" in codec.decode(data)


async def test_revoked_while_events_stream_and_enrolled_again() -> None:
    async with revocable() as one:
        await one.submit(events=EVENTS)
        proxy = one.relay.proxy
        # nothing the worker numbers arrives from here on: what the engine emits now stays in flight
        proxy.set_mode("delay", sender=frames.WORKER, match=_numbered)
        with contextlib.closing(await one.send("go-on", "release")):
            events = of_type("events")

            def in_flight() -> bool | None:
                held = [codec.decode(one.data) for one in proxy.held() if events(one.data)]
                return sum(len(frame["events"]) for frame in held) >= 10 or None

            await wait_for_event_async(in_flight, what="events in flight")

            await one.revoke()

            assert len(one.items("events", run=RUN)) == HOLD_AT
            proxy.set_mode("pass")
            await one.refused("node_revoked")
            await one.enrol_again()
            await one.command("go-on", "release")
        await one.completed(final=EVENTS)


async def _held_frame(one: Revocable, frame_type: str) -> Held:
    """Cut the worker's link and keep the next frame of `frame_type` it sends."""
    proxy = one.relay.proxy
    proxy.set_mode("cut")
    proxy.set_mode("pass")
    proxy.set_mode("delay", sender=frames.WORKER, match=of_type(frame_type), count=1)
    [held] = await wait_for_event_async(lambda: proxy.held() or None, what=f"a {frame_type}")
    return held


@pytest.mark.parametrize("frame_type", ["proof", "hello"], ids=["before_its_proof", "before_the_admission"])
async def test_revoked_during_an_opening_and_enrolled_again(frame_type: str) -> None:
    async with revocable() as one:
        await one.submit()
        held = await _held_frame(one, frame_type)
        await one.unlinked()

        await one.revoke()
        assert not one.refusals("node_revoked")
        one.relay.proxy.release(held)

        # the admission of this connection fails, and the next one is refused at its `connect`
        await one.refused("node_key_not_current")
        await one.refused("node_revoked")
        await one.enrol_again()
        await one.completes(final=HELD["events"])


async def test_revoked_between_a_command_s_binding_and_its_answer_and_enrolled_again() -> None:
    async with revocable() as one:
        await one.submit(note_barrier=True)
        with contextlib.closing(await one.send("bound", "note")):
            await wait_for_event_async(lambda: barrier_reached(one.run_dir, 1, "bound"), what="the barrier")
            assert one.bindings_of("bound") == [(None,)]

            await one.revoke()
            release_barrier(one.run_dir, 1, "bound")  # the engine replies to a worker with no link
            await one.refused("node_revoked")
            assert one.bindings_of("bound") == [(None,)]
            await one.enrol_again()

            assert (await one.command("bound", "note"))["result"] == 1
        assert read_counter(one.run_dir) == 1
        await one.completes(final=HELD["events"])
