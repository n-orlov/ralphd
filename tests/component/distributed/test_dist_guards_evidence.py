"""F.2 rows of what a report says of a run's lock and records: each scenario passes on the real code
and reaches its guard.

The real controller and the real worker run on one hand-moved link
(``tests.component.distributed.test_dist_links.Wire``), the worker reading each lock from a real
launcher, and every holder of one another process. Every scenario ends with the catalogue passing the
start-up consistency check.
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import seam
from ralphd.dist.controller import links
from ralphd.dist.protocol.manifest import OBSERVATION_KIND
from ralphd.dist.store import consistency
from tests.component.distributed.test_dist_links import Answering, Connection, Wire, decoded
from tests.component.distributed.test_dist_refusal_matrix_holds import (
    HOLDS,
    STOP,
    Locks,
    admit,
    pending_record_lost,
    record_finished,
    running_record_lost,
    settled_record_lost,
)
from tests.component.distributed.test_dist_refusal_matrix_stop import orphan_of_an_unbound_id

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
