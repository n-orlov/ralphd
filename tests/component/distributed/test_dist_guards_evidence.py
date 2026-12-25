"""F.2 rows of what a report says of a run's lock and records: each scenario passes on the real code
and reaches its guard.

The real controller and the real worker run on one hand-moved link
(``tests.component.distributed.test_dist_links.Wire``), the worker reading each lock from a real
launcher, and every holder of one another process; where the launcher's state is the point, that real
launcher answers the worker too and its engines are fake ones behind stand-in processes. Every
scenario ends with the catalogue passing the
start-up consistency check.

The rows of ownership run two such workers, node-a's and node-b's, on the one controller, each
installation healthy with a run of its own.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import links
from ralphd.dist.launcher.launcher import state_path
from ralphd.dist.protocol import codec, seam
from ralphd.dist.protocol.manifest import OBSERVATION_KIND
from ralphd.dist.store import consistency
from ralphd.dist.worker.records import WorkerRecords
from ralphd.testing.distfake import manifests
from tests.component.distributed.test_dist_links import (
    ANSWERS,
    Answering,
    Connection,
    Wire,
    changed,
    decoded,
)
from tests.component.distributed.test_dist_refusal_matrix_holds import (
    HOLDS,
    PENDING,
    STOP,
    VERDICTS,
    Launching,
    Locks,
    admit,
    assignment_of,
    completed,
    pending_record_lost,
    record_finished,
    redigested,
    running_record_lost,
    settled_record_lost,
)
from tests.component.distributed.test_dist_refusal_matrix_stop import orphan_of_an_unbound_id
from tests.component.distributed.test_dist_two_installations import (
    assigned_to_each,
    installations,
    positions,
    running_on_each,
)

pytestmark = pytest.mark.component


@pytest.fixture
def wire(tmp_path):
    seam.reset_hits()
    one = Wire(tmp_path)
    yield one
    one.close()
    assert consistency.classify_with_consistency(tmp_path / "catalogue.db").ok


@pytest.fixture
def answering(tmp_path):
    seam.reset_hits()
    one = Answering(tmp_path)
    yield one
    one.close()
    assert consistency.classify_with_consistency(tmp_path / "catalogue.db").ok


@pytest.fixture
def locks(wire):
    one = Locks(wire)
    yield one
    one.close()


@pytest.fixture
def launching(wire):
    one = Launching(wire)
    yield one
    one.close()


@pytest.mark.parametrize("variant", ["wrong_outcome_and_intruder"])
async def test_guard_every_entry_cause(wire, locks, variant: str) -> None:
    """J5: a completion that says other than the launcher, another process on its run's lock."""
    await completed(wire)
    locks.read_real()
    locks.foreign("run-1")

    def wrong(entry: dict) -> None:
        entry["completion"]["outcome"] = "failed"
        assert (entry["launcher"]["outcome"], entry["lock"]["reading"]) == ("succeeded", "unidentified")

    admit(wire, redigested(await wire.hello(), wrong))

    assert sorted(wire.rows(HOLDS)) == [("run-1", "completion_unproven"), ("run-1", "execution_mismatch")], (
        "J5: a run held by an earlier step has its tuple unjudged"
    )
    assert wire.rows(PENDING) == [] and wire.rows(VERDICTS) == []
    assert seam.hits()["every_entry_cause"] > 0


@pytest.mark.parametrize("variant", ["own_engine_lock"])
async def test_guard_unlisted_pair_holds(wire, launching, variant: str) -> None:
    """J5: the launcher's record of a running engine is gone, so it reads `none`, and the engine still
    holds its run's lock."""
    await launching.live()
    os.unlink(state_path(wire.run_root, assignment_of(wire, "run-1")))
    launching.open()
    hello = await wire.hello()
    [entry] = decoded(hello)["entries"]
    assert (entry["state"], entry["launcher"]["state"], entry["lock"]["reading"]) == ("live", "none", "own")

    admit(wire, hello)

    assert wire.rows(HOLDS) == [("run-1", "execution_mismatch")], "J5: an unlisted pair passes for ordinary"
    assert seam.hits()["unlisted_pair_holds"] > 0


@pytest.mark.parametrize("variant", ["live_record"])
async def test_guard_live_vs_completion_pending(wire, launching, variant: str) -> None:
    """J5: the catalogue holds a completion and the worker's record reads `live` again."""
    child = await launching.live()
    [record] = Path(wire.records.state_dir, "assignments").glob("*.json")
    earlier = record.read_bytes()
    assert child.engine.step()  # an event nothing delivers before the completion
    child.run()
    child.end(0)
    await wire.ingest()
    wire.take_up()  # the events and the `finished` frame are lost with their link
    admit(wire, await wire.hello())
    assert wire.rows(PENDING) == [("run-1", "succeeded", 1)] and wire.rows(HOLDS) == []
    record.write_bytes(earlier)
    wire.records = WorkerRecords(wire.records.state_dir)

    admit(wire, await wire.hello())

    assert wire.rows(HOLDS) == [("run-1", "completion_conflict")], (
        "J5: a record running again after its completion is never judged"
    )
    assert seam.hits()["live_vs_completion_pending"] > 0


@pytest.mark.parametrize("variant", ["live_then_cancelled"])
async def test_guard_live_vs_never_started(wire, launching, variant: str) -> None:
    """J6: an engine ran and died, the launcher's record of it is gone, and a `cancel` then finds
    nothing to end: it says no engine ever ran, of an assignment the worker saw running."""
    child = await launching.live()
    assert child.engine.step()  # it ran: an event, never ingested
    child.die()
    os.unlink(state_path(wire.run_root, assignment_of(wire, "run-1")))
    launching.open()
    assert launching.end("cancel")["state"] == "cancelled"
    hello = await wire.hello()
    [entry] = decoded(hello)["entries"]
    assert (entry["state"], entry["launcher"]["state"], entry["lock"]["reading"]) == ("live", "cancelled", "free")

    admit(wire, hello)

    assert wire.rows(VERDICTS) == [], "J6: an engine that ran has the verdict of one that never started"
    assert wire.rows(HOLDS) == [("run-1", "execution_mismatch")]
    assert seam.hits()["live_vs_never_started"] > 0


@pytest.mark.parametrize("variant", ["intruder_after_finished"])
async def test_guard_observation_beside_any_record(wire, locks, variant: str) -> None:
    """J5: a holder of a completed run's lock, gone before any hello arrives."""
    await record_finished(wire)
    locks.read_real()
    intruder = locks.foreign("run-1")
    await wire.hello()  # lost with its link

    locks.end(intruder)
    hello = await wire.hello()
    [entry] = decoded(hello)["entries"]
    assert (entry["state"], entry["lock"]["reading"]) == ("finished", "free")
    assert {one["kind"] for one in decoded(hello)["evidence"]} == {OBSERVATION_KIND}
    admit(wire, hello)

    assert wire.rows(HOLDS) == [("run-1", "execution_mismatch")], (
        "J5: the holder seen beside a completed record is never judged"
    )
    assert seam.hits()["observation_beside_any_record"] > 0


HOLDER_MISSING = [("run-1", "holder_record_missing")]


@pytest.mark.parametrize("variant", ["running"])
async def test_guard_missing_record_holds(wire, variant: str) -> None:
    """Drain: a running assignment whose record is lost and whose lock is free reports nothing ever
    again."""
    await running_record_lost(wire)

    for _ in range(3):  # the drain: new links, everything delivered, a retransmit interval each
        await wire.connect()
        await wire.pump()
        await wire.interval()
        await wire.pump()

    assert wire.rows(HOLDS) == HOLDER_MISSING, "drain: a running run with no record is never settled or held"
    assert seam.hits()["missing_record_holds"] > 0


@pytest.mark.parametrize("variant", ["completion_pending"])
async def test_guard_missing_record_after_tuple(wire, variant: str) -> None:
    """J5: the hold is due at the manifest that lacks the record."""
    await pending_record_lost(wire)

    admit(wire, await wire.hello())

    assert wire.rows(HOLDS) == HOLDER_MISSING, "J5: a pending completion's lost record is never judged"
    assert seam.hits()["missing_record_after_tuple"] > 0


@pytest.mark.parametrize("variant", ["identical_orphan"])
async def test_guard_settled_orphan_record_missing(answering, variant: str) -> None:
    """J5: a settled run's record is lost and its answered command log stays, known and identical."""
    await settled_record_lost(answering)
    hello = await answering.hello()
    assert [entry["entry"] for entry in decoded(hello)["entries"] if entry["run"] == "run-1"] == ["orphan_command"]

    admit(answering, hello)

    assert answering.rows(HOLDS) == HOLDER_MISSING, "J5: a settled assignment's orphan is never judged"
    assert seam.hits()["settled_orphan_record_missing"] > 0


@pytest.mark.parametrize("variant", ["orphan_entry"])
async def test_guard_orphan_command_entries(answering, variant: str) -> None:
    """J5: the command log of a lost record holds a binding the catalogue lacks."""
    [frame] = await answering.told(("c-1", "run-1"))
    await orphan_of_an_unbound_id(answering, frame)

    links.accept_hello(answering.controller, answering.ledger, await answering.hello(), Connection())

    assert answering.rows(STOP) == [("unknown_binding",)], "J5: a binding without its record is never reported"
    assert seam.hits()["orphan_command_entries"] > 0


FOREIGN_COPY = [("run-1", "conflicting_copy")]


@pytest.fixture
def pair(tmp_path):
    with installations(tmp_path) as two:
        yield two


def from_node_b(b: Answering, message: str) -> None:
    """node-a's worker's frame `message`, as the next one of node-b's link."""
    link = b.controller.links["node-b"]
    b.give_up(changed(message, link=link.link, attempt=link.attempt, number=link.inbound.applied + 1))


@pytest.mark.parametrize("variant", ["own_runs_only"])
async def test_guard_welcome_names_own_only(pair, variant: str) -> None:
    """J5: node-b joins again while node-a's run has committed events. A position of a run it never
    held would be one it refuses, and its refusal holds that run."""
    a, b = pair
    await assigned_to_each(a, b)
    await running_on_each(a, b)

    welcomed = []
    for _ in range(2):  # the second hello carries what the first welcome had node-b report
        await b.connect()
        welcomed.append(b.down[0])
        await b.pump()

    assert b.rows(HOLDS) == [], "J5: a welcome names another installation's run"
    assert [positions(welcome) for welcome in welcomed] == [["run-2"], ["run-2"]]
    assert seam.hits()["welcome_names_own_only"] > 0


@pytest.mark.parametrize("variant", ["crossed_result", "foreign_assignment_entry", "foreign_completion"])
async def test_guard_owned_by_reporter(pair, variant: str) -> None:
    """J5: node-b's link carries what only node-a's worker can say of node-a's run: a command's result,
    an assignment entry of its hello or a completion."""
    a, b = pair
    a.reads_launcher = True
    await assigned_to_each(a, b)
    if variant == "crossed_result":
        a.bind_command("c-1", "run-1")
        [command] = a.take_down()
        await a.give_down(command)
        [result] = [frame for frame in a.take_up() if decoded(frame)["type"] == "result"]
        from_node_b(b, result)
    elif variant == "foreign_assignment_entry":
        [entry] = decoded(await a.hello())["entries"]
        hello = decoded(await b.hello())
        hello["entries"].append(entry)
        hello["digest"] = manifests.manifest_digest(hello)
        admit(b, codec.canonical_dumps(hello).decode())
    else:
        await running_on_each(a, b)
        a.end("run-1")
        await a.ingest()
        [finished] = [frame for frame in a.take_up() if decoded(frame)["type"] == "finished"]
        from_node_b(b, finished)

    assert b.rows(HOLDS) == FOREIGN_COPY, "J5: what another installation says of a run is taken as its own"
    assert b.rows(PENDING) == [] and b.rows(VERDICTS) == []
    assert all(answer is None for _, answer in b.rows(ANSWERS))
    assert seam.hits()["owned_by_reporter"] > 0


@pytest.mark.parametrize("variant", ["cross_counted"])
async def test_guard_missing_check_own_only(pair, variant: str) -> None:
    """J5: node-b's hello lists its own run and not node-a's, which node-a is running."""
    a, b = pair
    await assigned_to_each(a, b)
    await running_on_each(a, b)

    for wire in (b, a):
        await wire.connect()
        await wire.pump()

    assert b.rows(HOLDS) == [], "J5: another installation's assignment is counted as missing"
    assert seam.hits()["missing_check_own_only"] > 0
