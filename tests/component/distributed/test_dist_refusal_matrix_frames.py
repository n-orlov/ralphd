"""D.3's refusal matrix, the rows about what a frame or its absence may cause (PRD D.3 rows 34, 35 and
38).

The controller is the real link handling on a real catalogue behind a loopback websocket (the harness
of ``test_dist_worker_start``), and time is the fake clock. For row 38 the worker is the real start
sequence on real records with the real launcher on a socket; row 34's reports, which a healthy worker
does not make, are written by the test. Row 35's outage is made on a hand-moved link
(``test_dist_links.Wire``).
"""

from __future__ import annotations

import asyncio
import os

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from websockets.exceptions import ConnectionClosed

from ralphd.dist.controller import admin_server, delivery
from ralphd.dist.controller.ledger import Decision
from ralphd.dist.controller.stop_holds import HoldCause, StopCause, hold_writes, stop_writes
from ralphd.dist.launcher.launcher import state_path
from ralphd.dist.protocol import codec, frames, seam, transport
from ralphd.testing.distfake import manifests
from tests.component.distributed.test_dist_completion import restart_controller
from tests.component.distributed.test_dist_links import Wire, assigned
from tests.component.distributed.test_dist_worker_start import Admitting, node  # noqa: F401  (a fixture)
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component


@pytest.fixture
def controller(tmp_path, monkeypatch):
    one = Admitting(tmp_path, monkeypatch)
    yield one
    one.conn.close()


def starts(node) -> list[str]:  # noqa: F811
    return [request["assignment"] for request in node.asked if request["verb"] == "start"]


def passed_over() -> int:
    """How many times a restarted worker has come to a ``pending`` record it has no authority for."""
    return seam.hits().get("no_start_without_frame", 0)


def hold(controller, *runs: str) -> None:
    causes = [HoldCause(run, "launch_ambiguous", {}) for run in runs]
    controller.ledger.transition(lambda view: Decision(hold_writes(view, causes)[0]))


async def run_held(node, controller) -> None:  # noqa: F811
    # run-3 is not held: its start, handed out after the others would have been, shows they were not
    hold(controller, "run-1", "run-2")
    async with controller.listening() as url, node.running(url):
        await wait_for_event_async(lambda: starts(node) or None, what="the healthy run's start")
    assert starts(node) == ["a-3"]


async def controller_stopped(node, controller) -> None:  # noqa: F811
    stop = [StopCause("gen_ahead", {})]
    controller.ledger.transition(lambda view: Decision(stop_writes(view, stop)))
    async with controller.listening() as url, node.running(url):
        await node.backoff()
    assert [(one.outcome, one.reason) for one in controller.admissions] == [("refused", "stopped")]
    assert starts(node) == []


async def node_withdrawn(node, controller) -> None:  # noqa: F811
    watermarks = node.state / "watermarks"
    watermarks.mkdir()
    (watermarks / "no-record").write_bytes(b"")  # the scan fails: its hello is a header only
    async with controller.listening() as url, node.running(url):
        await node.backoff()
    assert [(one.outcome, one.reason) for one in controller.admissions] == [("withdrawn", "failed_scan")]
    assert not controller.eligible() and starts(node) == []


async def before_reconciliation(node, controller) -> None:  # noqa: F811
    heard: list[str] = []

    async def take_the_hello(connection) -> None:
        """A controller that has the manifest and has not answered it."""
        heard.append(await connection.recv())
        await connection.wait_closed()

    async with transport.listen(take_the_hello, "127.0.0.1", 0) as server:
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        async with node.running(url):
            await wait_for_event_async(lambda: heard or None, what="the hello")
            assert starts(node) == []
        for connection in list(server.connections):
            transport.abort(connection)


@pytest.mark.parametrize(
    "situation",
    [run_held, controller_stopped, node_withdrawn, before_reconciliation],
    ids=lambda situation: situation.__name__,
)
async def test_pending_record_needs_fresh_authority(node, controller, situation) -> None:  # noqa: F811
    """A restarted worker's three ``pending`` records: none is started on its record alone."""
    await node.take_assignments()

    async with node.launching(), asyncio.timeout(wait_bound()):
        await situation(node, controller)

    assert passed_over() >= 2, "the records were never looked at"
    held_back = ["a-1", "a-2"] if situation is run_held else ["a-1", "a-2", "a-3"]
    assert [a for a in held_back if os.path.exists(state_path(node.run_root, a))] == []
    assert {r["assignment"]: r["state"] for r in node.records.assignments()} == {
        f"a-{n}": "pending" for n in (1, 2, 3)
    }


# ---- row 34: a report with no authority -----------------------------------------------------------

# the genuine installation's manifest, its three engines running
HEALTHY = [manifests.assignment_entry(n) for n in (1, 2, 3)]
# what a run is: nothing of it moves for a report with no authority
RUN_TABLES = (
    "jobs", "queue", "runs", "assignments", "events", "event_cursors", "advertised_seqs",
    "completion_pending", "verdicts",
    "command_bindings", "holds", "stop",
)
# hellos that would hold all three runs if their empty manifest were applied
WITHDRAWN_HELLOS = {
    "failed_scan": ({"scan": "failed"}, "failed_scan"),
    "bad_digest": ({"digest": "0" * 64}, "bad_digest"),
    "launcher_mismatch": ({"scan": "launcher_mismatch"}, "launcher_mismatch"),
}


def run_state(controller) -> list:
    return controller.ledger.read(
        lambda view: [view.rows(f"SELECT * FROM {name} ORDER BY rowid") for name in RUN_TABLES]
    )


async def received(connection) -> frames.Frame:
    return frames.decode_frame(await transport.recv_text(connection), sender=frames.CONTROLLER)


async def closed_with(connection) -> str:
    """The reason the connection is closed with, past what it was still to receive."""
    try:
        while True:
            await connection.recv()
    except ConnectionClosed as closed:
        return "" if closed.rcvd is None else closed.rcvd.reason


async def welcomed(connection, controller, *, attempt: int) -> frames.Frame:
    await transport.send_text(connection, manifests.hello(HEALTHY, attempt=attempt))
    welcome = await received(connection)
    assert (welcome.type, welcome.attempt) == ("welcome", attempt)
    await controller.welcomed()
    # the seeded bindings are unanswered, so each welcome delivers them
    delivered = [await received(connection) for _ in ("c-1", "c-2")]
    assert [(frame.type, frame["command"]) for frame in delivered] == [("command", "c-1"), ("command", "c-2")]
    return welcome


async def withdrawn_hello(controller, url: str, link, welcome: frames.Frame, name: str) -> None:
    """A newer hello supersedes the live link, its attempt counts, and its own link ends."""
    fields, reason = WITHDRAWN_HELLOS[name]
    async with transport.dial(url) as newer:
        await transport.send_text(newer, manifests.hello(attempt=2, **fields))
        assert await closed_with(newer) == ""  # cut: no welcome and no refusal reason
    last = controller.admissions[-1]
    assert (last.outcome, last.reason, last.welcome) == ("withdrawn", reason, None)


async def unequal_frame(controller, url: str, link, welcome: frames.Frame, name: str) -> None:
    """Other bytes under an applied number: they would commit an event, and they end the link."""
    of_run_1 = {"run": "run-1", "epoch": 1, "assignment": "a-1", "number": 1}
    header = {"link": welcome.link, "attempt": welcome.attempt}
    await transport.send_text(link, frames.encode_frame("accepted", **header, **of_run_1).decode())
    ack = await received(link)
    assert (ack.type, ack["dispositions"]) == ("link_ack", [{"number": 1, "disposition": "applied"}])
    events = [{"seq": 1, "content": {}}]
    await transport.send_text(link, frames.encode_frame("events", **header, **of_run_1, events=events).decode())


@pytest.mark.parametrize("name", [*WITHDRAWN_HELLOS, "unequal_frame"])
async def test_non_authoritative_report_withdraws_eligibility(controller, tmp_path, name: str) -> None:
    report = unequal_frame if name == "unequal_frame" else withdrawn_hello
    admin = admin_server.Admin(controller.controller, controller.ledger, catalogue=str(tmp_path / "catalogue.db"))
    async with controller.listening() as url, asyncio.timeout(wait_bound()):
        async with transport.dial(url) as link:
            welcome = await welcomed(link, controller, attempt=1)
            before = run_state(controller)

            await report(controller, url, link, welcome, name)

            assert await closed_with(link) == ""
            await wait_for_event_async(lambda: not controller.controller.links or None, what="no link")
        assert not controller.eligible() and run_state(controller) == before
        attempts = controller.ledger.read(lambda view: view.rows("SELECT * FROM connection_attempts"))
        assert attempts == [("inst-a", 1 if name == "unequal_frame" else 2)]

        # until an accepted hello the node takes no work
        job = {"verb": "submit", "run": "run-9", "payload": {"events": 1}, "node": "node-a"}
        reply = await admin.handle(codec.canonical_dumps(job))
        assert reply["ok"], reply
        queued = "SELECT run_id FROM jobs JOIN queue USING (job_id)"
        assert controller.ledger.read(lambda view: view.rows(queued)) == [("run-9",)]

        async with transport.dial(url) as link:
            await welcomed(link, controller, attempt=3)
            assignment = await received(link)
            assert (assignment.type, assignment["run"]) == ("assignment", "run-9")


# ---- row 35: silence is no verdict ----------------------------------------------------------------

# a month of the controller's clock: no deadline of the package is near it
LONG_OUTAGE = 30 * 24 * 3600


@pytest.fixture
def wire(tmp_path):
    seam.reset_hits()
    one = Wire(tmp_path)
    one.reads_launcher = True
    yield one
    one.close()


async def test_long_outage_never_authorizes_replacement(wire) -> None:
    await assigned(wire, "run-1")
    wire.engine("run-1", 2, emitted=1)
    await wire.ingest()
    await wire.pump()
    delivery.end_link(
        wire.controller, wire.ledger, "node-a", wire.controller.links["node-a"].link, "heartbeat_timeout"
    )
    wire.controller.clock.advance(LONG_OUTAGE)
    restart_controller(wire)
    wire.controller.clock.advance(LONG_OUTAGE)
    admin = admin_server.Admin(
        wire.controller, wire.ledger, catalogue=str(wire.run_root.parent / "catalogue.db")
    )
    before = run_state(wire)

    reply = await admin.handle(codec.canonical_dumps({"verb": "resume", "run": "run-1"}))

    assert reply == {"ok": False, "status": 409, "reason": "not_settled"}
    assert run_state(wire) == before
    assert seam.hits()["resume_needs_verdict"] > 0

    # the worker returns, and the run it kept running goes on to its own verdict
    wire.emit("run-1", 1)
    await wire.connect()
    await wire.pump()
    wire.end("run-1")
    await wire.ingest()
    await wire.pump()

    assert wire.committed() == [1, 2]
    assert wire.rows("SELECT epoch, outcome FROM verdicts") == [(1, "succeeded")]
    assert wire.rows("SELECT epoch, node FROM assignments") == [(1, "node-a")]
    assert wire.rows("SELECT * FROM holds") == [] and wire.rows("SELECT * FROM stop") == []
