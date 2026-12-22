"""D.3's refusal matrix, the rows about what a frame may cause (PRD D.3 row 38).

The worker is the real start sequence on real records with the real launcher on a socket, and the
controller the real link handling on a real catalogue behind a loopback websocket (the harness of
``test_dist_worker_start``). Time is the fake clock.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller.ledger import Decision
from ralphd.dist.controller.stop_holds import HoldCause, StopCause, hold_writes, stop_writes
from ralphd.dist.launcher.launcher import state_path
from ralphd.dist.protocol import seam, transport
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
