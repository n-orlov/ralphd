"""The witnesses of ``refusal_one_write`` and ``stop_owed``: a worker's refusals over a real authority
directory."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import seam
from ralphd.testing.distfake import nominated
from tests.component.distributed import test_refusal as refusals
from tests.component.distributed.test_dist_authority_dir import files
from tests.component.distributed.test_dist_worker_pace import syncs_not_made
from tests.component.distributed.test_refusal import Killed

pytestmark = pytest.mark.component


@pytest.mark.parametrize("variant", ["a_retirement_cut_at_its_first_durable_change"])
async def test_guard_refusal_one_write(tmp_path, monkeypatch: pytest.MonkeyPatch, variant: str) -> None:
    syncs_not_made(monkeypatch)
    counted: list[str] = []
    for steps in range(1, 400):
        node = await refusals.node_of(tmp_path / str(steps))
        before = files(node.authority)
        node.fs.die_after(steps)
        with nominated.transition(), pytest.raises(Killed):
            await node.records.retire("removed", refusals.STOPS)
        node.fs.live()
        node.fs.power_loss()
        if files(node.authority) == before:
            continue
        node.restart()
        counted = [
            assignment for run, assignment in ((refusals.RUN, refusals.ID), refusals.OTHER)
            if await node.records.number_request(run, assignment) is not None
        ]
        break
    else:
        pytest.fail("nothing of the retirement became durable")

    assert counted == [], "J1: a permit of a named assignment counted after a durable change of a retirement"
    assert seam.hits()["refusal_one_write"] > 0


@pytest.mark.parametrize("variant", ["a_new_launcher_after_the_stop_was_sent"])
async def test_guard_stop_owed(tmp_path, variant: str) -> None:
    node = await refusals.node_of(tmp_path)
    await node.records.refuse("stop", refusals.RUN, 1, refusals.ID, "copy")
    assert await node.launches.send_stops()
    node.launcher.restart()

    with nominated.transition():
        node.clock.advance(refusals.STOP_TIMEOUT)
        assert await node.launches.send_stops()

    assert node.launcher.had, "J1: a new launcher was not told the stop that is owed"
    assert seam.hits()["stop_owed"] > 0
