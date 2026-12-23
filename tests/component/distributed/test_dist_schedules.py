"""F.1's schedule suite: 300 seeded fault schedules of 30 steps over two nodes and three runs.

Each schedule checks J1 to J8 at every transition and is drained free of faults from its last state and
from two earlier states drawn from it (`ralphd.testing.distfake.batches`). The batches run in the
modules `test_dist_schedules_00.py` to `test_dist_schedules_14.py`, by `run_batch` here;
``RALPHD_DIST_SCHEDULE=<base>:<index>`` makes the batch that holds `index` run that schedule alone.
This module tests what the suite is made of.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.testing.distfake import batches
from ralphd.testing.distfake import schedule as scheduling
from ralphd.testing.distfake.driver import Driver
from ralphd.testing.distfake.schedule import SETTINGS, Schedule, ScheduleFailed, seed_of
from tests.component.distributed.test_dist_drain import in_order
from tests.component.distributed.test_dist_schedule_driver import composed

pytestmark = pytest.mark.component


def node_of(batch: int) -> str:
    """The pytest id that runs `batch`."""
    module = f"tests/component/distributed/test_dist_schedules_{batches.module_of(batch):02d}.py"
    return f"{module}::test_batch[{batches.batch_id(batch)}]"


def batches_of(module: int):
    return pytest.mark.parametrize("batch", batches.module_batches(module), ids=batches.batch_id)


async def run_batch(directory: Path, monkeypatch, judging, batch: int) -> None:
    """Every schedule of `batch`, or the one that is replayed, each with its three drains."""
    indexes = batches.chosen(batch, SETTINGS.replay)
    print(f"base seed {SETTINGS.base}, indexes {list(indexes)}")

    def judged() -> list[str]:
        """What the area's watch over every delivery found (`conftest.Judging`), told once."""
        found, judging.found[:] = list(judging.found), []
        return found

    for index in indexes:
        await batches.check_schedule(
            composed, monkeypatch.context, directory / str(index), Schedule(SETTINGS.base, index),
            node_of(batch), watch=in_order, judged=judged,
        )


# ---- the batches -------------------------------------------------------------------------------------


def test_the_batches_hold_every_index_once_and_each_has_its_module() -> None:
    held = [index for batch in range(batches.batch_count()) for index in batches.indexes(batch)]
    assert held == list(range(scheduling.SCHEDULE_COUNT)) and scheduling.SCHEDULE_COUNT == 300
    run = [batch for module in range(batches.MODULES) for batch in batches.module_batches(module)]
    assert run == list(range(batches.batch_count()))
    here = Path(__file__).parent
    assert sorted(one.name for one in here.glob("test_dist_schedules_[0-9]*.py")) == [
        f"test_dist_schedules_{module:02d}.py" for module in range(batches.MODULES)
    ]
    for module in range(batches.MODULES):
        assert f"@batches_of({module})\n" in (here / f"test_dist_schedules_{module:02d}.py").read_text()


def test_a_replay_runs_its_schedule_alone_in_the_batch_that_holds_it() -> None:
    held = batches.indexes(7)
    assert list(batches.chosen(7, None)) == list(held)
    assert batches.chosen(7, Schedule(5, held[-1])) == [held[-1]]
    assert list(batches.chosen(8, Schedule(5, held[-1]))) == list(batches.indexes(8))


# ---- the drawn states --------------------------------------------------------------------------------


def test_two_different_earlier_states_are_drawn_from_base_and_index() -> None:
    for index in range(scheduling.SCHEDULE_COUNT):
        first, second = batches.drawn_states(1, index, 40, 60)
        assert 40 <= first < second < 60
        assert batches.drawn_states(1, index, 40, 60) == [first, second]
    assert batches.drawn_states(1, 0, 40, 42) == [40, 41]  # the initial state is one, the last is none
    drawn = {tuple(batches.drawn_states(base, index, 0, 1000)) for base in (1, 2) for index in range(50)}
    assert len(drawn) == 100


def test_the_states_are_drawn_apart_from_the_steps() -> None:
    schedule = Schedule(1, 3)
    before = scheduling.draw(schedule, batches.STEPS)
    batches.drawn_states(*schedule, 0, 100)
    assert scheduling.draw(schedule, batches.STEPS) == before
    stream = f"drains:{schedule.base}:{schedule.index}"
    assert stream != f"{schedule.base}:{schedule.index}" and len(before) == 30
    assert seed_of(*schedule) != seed_of("drains:1", 3)


# ---- a failure ---------------------------------------------------------------------------------------


async def test_a_schedule_is_drained_three_times_each_by_the_driver_that_stands_there(
    tmp_path, monkeypatch
) -> None:
    watched: list[tuple[Driver, int]] = []
    schedule = Schedule(SETTINGS.base, 3)
    found = await batches.check_schedule(
        composed, monkeypatch.context, tmp_path, schedule, node_of(0),
        watch=lambda driver: watched.append((driver, driver.transitions)),
    )
    assert [state for _, state in watched] == [found.last, *found.drawn]
    assert len({id(driver) for driver, _ in watched}) == 3 == len(found.lengths)
    assert found.drawn == batches.drawn_states(*schedule, found.first, found.last)


@pytest.mark.parametrize("drain", [0, 1, 2])
async def test_a_failed_drain_prints_its_seed_index_state_steps_and_replay(tmp_path, monkeypatch, drain) -> None:
    begun: list[int] = []

    def break_one(driver: Driver) -> None:
        begun.append(driver.transitions)
        if len(begun) == drain + 1:
            look = driver.look
            driver.look = lambda: [*look(), "J1: planted"]

    schedule = Schedule(7, 3)
    with pytest.raises(ScheduleFailed) as failed:
        await batches.check_schedule(
            composed, monkeypatch.context, tmp_path, schedule, node_of(0), watch=break_one
        )
    report, state = str(failed.value), begun[-1]
    assert report.startswith("schedule failed: base seed 7, index 3\n") and "J1: planted" in report
    assert ("from the last state, " if drain == 0 else "from state ") + str(state) in report
    assert "the earlier states drawn are [" in report
    assert "steps run:\n  0. " in report
    assert f"replay: RALPHD_DIST_SCHEDULE=7:3 .venv/bin/python -m pytest -q '{node_of(0)}'" in report


async def test_a_failure_as_the_schedule_runs_prints_the_transition_and_the_steps_run(tmp_path, monkeypatch) -> None:
    made: list[Driver] = []

    def breaking(directory, patch, schedule) -> Driver:
        driver = composed(directory, patch, schedule)
        made.append(driver)
        look = driver.look
        driver.look = lambda: [*look(), *(["J1: planted"] if driver.done["submit"] else [])]
        return driver

    schedule = Schedule(7, 3)
    with pytest.raises(ScheduleFailed) as failed:
        await batches.check_schedule(breaking, monkeypatch.context, tmp_path, schedule, node_of(0))
    report, steps = str(failed.value), scheduling.draw(schedule, batches.STEPS)
    assert len(made) == 1 and f"as the schedule ran, at transition {made[0].transitions}\n" in report
    assert failed.value.steps == tuple(steps[:len(failed.value.steps)]) and len(failed.value.steps) < len(steps)
    assert "J1: planted" in report and "replay: RALPHD_DIST_SCHEDULE=7:3 " in report


async def test_what_the_watch_over_the_deliveries_finds_fails_the_schedule(tmp_path, monkeypatch) -> None:
    with pytest.raises(ScheduleFailed, match="J5: planted"):
        await batches.check_schedule(
            composed, monkeypatch.context, tmp_path, Schedule(SETTINGS.base, 3), node_of(0),
            judged=lambda: ["J5: planted"],
        )
