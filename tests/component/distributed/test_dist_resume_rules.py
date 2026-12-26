"""What the admin `resume` verb refuses (PRD P.4 resume, D.3).

A resume needs the current epoch's committed ``failed`` or ``aborted`` verdict, the owner job and the
run's pinned node connected with its pinned installation, and neither a hold nor the stop. The
controller and the worker are the real ones on a hand-moved link (``test_dist_links.Wire``), and each
verdict is the one a fake engine's own exit brings. A refused resume commits nothing.

A resume the controller admitted is checked again by the worker (the renewal check), on each delivery
of the next epoch's assignment. Those cases run a real launcher on the worker's run root
(``test_dist_refusal_matrix_holds.Launching``), and the run's lock is taken by another process after the
controller sent the frame.
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import delivery, links
from ralphd.dist.protocol import codec, manifest, seam
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.session import Unacceptable
from tests.component.distributed.test_dist_links import Connection, Wire, assigned, decoded
from tests.component.distributed.test_dist_refusal_matrix_fixtures import deliveries  # noqa: F401  (autouse)
from tests.component.distributed.test_dist_refusal_matrix_holds import (  # noqa: F401  (fixtures too)
    HOLDS,
    Launching,
    Locks,
    asked_to_start,
    launcher_says,
    launching,
    locks,
    refuses_the_resume,
    resumed,
)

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
    request = socket_line.line({"verb": "resume", "run": run, **arguments})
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


def once_audited(before: tuple) -> tuple:
    """`committed` after one refused resume: its audit row is all the refusal commits."""
    generation, assignments = before
    return generation + 1, assignments


async def refused(wire: Wire, reason: str, status: int = 409, **arguments) -> None:
    before = committed(wire)
    assert await resume(wire, **arguments) == {"ok": False, "status": status, "reason": reason}
    assert committed(wire) == once_audited(before)
    assert wire.rows("SELECT action, outcome, reason FROM audit_log")[-1] == ("resume", "refused", reason)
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
    await refused(wire, "run_not_found", 404, run="run-unknown")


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
    assert committed(wire) == once_audited(before)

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


# ---- the renewal check ------------------------------------------------------------------------------

# the deliveries of a resumed assignment the worker checks
DELIVERIES = ("first_delivery", "after_a_cut", "to_a_restarted_worker")


async def resent(rig: Launching, frame: str, *, restarted: bool) -> str:
    """`frame` delivered and its link cut before anything was started, then the next link's welcome:
    its `resend`, not yet delivered. The same worker keeps the authority it had; a `restarted` one has
    none."""
    wire = rig.wire
    await wire.give_down(frame)
    wire.take_up()  # `accepted` goes with the link
    kept = wire.session.launches
    if restarted:
        wire.records = WorkerRecords(wire.records.state_dir)
    await wire.connect()
    if not restarted:
        wire.session.launches = kept
    welcome, resend = wire.take_down()
    await wire.give_down(welcome)
    for message in wire.take_up():
        wire.give_up(message)
    assert decoded(resend)["type"] == "resend" and wire.rows(HOLDS) == []
    return resend


async def lock_taken_after_send(rig: Launching, held: Locks, delivery: str) -> None:
    """A resumed run whose lock another process takes once the frame of `delivery` is sent: the worker
    grants nothing, asks for no start and reports the run `stale_epoch_live`."""
    wire = rig.wire
    second, frame = await resumed(rig)
    if delivery != "first_delivery":
        frame = await resent(rig, frame, restarted=delivery == "to_a_restarted_worker")

    held.foreign("run-1")
    await refuses_the_resume(rig, second, frame, "lock", accepted=delivery != "first_delivery")

    record = wire.records.assignment(second)
    assert record is None if delivery == "first_delivery" else record["state"] == "pending"


@pytest.mark.parametrize("delivery", DELIVERIES)
async def test_resume_refused_when_lock_taken_after_send(wire, launching, locks, delivery: str) -> None:
    await lock_taken_after_send(launching, locks, delivery)


async def test_a_refusal_lost_with_its_link_is_said_again_by_the_next_hello(wire, launching, locks) -> None:
    second, frame = await resumed(launching)
    locks.foreign("run-1")
    await wire.give_down(frame)
    wire.take_up()  # the report goes with the link
    assert wire.rows(HOLDS) == []

    await wire.connect()

    # the holder the scan now sees beside the settled record may hold the run besides
    assert ("run-1", "stale_epoch_live") in wire.rows(HOLDS)
    # the welcome, and an ack of what each logged entry proved: nothing that hands out work
    assert {decoded(message)["type"] for message in wire.take_down()} == {"welcome", "evidence_ack"}


async def test_a_launcher_that_cannot_be_read_ends_the_link_and_gives_nothing(wire, launching) -> None:
    second, frame = await resumed(launching)

    async def gone(run: str, assignment: str) -> dict:
        raise OSError("the launcher is gone")

    wire.session.read_launcher = gone
    started = asked_to_start(wire)

    with pytest.raises(Unacceptable, match="cannot be checked"):
        await wire.give_down(frame)

    assert wire.take_up() == [] and wire.records.assignment(second) is None
    assert await wire.session.launches.start_pending() and started == []
    assert wire.records.evidence() == [] and wire.rows(HOLDS) == []


async def test_a_refusal_of_an_assignment_the_catalogue_lacks_stops_the_controller(wire) -> None:
    await settled(wire)
    body = {"run": "run-1", "epoch": 2, "assignment": "as-9", "case": "lock"}
    await wire.records.log_evidence(manifest.PREDECESSOR_KIND, body)

    admission, _ = links.accept_hello(wire.controller, wire.ledger, await wire.hello(), Connection())

    assert admission.outcome == "stopped"
    assert wire.rows("SELECT cause FROM stop") == [("unknown_assignment",)]


async def about_a_running_engine(rig: Launching) -> tuple[str, list[str]]:
    """The second epoch's engine running while its record is still `pending` and its `accepted` was
    lost: its assignment id, and the next link's frames, not yet delivered."""
    wire = rig.wire
    second, frame = await resumed(rig)
    await wire.give_down(frame)
    wire.take_up()
    await rig.ask_to_start()
    assert rig.node.spawned[-1].engine.start()
    await wire.connect()
    down = wire.take_down()
    assert [decoded(message)["type"] for message in down] == ["welcome", "resend"]
    return second, down


async def raises(run: str, assignment: str) -> dict:
    raise OSError("the reply is lost")


async def another_lock(run: str, assignment: str) -> dict:
    return launcher_says("none", "unidentified", assignment)


@pytest.mark.parametrize("predecessor", ["readable", "lost_reply", "contradicting_reply"])
async def test_a_resend_about_a_running_engine_is_not_checked(wire, launching, predecessor: str) -> None:
    second, (welcome, resend) = await about_a_running_engine(launching)
    await wire.give_down(welcome)  # which reports the first epoch's `finished`, and reads it for that
    started, asked, read = asked_to_start(wire), [], wire.session.read_launcher
    of_the_first = {"readable": read, "lost_reply": raises, "contradicting_reply": another_lock}[predecessor]

    async def reading(run: str, assignment: str) -> dict:
        asked.append(assignment)
        return await (read if assignment == second else of_the_first)(run, assignment)

    wire.session.read_launcher = reading

    await wire.give_down(resend)

    assert set(asked) == {second}  # the predecessor is not asked after
    assert "accepted" in [decoded(message)["type"] for message in wire.up]
    assert await wire.session.launches.start_pending() and started == []  # nothing is granted either
    await wire.pump()
    assert wire.rows(HOLDS) == [] and wire.records.evidence() == []
    assert wire.records.assignment(second)["state"] == "pending" and len(launching.node.spawned) == 2


async def test_a_start_taken_while_the_predecessor_is_checked_holds_nothing(wire, launching) -> None:
    second, frame = await resumed(launching)
    resend = await resent(launching, frame, restarted=False)
    about = {"run": "run-1", "assignment": second, "epoch": 2}
    payload = wire.records.assignment(second)["payload"]
    read = wire.session.read_launcher

    async def reading(run: str, assignment: str) -> dict:
        if assignment != second and len(launching.node.spawned) == 1:  # asked for before the link was cut
            await launching.request({"verb": "start", **about, "payload": payload})
            assert launching.node.spawned[-1].engine.start()
        return await read(run, assignment)

    wire.session.read_launcher = reading

    await wire.give_down(resend)

    assert len(launching.node.spawned) == 2 and "accepted" in [decoded(one)["type"] for one in wire.up]
    await wire.pump()
    assert wire.rows(HOLDS) == [] and wire.records.evidence() == []
