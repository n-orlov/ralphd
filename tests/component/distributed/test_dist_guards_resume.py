"""F.2 rows of resumes: each scenario passes on the real code and reaches its guard.

Each runs the real controller, worker and launcher on one hand-moved link
(``test_dist_refusal_matrix_holds.Launching``), the engines fake ones. The first epoch has ended `failed`
and the run is resumed. Rows of ``worker_refuses_live_predecessor`` have another process take the run's
lock after the controller sent the next epoch's assignment; the row of ``lock_read_by_holder`` has the
next epoch's own engine hold it while the first epoch's record is still reported. The row of
``held_evidence_still_judged`` delivers an event past the first epoch's settled history to the run that
refusal has held.
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec, seam
from tests.component.distributed.test_dist_links import Wire, decoded
from tests.component.distributed.test_dist_refusal_matrix_fixtures import deliveries  # noqa: F401  (autouse)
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

    assert wire.rows(HOLDS) == [] and wire.rows(STOP) == [], "J5: a later epoch's holder is read for the ended record"
    assert seam.hits()["lock_read_by_holder"] > 0


@pytest.mark.parametrize("variant", ["history_conflict_under_hold"])
async def test_guard_held_evidence_still_judged(wire, launching, locks, variant: str) -> None:
    second, frame = await resumed(launching)
    locks.foreign("run-1")
    await wire.give_down(frame)
    await wire.pump()
    assert wire.rows(HOLDS) == [("run-1", "stale_epoch_live")]
    [first] = [one["assignment"] for one in wire.records.assignments() if one["epoch"] == 1]
    link = wire.controller.links["node-a"]
    seam.reset_hits()

    # an event of the first epoch, whose engine settled with none
    wire.give_up(codec.canonical_dumps({
        "type": "events", "link": link.link, "attempt": link.attempt, "number": link.inbound.applied + 1,
        "run": "run-1", "epoch": 1, "assignment": first,
        "events": [{"seq": 1, "content": {"assignment": first, "epoch": 1, "n": 1}}],
    }).decode())

    assert sorted(wire.rows(HOLDS)) == [("run-1", "history_conflict"), ("run-1", "stale_epoch_live")], (
        "J5: an event past a settled history of a held run was delivered and its cause not recorded"
    )
    assert wire.committed() == [] and wire.rows(STOP) == []
    assert seam.hits()["held_evidence_still_judged"] > 0
