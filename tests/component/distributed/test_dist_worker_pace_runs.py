"""One step of the worker does the same work beside 10 finished runs as beside 1000 (PRD A.1): a
`link_ack`, an `event_ack`, a new command, a refused one, an `assignment` of a new run and of a resumed
one, a launch retry and a heartbeat.

`World` of ``test_dist_worker_pace`` is the worker. Each case is one step of it, and says what shows
that the step was taken. ``test_dist_worker_pace_evidence`` compares the same steps beside evidence
entries.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.testing.distfake import manifests
from tests.component.distributed.test_dist_worker_looks import BACKOFF
from tests.component.distributed.test_dist_worker_looks_wakes import BINDING, CANCELLED
from tests.component.distributed.test_dist_worker_pace import World, applied, syncs_not_made

pytestmark = pytest.mark.component

SIZES = (10, 1000)
EVENTS = 40  # of the live run, more than the window takes
BEAT = 0.5  # a heartbeat interval shorter than any other wait of a worker
ABORT = {**BINDING, "run": "run-2", "assignment": "a-2"}  # of a run that has not been started


async def link_ack(world: World) -> dict[str, int]:
    await world.serving(events=EVENTS, **world.kept)
    work = await world.arrival("link_ack", dispositions=applied(world.of("events")[0]["number"]))
    assert len(world.of("events")) == 33, "the ack made room, which was filled"
    return work


async def event_ack(world: World) -> dict[str, int]:
    await world.serving(events=EVENTS, **world.kept)
    await world.acked_up_to(10)
    await world.committed(1)  # not the first one, which makes the watermarks' directory
    work = await world.arrival("event_ack", run="run-1", epoch=1, position=5, generation=6)
    assert world.records.watermark("run-1", 1) == 5
    return work


async def new_command(world: World) -> dict[str, int]:
    await world.serving(events=EVENTS, pending=(2,), **world.kept)
    world.launcher.end = CANCELLED
    work = await world.arrival("command", command="c-1", generation=6, **ABORT)
    assert [one["answer"] for one in world.of("result")] == ["cancelled"]
    return work


async def refused_command(world: World) -> dict[str, int]:
    await world.serving(events=EVENTS, pending=(2,), **world.kept)
    await world.session.handle(world.frame("lookup", command="c-2", generation=6, **ABORT))
    await world.settled()
    other = {**ABORT, "principal": {"id": "other", "name": "other"}}
    logged = len(world.records.evidence())
    work = await world.arrival("command", command="c-2", generation=6, **other)
    assert len(world.records.evidence()) == logged + 1, "the refusal is logged"
    return work


async def new_assignment(world: World) -> dict[str, int]:
    await world.serving(events=EVENTS, **world.kept)
    world.launcher.takes = True
    work = await world.arrival("assignment", **manifests.assignment_frame(5))
    assert world.launcher.started == ["a-5"]
    return work


async def resumed_assignment(world: World) -> dict[str, int]:
    await world.serving(events=EVENTS, ended=(3,), **world.kept)
    world.launcher.takes = True
    resumed = {**manifests.assignment_frame(3, epoch=2), "assignment": "a-4"}
    work = await world.arrival("assignment", **resumed)
    assert world.launcher.started == ["a-4"]
    return work


async def launch_retry(world: World) -> dict[str, int]:
    await world.serving(events=EVENTS, **world.kept)
    await world.session.handle(world.frame("assignment", **manifests.assignment_frame(5)))
    await world.settled()
    await world.link_ack(*(one["number"] for one in world.of("accepted")))
    world.launcher.takes = True

    async def interval() -> None:
        world.clock.advance(BACKOFF)

    work = await world.measured(interval)
    assert world.launcher.started == ["a-5"], "the retry was taken"
    return work


async def heartbeat(world: World) -> dict[str, int]:
    """One of the controller's arrives, and one of the worker's is due."""
    world.heartbeat = BEAT
    await world.serving(events=EVENTS, **world.kept)
    message = world.frame("heartbeat")
    beats = len(world.of("heartbeat"))

    async def both() -> None:
        await world.session.handle(message)
        world.clock.advance(BEAT)

    work = await world.measured(both)
    assert len(world.of("heartbeat")) == beats + 1
    return work


Step = Callable[[World], Awaitable[dict[str, int]]]
CASES: tuple[Step, ...] = (
    link_ack, event_ack, new_command, refused_command, new_assignment, resumed_assignment, launch_retry, heartbeat,
)


async def compared(root: Path, monkeypatch: pytest.MonkeyPatch, step: Step, kept: str) -> None:
    """`step` counts the same work beside each number in `SIZES` of what `kept` names."""
    syncs_not_made(monkeypatch)
    (root / "runs").mkdir()
    found = []
    for size in SIZES:
        world = World(root / str(size), root / "runs", monkeypatch)
        world.kept = {kept: size}
        try:
            found.append(await step(world))
        finally:
            await world.stop()
    few, many = found
    assert many == few


@pytest.mark.parametrize("step", CASES, ids=lambda step: step.__name__)
async def test_a_step_does_the_same_work_beside_ten_and_a_thousand_finished_runs(
    tmp_path, monkeypatch, step: Step
) -> None:
    await compared(tmp_path, monkeypatch, step, "finished")
