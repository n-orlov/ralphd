"""The transport and serialization obligations of a distributed run (PRD E.5, P.15).

The half-close, the late hello and the scan are on real child processes, a real temporary run root
and real sockets, on the harness of ``test_dist_events_processes``: the controller, the worker, the
launcher and the paced engine are processes of their own and the link runs through the frame relay.
A send and a commit meet inside one controller process, so that pair is two threads of this one, on
a real catalogue file.

Run as a program, this module is the controller (``controller <dir> <point> <config>``), the engine
(``engine <dir> <point> <launch argument>``) or the worker (``worker <dir> <point>``). The worker
keeps the journal of ``test_dist_events_processes``, to which it adds the start of each scan, each
write as it is asked for and as it is done, and each hello it has sent. The test arms one of its two
barriers by name: ``query:<n>``, before a scan asks the launcher for the ``n``-th time, and
``hello``, before a scan's hello is sent.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import os
import signal
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import admin_server, assignments, delivery
from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.protocol import codec, frames, manifest, transport
from ralphd.dist.store import catalogue as store
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.ingest import Ingestor
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.scan import Scanner
from ralphd.dist.worker.serializer import Serializer
from ralphd.dist.worker.worker import Worker
from ralphd.testing.distfake.proxy import of_type
from ralphd.testing.distfake.relay import FrameRelay
from tests.component.distributed import test_dist_abort_processes as chain
from tests.component.distributed import test_dist_events_processes as events
from tests.component.distributed.test_dist_dispatch import Controlling
from tests.component.distributed.test_dist_ledger import Watched as WatchedLock
from tests.component.distributed.test_dist_ledger_barriers import node
from tests.component.distributed.test_dist_redelivery_processes import (
    FAULTED,
    Quick,
    _default_sigint,
)
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

MODULE = [sys.executable, "-m", "tests.component.distributed.test_dist_obligations_transport"]

# longer than any of these tests: the controller must not cut a link the test holds still
CONTROLLER_DEADLINE = 600
CLOSE_WAIT = "08"  # of /proc/net/tcp: the peer has sent its end of stream and this end has not closed


# --- the processes ----------------------------------------------------------------------------------


def worker_process(directory: str, point: str) -> int:
    """The worker's start, as ``python -m ralphd.dist.worker`` makes it, over its journal and its
    scan barriers."""
    hold = chain.Hold(directory, "worker")
    journal = functools.partial(events.journal, directory)
    watched = events.Watched(directory, events.Armed(directory, "none"))
    worker_start.Ingestor = functools.partial(Ingestor, fs=watched)
    scan, ask, write, send = Scanner._scan, Scanner._ask, Serializer.write, transport.send_text
    asked = 0

    async def scanning(self: Scanner, turn: Any, attempt: int) -> Any:
        nonlocal asked
        asked = 0
        journal("scan")  # the scan holds the serializer from here until its hello is sent
        return await scan(self, turn, attempt)

    async def asking(self: Scanner, run: str, assignment: str) -> Any:
        nonlocal asked
        asked += 1
        await asyncio.to_thread(hold.reach, f"query:{asked}")
        return await ask(self, run, assignment)

    async def writing(self: Serializer, step: Callable[[], Any]) -> Any:
        journal("requested", step.__qualname__.removesuffix(".<locals>.<lambda>"))
        done = await write(self, step)
        journal("written")
        return done

    async def send_text(connection: Any, data: Any) -> None:
        said = codec.decode(data)["type"] == "hello"
        if said:
            await asyncio.to_thread(hold.reach, "hello")
        await send(connection, data)
        if said:
            journal("hello")  # before the scan lets the serializer go

    Scanner._scan, Scanner._ask, Serializer.write = scanning, asking, writing
    transport.send_text = send_text
    config = worker_start.load_config(os.path.join(directory, "worker.json"))
    with worker_start.sole_worker(config["state_dir"]):
        installation = worker_start.check_installation(config["state_dir"], config["run_root"])
        worker = Worker(clock=Quick(), store=WorkerRecords(config["state_dir"], fs=watched))
        asyncio.run(worker_start.serve_forever(worker, config, installation))
    return 0


# --- the test's side --------------------------------------------------------------------------------


class Linked(events.Streaming):
    """``test_dist_events_processes``' node-a over this module's worker."""

    module = MODULE
    arm, held, go_on = chain.Aborting.arm, chain.Aborting.held, chain.Aborting.go_on
    restart_worker = chain.Aborting.restart_worker

    def configure(self, port: int) -> Path:
        path = super().configure(port)
        config = codec.decode(path.read_bytes())
        path.write_bytes(codec.canonical_dumps({**config, "heartbeat_deadline": CONTROLLER_DEADLINE}))
        return path

    def tap(self) -> None:
        """Keep the frames again: a ``pass`` forgets every rule of the relay."""
        self.proxy.set_mode("drop", match=self._tap)

    def hellos(self) -> list[dict]:
        return [frame for frame in self.heard if frame["type"] == "hello"]

    async def welcome_after(self, count: int) -> dict:
        await wait_for_event_async(lambda: len(self.welcomes) > count or None, what="the next welcome")
        return self.welcomes[count]


def linked():
    return node("none", kind=Linked, engine=MODULE)


# --- (1) a half-close -------------------------------------------------------------------------------


def stopped(process: subprocess.Popen) -> bool:
    with open(f"/proc/{process.pid}/stat", encoding="ascii") as handle:
        return handle.read().rpartition(")")[2].split()[0] == "T"


def unread_behind_an_end_of_stream(port: int) -> int:
    """The bytes a socket of local `port` has yet to read though its peer's end of stream is in."""
    with open("/proc/net/tcp", encoding="ascii") as handle:
        rows = [line.split() for line in handle.readlines()[1:]]
    return sum(
        int(row[4].split(":")[1], 16)
        for row in rows
        if int(row[1].split(":")[1], 16) == port and row[3] == CLOSE_WAIT
    )


def seqs(frames_: list[dict]) -> set[int]:
    return {frame["events"][0]["seq"] for frame in frames_ if frame["type"] == "events"}


async def test_a_half_closed_socket_loses_nothing_acknowledged() -> None:
    """The controller is stopped, so what the worker sent and its end of stream are both waiting in
    the controller's socket, unread, when it goes on."""
    async with linked() as (one, port):
        await events.submit(one)
        one.allow(3)
        await one.committed(3)
        await one.covered(3)
        link = one.proxy.links[-1]

        one.controller_child.send_signal(signal.SIGSTOP)
        try:
            await wait_for_event_async(lambda: stopped(one.controller_child) or None, what="the stop")
            one.allow(6)
            await wait_for_event_async(lambda: {4, 5, 6} <= seqs(one.heard) or None, what="events 4 to 6")
            one.proxy.set_mode("half-close", sender=frames.WORKER)
            await wait_for_event_async(
                lambda: unread_behind_an_end_of_stream(port) or None, what="the end of stream, unread frames"
            )

            def unsent() -> set[int]:
                return seqs([codec.decode(lost.data) for lost in one.proxy.lost if lost.link is link])

            # what the worker writes from here never reaches the controller's socket
            one.allow(10)
            await wait_for_event_async(lambda: {7, 8, 9, 10} <= unsent() or None, what="events 7 to 10 lost")
            assert one.positions() == [1, 2, 3]
            welcomes, heard = len(one.welcomes), len(one.heard)
        finally:
            one.controller_child.send_signal(signal.SIGCONT)

        welcome = await one.welcome_after(welcomes)
        # consumed from the half-closed socket, before the next link said its hello
        assert [(at["run"], at["position"]) for at in welcome["positions"]] == [(FAULTED, 6)]
        await one.committed(10)
        await one.covered(10)
        one.assert_history(10)  # each once, nothing held
        assert seqs(one.heard[heard:]) == {7, 8, 9, 10}


# --- (1) an obsolete hello --------------------------------------------------------------------------


async def test_an_older_connections_hello_delivered_last_is_dropped(monkeypatch) -> None:
    closes: list[tuple] = []
    read = FrameRelay._read

    async def reading(self: FrameRelay, link: Any, sender: str, connection: Any) -> None:
        await read(self, link, sender, connection)
        closes.append((link, sender, connection.close_code, connection.close_reason))

    monkeypatch.setattr(FrameRelay, "_read", reading)

    async with linked() as (one, _):
        # the next dial's hello is kept back
        one.proxy.set_mode("cut")
        one.proxy.set_mode("pass")
        one.tap()
        one.proxy.set_mode("delay", sender=frames.WORKER, match=of_type("hello"), count=1)
        [older] = await wait_for_event_async(lambda: one.proxy.held() or None, what="the kept hello")

        # the worker alone sees that connection end: the controller's side of it stays open
        welcomes = len(one.welcomes)
        one.proxy.set_mode("cut", notify=(frames.WORKER,))
        one.proxy.set_mode("pass")
        one.tap()
        welcome = await one.welcome_after(welcomes)
        kept = codec.decode(older.data)
        assert older.link.superseded and frames.CONTROLLER not in older.link.gone
        assert kept["attempt"] < welcome["attempt"]
        links, welcomes = len(one.proxy.links), len(one.welcomes)

        one.proxy.release(older)

        def closed() -> list[tuple] | None:
            return [c[2:] for c in closes if c[0] is older.link and c[1] == frames.CONTROLLER] or None

        assert await wait_for_event_async(closed, what="the controller to close the older connection") == [
            (transport.REFUSED_CODE, "dropped")
        ]

        # the newer link is still the node's: work goes over it and nothing dials again
        await events.submit(one)
        one.allow(3)
        await one.committed(3)
        await one.covered(3)
        one.assert_history(3)
        assert (len(one.proxy.links), len(one.welcomes)) == (links, welcomes)


# --- (2) a send and a commit ------------------------------------------------------------------------


class Barrier:
    """Stops the thread that reaches it, once armed, until the test lets it go."""

    def __init__(self) -> None:
        self.armed = False
        self.reached = threading.Event()
        self.released = threading.Event()

    def reach(self) -> None:
        if not self.armed:
            return
        self.armed = False
        self.reached.set()
        assert self.released.wait(wait_bound())


@pytest.mark.parametrize("barred", ["hold", "stop"])
@pytest.mark.parametrize("first", ["commit", "send"])
def test_a_send_checked_against_a_blocked_commit_is_serialized(
    tmp_path, monkeypatch, first: str, barred: str
) -> None:
    committing, sending = Barrier(), Barrier()
    order: list[str] = []

    class Blocked(sqlite3.Connection):
        def execute(self, sql, *parameters):
            if sql != "COMMIT":
                return super().execute(sql, *parameters)
            committing.reach()
            done = super().execute(sql, *parameters)
            order.append("committed")
            return done

    controlling = Controlling(tmp_path)
    controlling.conn.close()
    catalogue = tmp_path / "catalogue.db"
    connect = functools.partial(sqlite3.connect, factory=Blocked, check_same_thread=False)
    controlling.conn = store.open_connection(catalogue, connect=connect)
    controlling.ledger = Ledger(controlling.conn, die=pytest.fail)
    controlling.admin = admin_server.Admin(controlling.controller, controlling.ledger, catalogue=str(catalogue))

    def committed() -> list[tuple]:
        """What the catalogue file holds against a send, as another connection reads it."""
        observer = sqlite3.connect(f"file:{catalogue}?mode=ro", uri=True, isolation_level=None)
        try:
            table = "holds" if barred == "hold" else "stop"
            return observer.execute(f"SELECT * FROM {table}").fetchall()
        finally:
            observer.close()

    controlling.welcome("node-a")
    asyncio.run(controlling.submit("run-1"))
    assert [(kind, run) for kind, _, run in controlling.sent()] == [(assignments.ASSIGNMENT, "run-1")]
    assignment = controlling.assignment("run-1")

    queue = delivery.send_numbered

    def checked_then_queued(*arguments: Any) -> None:
        sending.reach()  # the check has passed, and the frame is not yet on the link
        queue(*arguments)
        order.append("queued")

    monkeypatch.setattr(delivery, "send_numbered", checked_then_queued)

    def send() -> None:
        assignments.hand_out(controlling.controller, controlling.ledger, "node-a", assignment, assignments.ASSIGNMENT)

    def commit() -> None:
        controlling.hold("run-1") if barred == "hold" else controlling.stop()

    failed: list[BaseException] = []

    def run(act: Callable[[], None]) -> threading.Thread:
        def guarded() -> None:
            try:
                act()
            except BaseException as exc:  # pytest.fail of the ledger's `die` too
                failed.append(exc)

        thread = threading.Thread(target=guarded)
        thread.start()
        return thread

    lock = WatchedLock(controlling.ledger)
    contended = threading.Event()
    one, other, barrier = (commit, send, committing) if first == "commit" else (send, commit, sending)
    del order[:]
    barrier.armed = True
    threads = [run(one)]
    try:
        assert barrier.reached.wait(wait_bound())
        lock.waiting.append(contended)
        threads.append(run(other))
        assert contended.wait(wait_bound())  # it waits for the one at the barrier
        assert committed() == [] and order == []
        assert controlling.controller.links["node-a"].outbox.empty()
    finally:
        barrier.released.set()
        for thread in threads:
            thread.join(wait_bound())
        controlling.conn.close()

    assert failed == [] and not any(thread.is_alive() for thread in threads)
    assert len(committed()) == 1
    link = controlling.controller.links["node-a"]
    if first == "commit":  # the check saw the commit: not sent at all
        assert order == ["committed"]
        assert controlling.sent() == [] and link.numbered == 1
    else:  # sent under the state the check saw, and the commit came after
        assert order == ["queued", "committed"]
        assert [(kind, run) for kind, _, run in controlling.sent()] == [(assignments.ASSIGNMENT, "run-1")]


# --- (2) a write and a scan -------------------------------------------------------------------------


async def test_a_write_requested_mid_scan_waits_for_the_hello() -> None:
    """The scan is held, the engine emits an event, and the ingestion asks to write: its first write
    of a pass, without which it buffers nothing."""
    async with linked() as (one, _):
        await events.submit(one)
        one.allow(2)
        await one.committed(2)
        await one.covered(2)

        one.arm("worker", "query:2")
        hellos = len(one.hellos())
        one.proxy.set_mode("cut")
        one.proxy.set_mode("pass")
        one.tap()
        await one.held("worker", "query:2")
        opened = max(at for at, entry in enumerate(one.journalled()) if entry == ["scan"])
        buffer = one.buffer_file().read_bytes()

        def mid_scan() -> list[list]:
            return one.journalled()[opened:]

        one.allow(3)
        await one.engine_at(3)
        asked = ["requested", "WorkerRecords.record_source"]
        await wait_for_event_async(lambda: asked in mid_scan() or None, what="the ingestion to ask to write")
        assert one.buffer_file().read_bytes() == buffer
        assert not [entry for entry in mid_scan() if entry[0] in ("written", "buffer", "hello")]
        assert len(one.hellos()) == hellos

        await one.go_on("worker")
        await one.committed(3)
        one.assert_history(3)
        after = mid_scan()
        said = after.index(["hello"])
        assert after.index(asked) < said
        assert not [entry for entry in after[:said] if entry[0] in ("written", "buffer")]
        assert [entry[1] for entry in after[said:] if entry[0] == "buffer"][:1] == [3]
        assert one.hellos()[hellos]["entries"][0]["buffered"]["last"] == 2


# every observation of a scan of three runs whose locks others hold: two reads that agree
FOREIGN = ("run-a", "run-b", "run-c")
MADE = [run for _ in range(2) for run in FOREIGN]


@contextlib.contextmanager
def foreign_locks(one: Linked):
    """A process holding the lock of each run of `FOREIGN`, none of which the node has a record of."""
    holders = []
    try:
        for run in FOREIGN:
            one.run_dir(run).mkdir()
            holder = subprocess.Popen(
                [sys.executable, "-m", "ralphd.testing.distfake.children", "hold", str(one.run_dir(run))],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, preexec_fn=_default_sigint,  # noqa: PLW1509
            )
            holders.append(holder)
            assert holder.stdout.readline() == "held\n"
        yield
    finally:
        for holder in holders:
            holder.kill()
            holder.wait(wait_bound())


@pytest.mark.parametrize("made", range(1, len(MADE) + 1), ids=[f"{at + 1}-{run}" for at, run in enumerate(MADE)])
async def test_a_worker_killed_mid_scan_has_logged_each_observation_made(made: int) -> None:
    """Killed with `made` readings taken: before it asks for the next, or, after the last, before
    the hello that would carry them."""
    point = f"query:{made + 1}" if made < len(MADE) else "hello"
    async with linked() as (one, _):
        records = WorkerRecords(one.directory / "state")
        # bound first: an unbound worker with anything logged is refused at its next start
        await wait_for_event_async(lambda: records.binding()["catalogue"], what="the binding")
        one.kill_worker()
        assert records.evidence() == []
        with foreign_locks(one):
            hellos = len(one.hellos())
            one.arm("worker", point)
            one.start_worker("none")
            await one.held("worker", point)
            one.kill_worker()

            unidentified = {"reading": "unidentified", "holder": None}
            expected = [
                {"id": at, "kind": manifest.OBSERVATION_KIND, "body": {"run": run, "lock": unidentified}}
                for at, run in enumerate(MADE[:made], 1)
            ]
            assert records.evidence() == expected
            assert len(one.hellos()) == hellos  # none of it had been sent

            await one.restart_worker()
            assert one.hellos()[hellos]["evidence"][:made] == expected


def main(argv: list[str]) -> int:
    role, arguments = argv[0], argv[1:]
    roles = {"controller": events.controller_process, "worker": worker_process, "engine": events.engine_process}
    return roles[role](*arguments)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
