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
from ralphd.dist.protocol.manifest import OBSERVATION_KIND
from ralphd.dist.store import consistency
from tests.component.distributed.test_dist_links import Wire, decoded
from tests.component.distributed.test_dist_refusal_matrix_holds import (
    HOLDS,
    Locks,
    admit,
    record_finished,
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
