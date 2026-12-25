"""F.2's guards outside the table for J1 to J4: each scenario passes on the real code and reaches its
guard at its nominated transition (``ralphd.testing.distfake.nominated``).
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import assignments, links
from ralphd.dist.protocol import codec, engine_records, seam
from ralphd.dist.protocol.durable import read_record, write_record
from ralphd.testing.distfake import nominated
from ralphd.testing.distfake import tap as tapped
from ralphd.testing.distfake.engine import read_counter
from ralphd.testing.distfake.oracles import NEGATIVE, j2_one_stream
from tests.component.distributed.test_dist_assignment import answer, drive, make_engine, send
from tests.component.distributed.test_dist_commands_worker import Aborting, Commanded, terminated
from tests.component.distributed.test_dist_dispatch import Controlling, reported
from tests.component.distributed.test_dist_links import Wire
from tests.component.distributed.test_dist_resume_rules import ASSIGNMENTS, resume, running
from tests.component.distributed.test_distfake_tap import (
    SCRIPT,
    Cluster,
    judged,
    run_live,
    run_to_its_verdict,
    violated,
)

pytestmark = pytest.mark.component


@pytest.fixture
def controlling(tmp_path):
    one = Controlling(tmp_path)
    yield one
    one.conn.close()


@pytest.fixture
def wire(tmp_path):
    seam.reset_hits()
    one = Wire(tmp_path)
    yield one
    one.close()


@pytest.fixture
def cluster(tmp_path):
    one = Cluster(tmp_path)
    yield one
    one.close()


# ---- J1: no launch authority once a contradiction commits ------------------------------------------


@pytest.mark.parametrize("variant", ["held_run_reported_pending"])
async def test_guard_resend_only_if_assignable(controlling, variant: str) -> None:
    """J1: the welcome of a manifest that lists a held run's assignment `pending`."""
    controlling.welcome("node-a")
    await controlling.submit("run-1")
    controlling.sent()
    controlling.hold("run-1")
    manifest = reported(controlling, ("run-1", "pending"))

    with nominated.transition():
        for chosen in controlling.ledger.read(lambda view: assignments.resends_for(view, manifest)):
            assignments.hand_out(controlling.controller, controlling.ledger, "node-a", chosen, assignments.RESEND)

    assert controlling.sent() == [], "J1: launch authority was sent for the assignment of a held run"


@pytest.mark.parametrize("variant", ["held_before_the_send"])
async def test_guard_send_revalidates(controlling, variant: str) -> None:
    """J1: the hold commits between the dispatch's choice and the frame's queueing."""
    controlling.welcome("node-a")
    await controlling.submit("run-1")
    controlling.sent()
    assignment = controlling.assignment("run-1")
    controlling.hold("run-1")

    with nominated.transition():
        assignments.hand_out(controlling.controller, controlling.ledger, "node-a", assignment, assignments.ASSIGNMENT)

    assert controlling.sent() == [], "J1: launch authority was sent after its run was held"


# ---- J2: one stream --------------------------------------------------------------------------------


@pytest.mark.parametrize("variant", ["unequal_repeat"])
async def test_guard_link_order(cluster, variant: str) -> None:
    """J2: the number of event 1's frame, applied, comes again with other bytes: a second event, with
    content the engine never wrote. The engine's own event 2 is durable and not yet sent."""
    assignment = await run_live(cluster, {**SCRIPT, "events": 2, "hold_at": 2})
    engine = cluster.engines[assignment]
    assert engine.step()
    await cluster.ingest()
    assert engine.step()
    [applied] = [one["frame"] for one in cluster.tap.records if one["event"] == "delivery" and one["type"] == "events"]
    [event] = applied["events"]
    unequal = {**applied, "events": [{"seq": 2, "content": {**event["content"], "n": 9}}]}
    message = codec.canonical_dumps(unequal).decode()
    cluster.tap.delivered(tapped.CONTROLLER, message, injected=True)

    with nominated.transition():
        kept = links.receive(cluster.controller, cluster.ledger, "node-a", "inst-a", message)

    durable, _ = judged(cluster)
    assert j2_one_stream(durable) == [], "J2: the committed history is no longer a prefix of the engine's events"
    assert not kept and [seq for seq, _ in durable.catalogue.events["run-1", 1]] == [1]
    assert durable.catalogue.holds == {}


@pytest.mark.parametrize("variant", ["broken_chain"])
async def test_guard_prefix_verified_before_send(cluster, variant: str) -> None:
    """J2: the mark's chain no longer verifies the first line of the source."""
    assignment = await run_live(cluster, {**SCRIPT, "events": 2, "hold_at": 2})
    assert cluster.engines[assignment].step()
    path = engine_records.mark_path(cluster.run_root / "run-1", 1)
    mark = read_record(path, engine_records.MARK_FIELDS)
    write_record(path, {**mark, "chain": engine_records.EMPTY_CHAIN})

    with nominated.transition():
        await cluster.ingest()

    durable, _ = judged(cluster)
    assert j2_one_stream(durable) == [], "J2: an event was committed under a mark that does not verify it"
    assert durable.catalogue.holds == {"run-1": ("history_unavailable",)}


# ---- J3: commands once -----------------------------------------------------------------------------


@pytest.mark.parametrize("variant", ["applied_before_a_restart"])
async def test_guard_unfinished_is_final(tmp_path, variant: str) -> None:
    """J3: the engine applies a command and ends before the worker reads its reply; the worker restarts
    over the `begin` with no `done` and the command is delivered again."""
    worker = Commanded(tmp_path)
    try:
        await worker.connect()
        await worker.take("live")
        engine = worker.spawn()
        await worker.deliver()
        engine.step()
        worker.kill()
        assert (read_counter(worker.run_dir), worker.log(), worker.answers()) == (1, "begin", [])

        with nominated.transition():
            await worker.restart()
            await worker.deliver()
            await worker.run(engine=False)

        assert [one for one in worker.answers() if one[1] in NEGATIVE] == [], (
            "J3: a command the engine applied was answered as one that never was"
        )
        assert (worker.answers(), worker.log()) == ([("c-1", "indeterminate", None)], "unfinished")
    finally:
        worker.commands.close()
        worker.session.close()
        if worker.engine is not None:
            worker.engine.kill()


@pytest.mark.parametrize("variant", ["second_abort"])
async def test_guard_abort_effect_per_id(tmp_path, variant: str) -> None:
    """J3: a second abort id reaches the launcher while the engine the first signalled still runs."""
    aborting = Aborting(tmp_path)
    try:
        await aborting.connect()
        await aborting.take("live")
        _, child = aborting.node.live()
        await aborting.abort("c-1")

        with nominated.transition():
            await aborting.abort("c-2")

        assert (aborting.effect("c-1"), aborting.effect("c-2")) == ("signalled", "none"), (
            "J3: a second abort id acted on the engine the first one had signalled"
        )
        terminated(child)
        await aborting.run()
    finally:
        aborting.commands.close()
        aborting.session.close()
        aborting.node.close()


@pytest.mark.parametrize("variant", ["older_epoch"])
def test_guard_epoch_check(tmp_path, variant: str) -> None:
    """J3: an engine of epoch 2 finds a command of epoch 1 in its inbox."""
    engine = make_engine(tmp_path, epoch=2, assignment="a-2")
    drive(engine)

    with nominated.transition():
        send(tmp_path, "c-old", assignment="a-2", epoch=1, inbox=2)
        drive(engine)

    assert (answer(tmp_path, "c-old", epoch=2), read_counter(tmp_path)) == (("refused", "other_epoch"), 0), (
        "J3: an engine applied a command of another epoch"
    )


@pytest.mark.parametrize("variant", ["command_before_the_binding"])
async def test_guard_welcome_binding(cluster, variant: str) -> None:
    """J3: a whole run with one command, its worker taking the controller's welcome."""
    pump = cluster.pump

    async def first_delivery(*args, **options):
        cluster.pump = pump  # the first frames carried are the hello and its welcome, where a worker binds
        with nominated.transition():
            return await pump(*args, **options)

    cluster.pump = first_delivery
    await run_to_its_verdict(cluster)

    durable, found = judged(cluster)
    assert violated(found) == set(), "J3: a command was admitted by a worker bound to no catalogue"
    assert durable.catalogue.verdicts["run-1", 1]["outcome"] == "succeeded"


# ---- J4: epochs ------------------------------------------------------------------------------------


@pytest.mark.parametrize("variant", ["running_run"])
async def test_guard_resume_needs_verdict(wire, variant: str) -> None:
    """J4: a run is resumed while its assignment runs, with no verdict."""
    wire.reads_launcher = True
    await running(wire)

    with nominated.transition():
        await resume(wire)

    assert [row[0] for row in wire.rows(ASSIGNMENTS)] == [1], (
        "J4: a later epoch was issued with no verdict of its predecessor"
    )
