"""First binding, the welcome's catalogue check and the refusal of an impostor (PRD P.4).

The controller is the real link server on a new or seeded catalogue on a loopback websocket, and the
worker the real start sequence with a real launcher, on the fake clock. Faults on the link go through
the frame relay.

Run as a program (``<config> <dir> <barrier>``), this module is one worker process stopped while it
writes its binding: ``unwritten`` before the record has its name, ``renamed`` after that and before
its directory is synced.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import needs

needs.require_websockets()

from websockets.exceptions import ConnectionClosed

from ralphd.dist.controller import manifest_transition
from ralphd.dist.controller.admin_server import Admin
from ralphd.dist.controller.ledger import Decision, Write
from ralphd.dist.protocol import codec, frames, seam, transport
from ralphd.dist.protocol.clock import SystemClock
from ralphd.dist.protocol.durable import Filesystem
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.records import BINDING_FILE, ENTRY_DIRS, WorkerRecords
from ralphd.dist.worker.session import Session, Unacceptable
from ralphd.dist.worker.worker import Worker
from ralphd.testing.distfake import manifests, opening
from ralphd.testing.distfake.children import REACHED_FILE, RELEASE_FIFO, Barrier
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.proxy import FrameProxy, of_type
from ralphd.testing.distfake.relay import FrameRelay
from tests.component.distributed.test_dist_worker_start import Admitting, Node
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

REPOSITORY = Path(__file__).resolve().parents[3]
WORKER = [sys.executable, "-m", "tests.component.distributed.test_dist_binding"]
OTHER = "cat-9999"


class BarrierBinding(Filesystem):
    """The real filesystem, telling `barrier` how far the write of the binding has come."""

    def __init__(self, barrier: Barrier) -> None:
        self.barrier = barrier

    def rename(self, source: str, target: str) -> None:
        binding = os.path.basename(target) == BINDING_FILE
        if binding:
            self.barrier.reach("unwritten")
        super().rename(source, target)
        if binding:
            self.barrier.reach("renamed")


class NoBinding(Filesystem):
    """A disk that will not give the binding its name."""

    def rename(self, source: str, target: str) -> None:
        if os.path.basename(target) == BINDING_FILE:
            raise OSError("no room")
        super().rename(source, target)


@pytest.fixture
def node(tmp_path):
    """node-a's installation, not yet bound to any catalogue."""
    with tempfile.TemporaryDirectory(prefix="ws-") as short:
        (tmp_path / "node").mkdir()
        one = Node(tmp_path / "node", Path(short))
        seam.reset_hits()
        yield one
        for launcher in one.launchers:
            launcher.close()


async def admin(controller: Admitting, path: Path, verb: str, **arguments) -> dict:
    served = Admin(controller.controller, controller.ledger, catalogue=str(path / "catalogue.db"))
    return await served.handle(socket_line.line({"verb": verb, **arguments}))


@pytest.fixture
async def queued(tmp_path, monkeypatch):
    """A new catalogue with node-a registered and one job waiting for it."""
    one = Admitting(tmp_path, monkeypatch, seed=False)
    assert (await admin(one, tmp_path, "register", node="node-a", identity="inst-a"))["ok"]
    assert (await admin(one, tmp_path, "submit", run="run-1", payload={}))["ok"]
    yield one
    one.conn.close()


def assignments_of(controller: Admitting) -> list:
    return controller.ledger.read(lambda view: view.rows("SELECT assignment_id, delivery FROM assignments"))


async def delivery(controller: Admitting, wanted: str) -> str:
    """The id of the one assignment, once its delivery is `wanted`."""

    def found() -> str | None:
        rows = assignments_of(controller)
        return rows[0][0] if rows and rows[0][1] == wanted else None

    return await wait_for_event_async(found, what=f"the assignment to be {wanted}")


def assert_bound_with_one_record(node: Node, controller: Admitting, assignment: str) -> None:
    assert node.records.binding()["catalogue"] == manifests.CATALOGUE
    [record] = node.records.assignments()
    assert (record["assignment"], record["catalogue"]) == (assignment, manifests.CATALOGUE)
    assert assignments_of(controller) == [(assignment, "accepted")]
    assert controller.holds() == []
    assert controller.ledger.read(lambda view: view.rows("SELECT * FROM stop")) == []


def header(hello: dict) -> tuple:
    return hello["attempt"], hello["catalogue"], hello["entries"]


# --- the worker killed between the welcome and its binding ------------------------------------------------


@pytest.mark.parametrize("barrier", ["unwritten", "renamed"])
async def test_a_worker_killed_between_welcome_and_binding_loses_nothing(node, queued, tmp_path, barrier) -> None:
    directory = tmp_path / "barrier"
    directory.mkdir()
    os.mkfifo(directory / RELEASE_FIFO)

    async with node.launching(), queued.listening() as url:
        node.config(url)
        child = await asyncio.create_subprocess_exec(
            *WORKER, str(node.config_file), str(directory), barrier, cwd=REPOSITORY, stdout=asyncio.subprocess.DEVNULL
        )
        try:
            await wait_for_event_async(lambda: (directory / REACHED_FILE).exists() or None, what="the barrier")
            assignment = await delivery(queued, "sent")  # handed out on the welcome it is taking
        finally:
            child.kill()
            await child.wait()
        # nothing was applied or answered before the binding
        assert node.records.assignments() == [] and assignments_of(queued) == [(assignment, "sent")]
        assert (node.state / BINDING_FILE).exists() == (barrier == "renamed")

        node.records = WorkerRecords(node.state)  # the next process
        async with node.running(url):
            assert await delivery(queued, "accepted") == assignment

    bound = None if barrier == "unwritten" else manifests.CATALOGUE
    assert [header(hello) for hello in queued.hellos] == [(1, None, []), (2, bound, [])]
    assert [admission.outcome for admission in queued.admissions] == ["admitted"] * 2
    assert_bound_with_one_record(node, queued, assignment)


# --- a reconnect racing the first binding -----------------------------------------------------------------


def drop_the_welcome(proxy: FrameProxy) -> None:
    proxy.set_mode("drop", sender=frames.CONTROLLER, match=of_type("welcome"), count=1)


async def welcome_lost(node: Node, controller: Admitting, proxy: FrameProxy) -> None:
    """The welcome never arrives, so the assignment behind it ends the link: the next is unbound too."""
    assert await node.backoff() == 1
    assert node.records.assignments() == [] and node.records.binding()["catalogue"] is None
    node.clock.advance(1)
    await delivery(controller, "accepted")
    assert [header(hello) for hello in controller.hellos] == [(1, None, []), (2, None, [])]


def hold_the_first_hello(proxy: FrameProxy) -> None:
    proxy.set_mode("delay", sender=frames.WORKER, match=of_type("hello"), count=1)


async def old_hello_overtaken(node: Node, controller: Admitting, proxy: FrameProxy) -> None:
    """The first unbound hello arrives only after a second one has bound the installation."""
    [held] = await wait_for_event_async(lambda: proxy.held() or None, what="the first hello to be held")
    proxy.set_mode("cut", notify=(frames.WORKER,))  # the controller's end stays open
    proxy.set_mode("pass")
    assert await node.backoff() == 1
    node.clock.advance(1)
    await delivery(controller, "accepted")
    current = controller.controller.links["node-a"].link

    proxy.release(held)

    await wait_for_event_async(lambda: len(controller.admissions) == 2 or None, what="the old hello")
    assert [admission.outcome for admission in controller.admissions] == ["admitted", "dropped"]
    assert [header(hello) for hello in controller.hellos] == [(2, None, []), (1, None, [])]
    assert controller.controller.links["node-a"].link == current


RACES = {
    "welcome_lost": (drop_the_welcome, welcome_lost),
    "old_hello_overtaken": (hold_the_first_hello, old_hello_overtaken),
}


@pytest.mark.parametrize("race", RACES)
async def test_first_binding_race(node, queued, race: str) -> None:
    fault, play = RACES[race]
    proxy = FrameProxy(seed=39)
    fault(proxy)  # before the worker first dials
    async with node.launching(), queued.listening() as url, FrameRelay(proxy, url, name="node-a") as relay:
        async with node.running(relay.url):
            await play(node, queued, proxy)
            await wait_for_event_async(lambda: "start" in node.verbs() or None, what="the engine to be asked for")

    [(assignment, _)] = assignments_of(queued)
    assert_bound_with_one_record(node, queued, assignment)


# --- the worker's side of the welcome ----------------------------------------------------------------------


class Welcomed:
    """node-a's session, driven frame by frame on real records; `sent` is what it answered."""

    def __init__(self, path: Path, fs: Filesystem | None = None) -> None:
        (path / "state").mkdir()
        self.records = WorkerRecords(path / "state", **({} if fs is None else {"fs": fs}))
        self.sent: list[str] = []
        self.launches = Launches(store=self.records, request=self.request, clock=FakeClock(), delay=lambda n: 1)
        self.session = self.link()

    def link(self) -> Session:
        return Session(
            store=self.records, launches=self.launches, send=self.send, node="node-a", identity="inst-a",
            clock=FakeClock(), retransmit_interval=5,
        )

    async def send(self, message: str) -> None:
        kind = codec.decode(message)["type"]
        if kind in frames.NUMBERED_TYPES:  # not the link's own acks
            self.sent.append(kind)

    async def request(self, message) -> dict:
        return {"ok": True, "state": "starting", "reason": None}

    async def welcome(self, catalogue: str = manifests.CATALOGUE) -> None:
        await self.session.handle(frames.encode_frame(
            "welcome", link=1, attempt=1, version=1, catalogue=catalogue, generation=5, positions=[]
        ).decode())

    async def assign(self, catalogue: str = manifests.CATALOGUE) -> None:
        fields = {**manifests.assignment_frame(1), "catalogue": catalogue}
        await self.session.handle(
            frames.encode_frame("assignment", link=1, attempt=1, number=1, **fields).decode()
        )


async def test_a_binding_that_cannot_be_written_applies_and_answers_nothing(tmp_path) -> None:
    worker = Welcomed(tmp_path, NoBinding())

    with pytest.raises(OSError, match="no room"):
        await worker.welcome()
    with pytest.raises(Unacceptable, match="before the welcome"):
        await worker.assign()

    assert worker.records.assignments() == [] and worker.sent == []
    assert worker.records.binding()["catalogue"] is None
    assert seam.hits()["welcome_binding"] > 0


async def test_without_the_binding_work_is_applied_unbound(tmp_path) -> None:
    worker = Welcomed(tmp_path)
    with seam.disabled("welcome_binding"):
        await worker.welcome()
        await worker.assign()

    assert worker.sent == ["accepted"] and worker.records.binding()["catalogue"] is None
    assert seam.bypassed()["welcome_binding"] > 0


async def test_a_bound_worker_refuses_a_welcome_of_another_catalogue(tmp_path) -> None:
    worker = Welcomed(tmp_path)
    await worker.records.bind(manifests.CATALOGUE, 5)
    seam.reset_hits()

    with pytest.raises(Unacceptable, match="^catalogue_mismatch: "):
        await worker.welcome(OTHER)
    with pytest.raises(Unacceptable, match="before the welcome"):
        await worker.assign(OTHER)

    assert worker.records.binding() == {"catalogue": manifests.CATALOGUE, "generation": 5}
    assert worker.records.assignments() == [] and worker.sent == []
    assert seam.hits()["welcome_catalogue_check"] > 0


async def test_without_the_catalogue_check_another_catalogues_work_is_taken(tmp_path) -> None:
    worker = Welcomed(tmp_path)
    await worker.records.bind(manifests.CATALOGUE, 5)
    with seam.disabled("welcome_catalogue_check"):
        await worker.welcome(OTHER)
        await worker.assign(OTHER)

    assert worker.sent == ["accepted"] and worker.records.binding()["catalogue"] == manifests.CATALOGUE
    assert seam.bypassed()["welcome_catalogue_check"] > 0


async def test_a_bound_worker_closes_the_link_of_a_welcome_of_another_catalogue(node) -> None:
    await node.take_assignments()
    closed: asyncio.Queue = asyncio.Queue()

    async def stranger(connection) -> None:
        """A controller of another catalogue that welcomes whoever says hello."""
        await opening.answer(connection)
        attempt = codec.decode(await transport.recv_text(connection))["attempt"]
        welcome = frames.encode_frame(
            "welcome", link=1, attempt=attempt, version=1, catalogue=OTHER, generation=9, positions=[]
        )
        await transport.send_text(connection, welcome.decode())
        with contextlib.suppress(ConnectionClosed):
            await transport.recv_text(connection)
            return  # the worker said something: nothing is queued, and the test fails waiting
        closed.put_nowait(attempt)

    async with node.launching(), transport.listen(stranger, "127.0.0.1", 0) as server:
        async with node.running(f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"):
            assert await asyncio.wait_for(closed.get(), wait_bound()) == 1
            assert await node.backoff() == 1

    assert node.records.binding() == {"catalogue": manifests.CATALOGUE, "generation": 5}
    assert [record["state"] for record in node.records.assignments()] == ["pending"] * 3


# --- an installation that is not the registered one --------------------------------------------------------


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    """node-a is inst-a's, with three accepted assignments, two bindings and committed events."""
    one = Admitting(tmp_path, monkeypatch)
    events = [
        Write("INSERT INTO events (run_id, epoch, seq, content) VALUES ('run-1', 1, ?, '{}')", (seq,)) for seq in (1, 2)
    ]
    cursor = Write("INSERT INTO event_cursors (run_id, epoch, cursor) VALUES ('run-1', 1, 2)")
    one.ledger.transition(lambda view: Decision([*events, cursor]))
    yield one
    one.conn.close()


def everything(path: Path) -> list[str]:
    """All the catalogue holds, read by a connection of its own."""
    with contextlib.closing(sqlite3.connect(path / "catalogue.db")) as conn:
        return list(conn.iterdump())


def generation_of(dumped: list[str]) -> int:
    [row] = [line for line in dumped if line.startswith('INSERT INTO "catalogue_meta"')]
    return int(row.split(",")[3])


def assert_counted(before: list[str], after: list[str]) -> None:
    """`after` is `before` with an impostor's counted refusal: its audit row and the generation of the
    commit that wrote it."""
    added = [line for line in after if line not in before]
    [row] = [line for line in added if 'INSERT INTO "audit_log"' in line]
    assert "NULL,NULL,NULL,'worker','127.0.0.1','connect','node-a',NULL,'refused','identity_mismatch'" in row
    assert [line for line in added if "audit_log" not in line and "catalogue_meta" not in line] == []
    assert len(after) == len(before) + 1
    assert generation_of(after) == generation_of(before) + 1


def genuine_hello(attempt: int = 3) -> str:
    return manifests.hello([manifests.assignment_entry(n) for n in (1, 2, 3)], attempt=attempt)


@pytest.mark.parametrize("attempt", [1, 9], ids=["a-lower-attempt", "a-higher-attempt"])
async def test_an_impostor_is_refused_and_the_live_link_kept(seeded, tmp_path, attempt: int) -> None:
    async with seeded.listening() as url, transport.dial(url) as genuine:
        await opening.say_hello(genuine, genuine_hello())
        await seeded.welcomed()
        live = seeded.controller.links["node-a"].link
        before = everything(tmp_path)

        async with transport.dial(url) as impostor:
            await opening.say_hello(impostor, manifests.hello(attempt=attempt, identity="inst-z"))
            with pytest.raises(ConnectionClosed) as ended:
                await asyncio.wait_for(impostor.recv(), wait_bound())

        assert ended.value.rcvd.reason == "identity_mismatch"
        assert seeded.controller.links["node-a"].link == live and seeded.eligible()
        assert_counted(before, everything(tmp_path))
    assert seam.hits()["impostor_refused"] > 0


async def test_reregistered_name_inherits_nothing(seeded, tmp_path) -> None:
    """A replacement made by ``--init`` under the old node's name, while the old one is linked and
    after it has gone."""
    with tempfile.TemporaryDirectory(prefix="ws-") as short:
        (tmp_path / "replacement").mkdir()
        new = Node(tmp_path / "replacement", Path(short), identity=None)

        def refusals() -> int:
            # refused at its `connect`, which is where each of them arrives
            return [(found, reason) for _, found, reason in seeded.connects].count((new.identity, "identity_mismatch"))

        try:
            async with new.launching(), seeded.listening() as url:
                async with transport.dial(url) as old:
                    await opening.say_hello(old, genuine_hello())
                    await seeded.welcomed()
                    live = seeded.controller.links["node-a"].link
                    before = everything(tmp_path)

                    reply = await admin(seeded, tmp_path, "register", node="node-a", identity=new.identity)
                    assert (reply["ok"], reply["reason"]) == (False, "node_registered")
                    # the refused register has its audit row, and nothing else changes from here on
                    registered = everything(tmp_path)
                    added = [line for line in registered if line not in before]
                    assert sum('INSERT INTO "audit_log"' in line for line in added) == 1
                    assert [line for line in added if "audit_log" not in line and "catalogue_meta" not in line] == []
                    assert len(registered) == len(before) + 1
                    before = registered

                    async with new.running(url):
                        await wait_for_event_async(lambda: refusals() == 1 or None, what="the refusal")
                        assert seeded.controller.links["node-a"].link == live
                        # counted once: the dials that follow are the rest of its minute, which the
                        # fake clock never ends
                        counted = everything(tmp_path)
                        assert_counted(before, counted)
                        before = counted

                        await old.close()
                        await wait_for_event_async(
                            lambda: "node-a" not in seeded.controller.links or None, what="the old link to end"
                        )
                        gone = everything(tmp_path)  # with the disconnect in its history
                        assert await new.backoff() == 1
                        new.clock.advance(1)
                        await wait_for_event_async(lambda: refusals() == 2 or None, what="the next refusal")

            assert seeded.controller.links == {} and everything(tmp_path) == gone
            # its `hello`, unbound and of a first attempt, is refused by the admission's own check too
            said = manifests.hello(attempt=1, identity=new.identity, catalogue=None, generation=None)
            admission = manifest_transition.apply_hello(seeded.ledger, said)
            assert (admission.outcome, admission.reason) == ("refused", "identity_mismatch")
            assert everything(tmp_path) == gone
            # it was welcomed to no catalogue and given no work, record or command
            assert new.records.binding() == {"catalogue": None, "generation": None}
            assert not any(os.path.exists(new.state / name) for name in ENTRY_DIRS)
            assert new.verbs() == set()  # refused before a scan: its launcher was asked nothing
        finally:
            for launcher in new.launchers:
                launcher.close()


def main(argv: list[str]) -> None:
    """The worker's start, as ``python -m ralphd.dist.worker`` makes it, over the barrier."""
    config_path, directory, at = argv
    config = worker_start.load_config(config_path)
    with worker_start.sole_worker(config["state_dir"]):
        installation = worker_start.check_installation(config["state_dir"], config["run_root"])
        store = WorkerRecords(config["state_dir"], fs=BarrierBinding(Barrier(directory, at)))
        worker = Worker(clock=SystemClock(), store=store)
        asyncio.run(worker_start.serve_forever(worker, config, installation))


if __name__ == "__main__":
    main(sys.argv[1:])
