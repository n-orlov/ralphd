"""F.2 rows of resumes: each scenario passes on the real code and reaches its guard.

Each runs the real controller, worker and launcher on one hand-moved link
(``test_dist_refusal_matrix_holds.Launching``), the engines fake ones. The first epoch has ended `failed`
and the run is resumed. Rows of ``worker_refuses_live_predecessor`` have another process take the run's
lock after the controller sent the next epoch's assignment; the row of ``lock_read_by_holder`` has the
next epoch's own engine hold it while the first epoch's record is still reported.
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import seam
from tests.component.distributed.test_dist_links import Wire, decoded
from tests.component.distributed.test_dist_refusal_matrix_holds import (  # noqa: F401  (fixtures)
    HOLDS,
    STOP,
    launching,
    locks,
    resumed,
)
from tests.component.distributed.test_dist_resume_rules import lock_taken_after_send

pytestmark = pytest.mark.component


@pytest.fixture
def wire(tmp_path):
    seam.reset_hits()
    one = Wire(tmp_path)
    yield one
    one.close()


@pytest.mark.parametrize(
    "delivery",
    ["first_delivery", "after_a_cut", "to_a_restarted_worker"],
    ids=["first_grant", "resend_after_cut", "resend_to_restarted_worker"],
)
async def test_guard_worker_refuses_live_predecessor(wire, launching, locks, delivery: str) -> None:
    await lock_taken_after_send(launching, locks, delivery)

    assert seam.hits()["worker_refuses_live_predecessor"] > 0


@pytest.mark.parametrize("variant", ["later_epoch_holder"])
async def test_guard_lock_read_by_holder(wire, launching, variant: str) -> None:
    second, frame = await resumed(launching)
    await wire.give_down(frame)
    await wire.pump()
    await launching.ask_to_start()
    assert launching.node.spawned[-1].engine.start()
    await wire.ingest()
    await wire.pump()
    assert wire.records.assignment(second)["state"] == "live" and wire.rows(HOLDS) == []
    entries = decoded(await wire.hello())["entries"]
    [ended] = [entry for entry in entries if entry["epoch"] == 1]
    assert (ended["state"], ended["lock"]["reading"], ended["lock"]["holder"]["epoch"]) == ("finished", "other", 2)
    seam.reset_hits()

    await wire.connect()
    await wire.pump()

    assert wire.rows(HOLDS) == [] and wire.rows(STOP) == []
    assert seam.hits()["lock_read_by_holder"] > 0
