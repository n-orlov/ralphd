"""Catalogue-only commits across a controller killed with SIGKILL (PRD D.1 controller kills).

The controller is a real child process: this module run as a script, which is ``start.main`` over a
connection that stops for good on one side of its first ``COMMIT``. The test kills it there and reads
the file through a read-only observer connection.

The submission is the ``submit`` verb over the admin socket. No verb takes a job off the queue, so the
queue change is one transition of the child's own ledger, run on ``SIGUSR1``, doing to the queue what
a dispatch does: one queued job leaves it.

The event commit is that of an `events` frame the test sends on a link of its own, as node-a's worker
would: the catalogue is one with run-1 assigned to it and accepted.
"""

from __future__ import annotations

import asyncio
import functools
import os
import signal
import socket
import sqlite3
import sys

import pytest

from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.controller.ledger import Decision, Write
from ralphd.dist.protocol import codec, frames, transport
from ralphd.dist.store import catalogue as store
from ralphd.testing.distfake import children as fake
from ralphd.testing.distfake import manifests, opening
from tests.component.distributed import test_dist_admin as admin_tests
from tests.component.distributed.test_dist_admin import (
    AFTER_COMMIT,
    BEFORE_COMMIT,
    Child,
    Served,
    _configure,
)
from tests.event_wait import wait_bound, wait_for_event, wait_for_event_async
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

# the fixtures: a directory short enough for a socket path, and controller children killed on teardown
short = admin_tests.short
children = admin_tests.children

SELF = [sys.executable, "-m", "tests.component.distributed.test_dist_controller_kills"]
LEAVING = "run-1"


def observe(catalogue: str) -> dict:
    """The generation, the jobs and the queue in one snapshot of a read-only connection."""
    observer = sqlite3.connect(f"file:{catalogue}?mode=ro", uri=True, isolation_level=None)
    try:
        observer.execute("BEGIN")
        return {
            "generation": observer.execute("SELECT generation FROM catalogue_meta").fetchone()[0],
            "jobs": observer.execute("SELECT run_id, node FROM jobs ORDER BY run_id").fetchall(),
            "queue": observer.execute(
                "SELECT jobs.run_id, queue.node FROM queue JOIN jobs USING (job_id) ORDER BY queue.position"
            ).fetchall(),
        }
    finally:
        observer.close()


def killed_at(barrier: str, operation: str, directory, children, trigger) -> None:
    """Run a controller, have `trigger` cause its commit, and SIGKILL it at `barrier`."""
    config = _configure(directory)
    os.mkfifo(directory / fake.RELEASE_FIFO)
    trapped: Child = children(directory, [*SELF, str(directory), barrier, operation, str(config)])
    trigger(trapped)
    wait_for_event(
        lambda: (directory / fake.REACHED_FILE).exists() or trapped.process.poll() is not None or None,
        what=f"the {barrier} barrier",
    )
    assert trapped.process.poll() is None, trapped.log.read_text()
    trapped.kill()
    assert trapped.process.returncode == -signal.SIGKILL


@pytest.mark.parametrize("barrier", [BEFORE_COMMIT, AFTER_COMMIT])
def test_a_submission_commit_survives_a_controller_kill(barrier, short, children):
    catalogue = str(short / "catalogue.db")
    journalled.init_catalogue(catalogue)
    before = observe(catalogue)
    assert before["jobs"] == before["queue"] == []
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(wait_bound())

        def submit(_: Child) -> None:
            client.connect(str(short / "admin.sock"))
            client.sendall(socket_line.line({"verb": "submit", "run": "run-1", "node": "node-a", "payload": {}}) + b"\n")

        killed_at(barrier, "submit", short, children, submit)
        assert client.recv(1) == b""  # no reply: the operator cannot know what became of it

    expected = before if barrier == BEFORE_COMMIT else {
        "generation": before["generation"] + 1,
        "jobs": [("run-1", "node-a")],
        "queue": [("run-1", "node-a")],
    }
    assert observe(catalogue) == expected
    children(short)  # an ordinary start accepts what the kill left, and adds nothing to it
    assert observe(catalogue) == expected


@pytest.mark.parametrize("barrier", [BEFORE_COMMIT, AFTER_COMMIT])
def test_a_queue_change_commit_survives_a_controller_kill(barrier, short, children):
    seeded = Served(short)
    for run in (LEAVING, "run-2"):
        assert seeded.ask("submit", run=run, payload={}, node="node-a")["ok"]
    seeded.conn.close()
    before = observe(seeded.path)
    assert before["queue"] == [(LEAVING, "node-a"), ("run-2", "node-a")]

    killed_at(barrier, "dequeue", short, children, lambda child: child.process.send_signal(signal.SIGUSR1))

    expected = before if barrier == BEFORE_COMMIT else {
        **before,
        "generation": before["generation"] + 1,
        "queue": [("run-2", "node-a")],
    }
    assert observe(seeded.path) == expected
    children(short)
    assert observe(seeded.path) == expected


def history(catalogue: str) -> tuple[list, list]:
    """The committed events and cursors, as a read-only connection sees them."""
    observer = sqlite3.connect(f"file:{catalogue}?mode=ro", uri=True, isolation_level=None)
    try:
        observer.execute("BEGIN")
        return (
            observer.execute("SELECT run_id, epoch, seq, content FROM events").fetchall(),
            observer.execute("SELECT run_id, epoch, cursor FROM event_cursors").fetchall(),
        )
    finally:
        observer.close()


async def send_event(port: int, attempt: int):
    """node-a's hello, then run-1's first event on the welcomed link; the connection."""
    connection = await transport.dial(f"ws://127.0.0.1:{port}")
    entries = [manifests.assignment_entry(n) for n in (1, 2, 3)]
    await opening.say_hello(connection, manifests.hello(entries, attempt=attempt))
    welcome = codec.decode(await asyncio.wait_for(transport.recv_text(connection), wait_bound()))
    assert welcome["type"] == "welcome"
    message = frames.encode_frame(
        "events", link=welcome["link"], attempt=attempt, number=1, run="run-1", epoch=1, assignment="a-1",
        events=[{"seq": 1, "content": {"n": 1}}],
    )
    await transport.send_text(connection, message.decode())
    return connection


@pytest.mark.parametrize("barrier", [BEFORE_COMMIT, AFTER_COMMIT])
async def test_an_event_commit_survives_a_controller_kill(barrier, short, children):
    catalogue = str(short / "catalogue.db")
    (short / "catalogue.db").touch()
    store.create_catalogue(catalogue, manifests.CATALOGUE).close()
    conn = sqlite3.connect(catalogue, isolation_level=None)
    manifests.seed_catalogue(conn)
    conn.close()
    journalled.ensure(catalogue)
    journalled.catch_up(catalogue)
    config = _configure(short)
    os.mkfifo(short / fake.RELEASE_FIFO)
    trapped: Child = children(short, [*SELF, str(short), barrier, "event", str(config)])
    assert history(catalogue) == ([], [])

    connection = await send_event(trapped.port, 1)
    try:
        await wait_for_event_async(
            lambda: (short / fake.REACHED_FILE).exists() or trapped.process.poll() is not None or None,
            what=f"the {barrier} barrier",
        )
        assert trapped.process.poll() is None, trapped.log.read_text()
        trapped.kill()
        assert trapped.process.returncode == -signal.SIGKILL
    finally:
        transport.abort(connection)

    committed = ([("run-1", 1, 1, '{"n":1}')], [("run-1", 1, 1)])
    assert history(catalogue) == (([], []) if barrier == BEFORE_COMMIT else committed)

    # an ordinary start accepts what the kill left, and the event sent again is there once
    restarted: Child = children(short)
    connection = await send_event(restarted.port, 2)
    try:
        replies = []
        while not replies or replies[-1]["type"] != "event_ack":
            replies.append(codec.decode(await asyncio.wait_for(transport.recv_text(connection), wait_bound())))
        assert replies[-1]["position"] == 1
    finally:
        transport.abort(connection)
    assert history(catalogue) == committed


def _leave_queue(view) -> Decision:
    return Decision([Write("DELETE FROM queue WHERE job_id = (SELECT job_id FROM jobs WHERE run_id = ?)", (LEAVING,))])


def _trapped_controller(directory: str, barrier_name: str, operation: str, config: str) -> int:
    """A controller that stops for good at `barrier_name` of its first commit, or of its first event
    commit for the `event` operation."""
    barrier = fake.Barrier(directory, barrier_name)

    class Trapped(sqlite3.Connection):
        events = False  # whether the running transaction writes an event

        def execute(self, sql, *parameters):
            if sql.startswith("BEGIN"):
                self.events = False
            elif sql.startswith("INSERT INTO events"):
                self.events = True
            # the hello that precedes an event commits too, and is not the commit to stop at
            stopping = operation != "event" or self.events
            if journalled.at_decision(self, sql) and stopping:
                barrier.reach(BEFORE_COMMIT)
            if sql != "COMMIT" or not stopping:
                return super().execute(sql, *parameters)
            done = super().execute(sql, *parameters)
            barrier.reach(AFTER_COMMIT)
            return done

    async def serve(controller, loaded, ledger):
        if operation == "dequeue":
            asyncio.get_running_loop().add_signal_handler(signal.SIGUSR1, ledger.transition, _leave_queue)
        await start.serve_forever(controller, loaded, ledger)

    connect = functools.partial(sqlite3.connect, factory=Trapped, check_same_thread=False)
    journalled.say_decisions()
    return start.main([config], serve=serve, connect=connect)


if __name__ == "__main__":
    sys.exit(_trapped_controller(*sys.argv[1:]))
