"""F.2 rows 77 and 78: the oracle controls.

They switch no guard off. Each row is a form of a rule the oracles once might have taken and reject: it
fails on its scenario with the parts intact, where the rule in force holds. So the rule in force is
not a weaker way of saying the rejected one, and the scenario reaches the difference.

Both run the schedule driver on the real parts, the same steps twice: under the rule in force, and
under the rejected one.
"""

from __future__ import annotations

import itertools

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.testing.distfake import observer as observed
from ralphd.testing.distfake.drain import DRAIN_BOUND, DrainFailed, drain
from ralphd.testing.distfake.driver import CONTROLLER, OracleFailed
from ralphd.testing.distfake.oracles import j1_one_launch, rejected_no_launch_after_contradiction
from ralphd.testing.distfake.schedule import Schedule, step
from tests.component.distributed.test_dist_schedule_driver import composed, records

pytestmark = pytest.mark.component


@pytest.fixture
async def started(tmp_path, monkeypatch):
    """Call it for a new driver of the real parts, started: the one before is closed."""
    drivers = []
    made = itertools.count()

    async def another():
        directory = tmp_path / str(next(made))
        directory.mkdir()
        patch = pytest.MonkeyPatch()  # each driver's own, undone before the next starts
        one = composed(directory, patch.setattr, Schedule(0, 0))
        drivers.append((one, patch))
        await one.start()
        return one

    async def end(one, patch) -> None:
        try:
            await one.close()
        finally:
            patch.undo()

    async def start():
        while drivers:
            await end(*drivers.pop())
        return await another()

    yield start
    while drivers:
        await end(*drivers.pop())


# node-a's assignment is sent and not yet delivered when another node's report of its run's lock holds
# the run: delivered later, it still starts its engine
SENT_BEFORE_THE_HOLD = [
    step("stall", "node-a", "controller"),
    step("submit", "run-1", "node-a", False),
    step("take_lock", "run-1", "node-b"),
    step("cut", "node-b"),
    step("restore", "node-b"),
    step("reconnect", ("node-b",)),
    step("restore", "node-a"),
]


@pytest.mark.parametrize("variant", ["rejected_no_launch_after_contradiction"])
async def test_guard_oracle_control(started, variant: str) -> None:
    one = await started()
    await one.run(SENT_BEFORE_THE_HOLD)  # the rule in force holds after every transition
    found = one.observer.catalogue()
    assert found.holds == {"run-1": ("conflicting_copy",)}
    [spawn] = records(one, "spawn")
    assert spawn["admission"]["holds"] == {"run-1": ("conflicting_copy",)}  # delivered authority launched
    assert j1_one_launch(observed.read_durable(one.observer, one.run_roots()), one.tap.records) == []

    two = await started()
    look = two.look
    two.look = lambda: [*look(), *rejected_no_launch_after_contradiction(two.tap.records)]
    *before, delivery = SENT_BEFORE_THE_HOLD
    await two.run(before)  # nothing is wrong until the authority is delivered
    with pytest.raises(OracleFailed, match="J1, rejected form: .* of run run-1 was spawned after a contradiction"):
        await two.apply(delivery)


# the controller stops while both workers run: each goes on dialling and is refused for good
STOPPED = [step("submit", "run-1", "node-a", False), step("inject", "gen_ahead", "run-1")]


async def stopped(one):
    await one.run(STOPPED)
    assert one.observer.catalogue().stop == ("gen_ahead",)
    return one


@pytest.mark.parametrize("variant", ["rejected_stop_refused_reconnect_is_work"])
async def test_guard_oracle_control_drain(started, variant: str) -> None:
    one = await stopped(await started())
    moves = await drain(one, prefix=STOPPED)  # settled under the stop
    assert len(moves) < DRAIN_BOUND and not any("dials" in move for move in moves)

    two = await stopped(await started())
    with pytest.raises(DrainFailed) as failed:
        await drain(two, prefix=STOPPED, rejected_stop_refused_reconnect_is_work=True)
    assert failed.value.why == f"no quiescence within {DRAIN_BOUND} transitions"
    dials = [move for move in failed.value.moves if move.endswith(" dials")]
    assert len(dials) > 20, dials  # what never ends is the refused dial
    assert records(two, "delivery", actor=CONTROLLER, type="hello")
