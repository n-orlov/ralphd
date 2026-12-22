"""What the admin `resume` verb refuses (PRD P.4 resume, D.3).

A resume needs the current epoch's committed ``failed`` or ``aborted`` verdict, the owner job and the
run's pinned node connected with its pinned installation, and neither a hold nor the stop. The
controller and the worker are the real ones on a hand-moved link (``test_dist_links.Wire``), and each
verdict is the one a fake engine's own exit brings. A refused resume commits nothing.
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import delivery
from ralphd.dist.protocol import codec, seam
from tests.component.distributed.test_dist_links import Wire, assigned

pytestmark = pytest.mark.component

VERDICTS = "SELECT epoch, outcome FROM verdicts ORDER BY epoch"
ASSIGNMENTS = "SELECT epoch, node, installation, job_id, payload, delivery FROM assignments ORDER BY epoch"


@pytest.fixture
def wire(tmp_path):
    seam.reset_hits()
    one = Wire(tmp_path)
    one.reads_launcher = True
    yield one
    one.close()


async def resume(wire: Wire, run: str = "run-1", **arguments) -> dict:
    request = codec.canonical_dumps({"verb": "resume", "run": run, **arguments})
    return await wire.controlling.admin.handle(request)


async def running(wire: Wire) -> None:
    """run-1 assigned, its engine holding after its one event, all of it delivered."""
    await assigned(wire, "run-1")
    wire.engine("run-1", 1, outcome="succeeded")
    await wire.ingest()
    await wire.pump()


async def settled(wire: Wire, outcome: str = "failed") -> None:
    """run-1's first epoch ran and has its committed verdict."""
    await assigned(wire, "run-1")
    wire.engine("run-1", 1, outcome=outcome)
    await wire.ingest()
    await wire.pump()
    wire.end("run-1")
    await wire.ingest()
    await wire.pump()
    assert wire.rows(VERDICTS) == [(1, outcome)]


def committed(wire: Wire) -> tuple:
    """What a resume would change: the ledger's generation and the assignments."""
    return wire.ledger.read(lambda view: (view.generation, view.rows(ASSIGNMENTS)))


async def refused(wire: Wire, reason: str, status: int = 409, **arguments) -> None:
    before = committed(wire)
    assert await resume(wire, **arguments) == {"ok": False, "status": status, "reason": reason}
    assert committed(wire) == before
    assert wire.take_down() == []


async def test_a_settled_failed_run_is_resumed_on_the_same_node_with_the_same_payload(wire) -> None:
    """The one run every refusal below starts from can be resumed."""
    await settled(wire)
    [(epoch, node, installation, job, payload, _)] = wire.rows(ASSIGNMENTS)

    reply = await resume(wire)

    assert (reply["ok"], reply["run"], reply["epoch"]) == (True, "run-1", 2)
    assert wire.rows(ASSIGNMENTS)[1] == (2, node, installation, job, payload, "sent")
    assert [(one["type"], one["epoch"], one["assignment"]) for one in map(codec.decode, wire.take_down())] == [
        ("assignment", 2, reply["assignment"])
    ]


async def test_a_corrected_payload_is_the_new_epochs_and_the_old_one_stays(wire) -> None:
    await settled(wire)
    first = wire.rows(ASSIGNMENTS)[0]

    assert (await resume(wire, payload={"events": 2}))["ok"]

    old, new = wire.rows(ASSIGNMENTS)
    assert old == first and bytes(new[4]) == codec.canonical_dumps({"events": 2})
    [frame] = map(codec.decode, wire.take_down())
    assert frame["payload"].encode() == bytes(new[4])


@pytest.mark.parametrize("payload", [None, "{}", 1, []])
async def test_a_payload_that_is_not_an_object_is_a_bad_request(wire, payload) -> None:
    await settled(wire)

    await refused(wire, "bad_request", 400, payload=payload)


async def test_resume_not_settled(wire) -> None:
    await running(wire)

    await refused(wire, "not_settled")
    assert seam.hits()["resume_needs_verdict"] > 0
    await refused(wire, "not_settled", run="run-unknown")


async def test_resume_succeeded(wire) -> None:
    await settled(wire, "succeeded")

    await refused(wire, "succeeded")
    assert seam.hits()["resume_needs_verdict"] > 0


@pytest.mark.parametrize("link", ["none", "not_welcomed"])
async def test_resume_node_absent(wire, link: str) -> None:
    await settled(wire)
    held = wire.controller.links["node-a"]
    if link == "none":
        delivery.end_link(wire.controller, wire.ledger, "node-a", held.link, "closed")
    else:
        held.eligible = False

    before = committed(wire)
    assert await resume(wire) == {"ok": False, "status": 503, "reason": "node_absent"}
    assert committed(wire) == before

    await wire.connect()  # the node's return is all that was missing
    await wire.pump()
    assert (await resume(wire))["epoch"] == 2


async def test_resume_held(wire) -> None:
    await settled(wire)
    wire.controlling.hold("run-1")

    await refused(wire, "held")


async def test_resume_stopped(wire) -> None:
    await settled(wire)
    wire.controlling.hold("run-1")
    wire.controlling.stop()

    await refused(wire, "stopped", 503)  # the stop before the hold


@pytest.mark.parametrize("planted", ["owner", "second_job"])
async def test_resume_of_another_jobs_run_is_refused(wire, planted: str) -> None:
    await settled(wire)
    wire.controlling.write("INSERT INTO jobs VALUES ('job-x', x'7b7d', 'sha', NULL, 'run-1', 1)")
    if planted == "owner":
        wire.controlling.write("UPDATE runs SET owner_job = 'job-x' WHERE run_id = 'run-1'")

    await refused(wire, "run_owned")
    assert seam.hits()["owner_check"] > 0
    with seam.disabled("owner_check"):
        assert (await resume(wire))["ok"]
