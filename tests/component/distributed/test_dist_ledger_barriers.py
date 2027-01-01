"""The ledger's assignment boundaries across a controller killed with SIGKILL (PRD D.2).

The controller, the worker, the launcher and the engine are real processes; the link runs through the
frame relay, which records the assignments the controller sends. One run is submitted and its
assignment is taken to one of these points, where the controller is killed:

* ``before_assignment_commit``: the dispatch transition has written and not committed;
* ``before_send``: the assignment is committed and its frame has not left the controller;
* ``before_record``: the worker has the frame and no record of it;
* ``before_accepted``: the worker has its record and has not sent ``accepted``;
* ``before_accept_commit``: the controller has ``accepted`` and its transition has not committed;
* ``after_accept_commit``: it has committed.

Each point is a named barrier: the process that reaches it writes the name and waits, and the test
kills the controller only once it has read it. At the two points inside the worker the worker goes on
once the controller is back (its record then reaches the restarted controller), or is killed too.

A ``pending`` record is redelivered by a `resend`; a ``live`` one is not. ``run-1``'s worker cannot
write it ``live`` until the test lets it (``HeldPending``).

Run as a program, this module is the controller (``controller <dir> <point> <config>``) or the worker
(``worker <dir> <point>``). The launcher and the engine are those of
``test_dist_redelivery_processes``.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.protocol import codec, transport
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.worker import Worker
from ralphd.testing.distfake import children as fake
from ralphd.testing.distfake.proxy import Data
from ralphd.testing.distfake.relay import FrameRelay, own_host
from tests.component.distributed import test_dist_redelivery_processes as processes
from tests.component.distributed.test_dist_redelivery_processes import (
    ARMED,
    FAULTED,
    HEALTHY,
    SCRIPTS,
    Armed,
    Cluster,
    HeldPending,
    Quick,
)
from tests.event_wait import wait_bound, wait_for_event_async
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

MODULE = [sys.executable, "-m", "tests.component.distributed.test_dist_ledger_barriers"]

BEFORE_COMMIT = "before_assignment_commit"
BEFORE_SEND = "before_send"
BEFORE_RECORD = "before_record"
BEFORE_ACCEPTED = "before_accepted"
BEFORE_ACCEPT_COMMIT = "before_accept_commit"
AFTER_ACCEPT_COMMIT = "after_accept_commit"

PAYLOAD = codec.canonical_dumps(SCRIPTS[FAULTED])


# --- the processes ----------------------------------------------------------------------------------


def controller_process(directory: str, point: str, config: str) -> int:
    """``python -m ralphd.dist.controller`` over its barriers."""
    barrier = Armed(directory, point)

    class Trapped(sqlite3.Connection):
        writing: str | None = None  # which boundary the running transaction is

        def execute(self, sql, *parameters):
            if sql.startswith("BEGIN"):
                self.writing = None
            elif sql.startswith("INSERT INTO assignments"):
                self.writing = "assignment"
            elif sql.startswith("UPDATE assignments SET delivery") and sql.endswith("delivery = 'sent'"):
                self.writing = "accept"
            if journalled.at_decision(self, sql) and self.writing is not None:
                barrier.reach(f"before_{self.writing}_commit")
            if sql != "COMMIT":
                return super().execute(sql, *parameters)
            done = super().execute(sql, *parameters)
            if self.writing is not None:
                barrier.reach(f"after_{self.writing}_commit")
            return done

    send = transport.send_text

    async def send_text(connection: Any, data: Any) -> None:
        if codec.decode(data)["type"] == "assignment":
            barrier.reach(BEFORE_SEND)
        await send(connection, data)

    transport.send_text = send_text
    connect = functools.partial(sqlite3.connect, factory=Trapped, check_same_thread=False)
    journalled.say_decisions()
    return start.main([config], connect=connect)


def worker_process(directory: str, point: str) -> int:
    """The worker's start, as ``python -m ralphd.dist.worker`` makes it, over its two barriers."""
    barrier = Armed(directory, point)

    class Stopping(HeldPending):
        async def accept(self, frame):
            # in a thread, so that the stopped worker still sees its link end
            await asyncio.to_thread(barrier.reach, BEFORE_RECORD)
            done = await super().accept(frame)
            await asyncio.to_thread(barrier.reach, BEFORE_ACCEPTED)
            return done

    config = worker_start.load_config(os.path.join(directory, "worker.json"))
    with worker_start.sole_worker(config["state_dir"]):
        installation = worker_start.check_installation(config["state_dir"], config["run_root"])
        worker = Worker(clock=Quick(), store=Stopping(directory))
        asyncio.run(worker_start.serve_forever(worker, config, installation))
    return 0


# --- the test's side --------------------------------------------------------------------------------


class Node(Cluster):
    """node-a's processes and its controller, a child too: what is known of it is what its catalogue
    file and its admin socket say."""

    module = MODULE  # the program its controller and worker processes run

    def __init__(self, directory: Path, identity: str, point: str) -> None:
        super().__init__(directory, None, identity, point)
        self.catalogue = str(directory / "catalogue.db")
        self.controller_child: subprocess.Popen | None = None
        self.writers: list[asyncio.StreamWriter] = []  # of the admin requests
        self.sent: list[dict] = []  # every assignment and resend the relay was given
        self.answered: list[dict] = []  # every accepted
        self.welcomes: list[dict] = []
        self.proxy.set_mode("drop", match=self._tap)

    def _tap(self, data: Data) -> bool:
        frame = codec.decode(data)
        if frame["type"] in ("assignment", "resend"):
            self.sent.append(frame)
        elif frame["type"] == "accepted":
            self.answered.append(frame)
        elif frame["type"] == "welcome":
            self.welcomes.append(frame)
        return False  # nothing is dropped

    def configure(self, port: int) -> Path:
        config = self.directory / "controller.json"
        config.write_bytes(codec.canonical_dumps({
            "listen_host": own_host(),
            "listen_port": port,
            "catalogue": self.catalogue, **journalled.directories(self.catalogue),
            "admin_socket": str(self.directory / "admin.sock"),
            "heartbeat_interval": 5,
            "heartbeat_deadline": 15,
            "auth": "none",
            "node_auth": "none",
        }))
        return config

    async def start_controller(self, point: str, port: int = 0) -> int:
        """Start it and return the port it listens on."""
        config = self.configure(port)
        with open(self.directory / "controller.log", "ab") as log:
            process = subprocess.Popen(
                [*self.module, "controller", str(self.directory), point, str(config)], cwd=processes.REPOSITORY,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log,
                preexec_fn=processes._default_sigint,  # noqa: PLW1509
            )
        self.processes.append(process)
        self.controller_child = process
        said = await asyncio.wait_for(asyncio.to_thread(process.stdout.readline), wait_bound())
        assert said.startswith(b"controller: listening on "), (said, self.log("controller"))
        return int(said.rsplit(b":", 1)[1])

    def start_worker(self, point: str) -> None:
        with open(self.directory / "worker.log", "ab") as log:
            self.worker = subprocess.Popen(
                [*self.module, "worker", str(self.directory), point], cwd=processes.REPOSITORY, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=log, preexec_fn=processes._default_sigint,  # noqa: PLW1509
            )
        self.processes.append(self.worker)

    def log(self, role: str) -> str:
        return (self.directory / f"{role}.log").read_text(errors="replace")

    def kill_controller(self) -> None:
        assert self.controller_child.poll() is None, self.log("controller")
        self.kill(self.controller_child)
        assert self.controller_child.returncode == -signal.SIGKILL

    async def request(self, verb: str, **arguments: Any) -> asyncio.StreamReader:
        """Send one admin request; the reply is for the caller to read, if one comes."""
        reader, writer = await asyncio.open_unix_connection(str(self.directory / "admin.sock"))
        self.writers.append(writer)
        writer.write(socket_line.line({"verb": verb, **arguments}) + b"\n")
        await writer.drain()
        return reader

    async def admin(self, verb: str, **arguments: Any) -> dict:
        reader = await self.request(verb, **arguments)
        reply = codec.decode(await asyncio.wait_for(reader.readline(), wait_bound()))
        assert reply["ok"], reply
        return reply

    async def welcomed(self) -> None:
        """Wait for the welcome: a job submitted from here on is dispatched, at once or by it."""
        await wait_for_event_async(lambda: self.welcomes or None, what="the node to be welcomed")

    async def at_barrier(self) -> None:
        """The marker of the kill point, which nothing but reaching it writes."""
        path = self.directory / fake.REACHED_FILE

        def reached() -> str | None:
            assert self.controller_child.poll() is None, self.log("controller")
            return (path.exists() and path.read_text(encoding="ascii")) or None

        assert await wait_for_event_async(reached, what=f"the {self.point} barrier") == self.point

    def rows(self, sql: str) -> list[tuple]:
        """What a read-only observer of the catalogue file sees."""
        observer = sqlite3.connect(f"file:{self.catalogue}?mode=ro", uri=True, isolation_level=None)
        try:
            return observer.execute(sql).fetchall()
        finally:
            observer.close()

    def assignments(self) -> list[tuple]:
        return self.rows(
            "SELECT assignment_id, run_id, job_id, epoch, payload, payload_sha256, delivery FROM assignments"
        )

    def assignment(self, run: str) -> str:
        [(assignment,)] = self.rows(f"SELECT assignment_id FROM assignments WHERE run_id = '{run}'")
        return assignment

    def records(self) -> list[dict]:
        return WorkerRecords(self.directory / "state").assignments()


@contextlib.asynccontextmanager
async def node(point: str, *, kind: type[Node] = Node, engine: list[str] = processes.MODULE):
    """A registered node-a, welcomed by a controller child, with the kill point armed; `engine` is
    the program its launcher starts engines from."""
    with tempfile.TemporaryDirectory(prefix="lb-") as short:  # a socket path is short
        directory = Path(short)
        identity = worker_start.init_installation(str(directory / "state"), str(directory / "runs"))
        journalled.init_catalogue(str(directory / "catalogue.db"))
        os.mkfifo(directory / fake.RELEASE_FIFO)
        (directory / "config.json").write_bytes(codec.canonical_dumps({
            "socket": str(directory / "s"),
            "run_root": str(directory / "runs"),
            "engine_command": [*engine, "engine", short, "none"],
            "launch_timeout": 600,
        }))
        one = kind(directory, identity, point)
        try:
            port = await one.start_controller(point)
            await one.admin("register", node="node-a", identity=identity)
            async with FrameRelay(one.proxy, f"ws://{own_host()}:{port}", name="node-a") as relay:
                (directory / "worker.json").write_bytes(codec.canonical_dumps({
                    "node": "node-a",
                    "controller_url": relay.url,
                    "state_dir": str(directory / "state"),
                    "run_root": str(directory / "runs"),
                    "launcher_socket": str(directory / "s"),
                    # the worker's clock is `Quick`: a heartbeat a second, and a deadline past the whole test
                    "heartbeat_interval": 100,
                    "heartbeat_deadline": 6000,
                    "backoff_base": 1,
                    "backoff_ceiling": 4,
                    "retransmit_interval": 5,
                }))
                one.spawn("launcher", "none")
                one.start_worker(point)
                await one.welcomed()
                (directory / ARMED).touch()
                yield one, port
        finally:
            for writer in one.writers:
                writer.close()
            one.close()


async def shown_records(one: Node) -> list[dict]:
    """The worker's records, from one listing that shows any: a listing of the directory can miss a
    file that a live worker is replacing at that moment."""
    return await wait_for_event_async(lambda: one.records() or None, what="a listing that shows the record")


KILLS = [
    (BEFORE_COMMIT, False),
    (BEFORE_SEND, False),
    (BEFORE_RECORD, False),
    (BEFORE_RECORD, True),
    (BEFORE_ACCEPTED, False),
    (BEFORE_ACCEPTED, True),
    (BEFORE_ACCEPT_COMMIT, False),
    (AFTER_ACCEPT_COMMIT, False),
]


@pytest.mark.parametrize(
    ("point", "worker_too"), KILLS, ids=[point + ("-worker-too" if too else "") for point, too in KILLS]
)
async def test_a_controller_killed_at_an_assignment_boundary(point: str, worker_too: bool) -> None:
    async with node(point) as (one, port):
        await one.request("submit", run=FAULTED, payload=SCRIPTS[FAULTED], node="node-a")
        await one.at_barrier()
        if point in (BEFORE_ACCEPT_COMMIT, AFTER_ACCEPT_COMMIT):
            # the worker has sent `accepted` and goes on by itself: let its engine start first
            await one.at_hold(FAULTED)
        one.kill_controller()
        if worker_too:
            one.kill(one.worker)

        # what the kill left
        committed = one.assignments()
        queued = one.rows("SELECT jobs.run_id FROM queue JOIN jobs USING (job_id)")
        if point == BEFORE_COMMIT:
            assert committed == [] and one.rows("SELECT * FROM runs") == [] and queued == [(FAULTED,)]
            assert one.sent == [] and one.records() == [] and one.spawned(FAULTED) == 0
        else:
            [(assignment, run, job, epoch, payload, digest, delivery)] = committed
            assert (run, epoch, bytes(payload), digest) == (FAULTED, 1, PAYLOAD, hashlib.sha256(PAYLOAD).hexdigest())
            assert delivery == ("accepted" if point == AFTER_ACCEPT_COMMIT else "sent") and queued == []
        if point == BEFORE_SEND:
            assert one.sent == [] and one.records() == []
        if point in (BEFORE_COMMIT, BEFORE_SEND):
            assert one.asked(FAULTED) == 0
        if point == BEFORE_RECORD:
            assert [frame["type"] for frame in one.sent] == ["assignment"] and one.records() == []
        if point == BEFORE_ACCEPTED:
            assert [record["state"] for record in await shown_records(one)] == ["pending"] and one.answered == []
        before, asked = len(one.sent), one.asked(FAULTED)

        await one.start_controller("none", port)
        if point in (BEFORE_RECORD, BEFORE_ACCEPTED):
            if worker_too:
                assert [r["assignment"] for r in one.records()] == ([] if point == BEFORE_RECORD else [assignment])
                one.start_worker("none")
            else:
                one.release_barrier()

        # the frame the restarted controller gives: the committed assignment, or the first one
        await wait_for_event_async(lambda: len(one.sent) > before or None, what="the assignment's redelivery")
        redelivered = one.sent[before]
        if point == BEFORE_COMMIT:
            [(assignment, run, job, epoch, payload, digest, _)] = one.assignments()
            assert redelivered["type"] == "assignment" and bytes(payload) == PAYLOAD
        else:
            assert redelivered["type"] == "resend"
        assert {name: redelivered[name] for name in ("assignment", "run", "job", "epoch", "payload", "sha256")} == {
            "assignment": assignment, "run": FAULTED, "job": job, "epoch": 1,
            "payload": PAYLOAD.decode(), "sha256": digest,
        }

        # a grant of an already started assignment asks the launcher again, and starts nothing
        asks = asked + 1
        await wait_for_event_async(lambda: one.asked(FAULTED) >= asks or None, what="the start to be asked")
        await one.at_hold(FAULTED)
        await one.let_live()
        await one.finish(FAULTED)
        await wait_for_event_async(
            lambda: one.assignments()[0][-1] == "accepted" or None, what="the acceptance to be recorded"
        )
        assert [(row[0], row[1], row[3], bytes(row[4])) for row in one.assignments()] == [
            (assignment, FAULTED, 1, PAYLOAD)
        ]
        assert {frame["assignment"] for frame in one.sent} == {assignment}
        assert [record["assignment"] for record in await shown_records(one)] == [assignment]
        assert (one.spawned(FAULTED), len(one.oracle(FAULTED, "start")), len(one.oracle(FAULTED, "lock"))) == (1, 1, 1)
        assert one.rows("SELECT * FROM holds") == [] and one.rows("SELECT * FROM stop") == []


async def test_a_live_record_is_not_redelivered_to_a_restarted_controller() -> None:
    async with node(AFTER_ACCEPT_COMMIT) as (one, port):
        await one.request("submit", run=FAULTED, payload=SCRIPTS[FAULTED], node="node-a")
        await one.at_barrier()
        await one.at_hold(FAULTED)
        await one.let_live()
        one.kill_controller()
        before, welcomed, asked = len(one.sent), len(one.welcomes), one.asked(FAULTED)

        await one.start_controller("none", port)
        await wait_for_event_async(lambda: len(one.welcomes) > welcomed or None, what="the next welcome")
        # a resend would be queued ahead of the work submitted after the welcome
        await one.admin("submit", run=HEALTHY, payload=SCRIPTS[HEALTHY], node="node-a")
        await wait_for_event_async(lambda: len(one.sent) > before or None, what="the other assignment")
        assert [(frame["type"], frame["run"]) for frame in one.sent[before:]] == [("assignment", HEALTHY)]
        await one.at_hold(HEALTHY)

        assert one.asked(FAULTED) == asked
        assert (one.spawned(FAULTED), len(one.oracle(FAULTED, "start")), len(one.oracle(FAULTED, "lock"))) == (1, 1, 1)
        assert one.rows("SELECT * FROM holds") == [] and one.rows("SELECT * FROM stop") == []


def main(argv: list[str]) -> int:
    role, arguments = argv[0], argv[1:]
    return {"controller": controller_process, "worker": worker_process}[role](*arguments)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
