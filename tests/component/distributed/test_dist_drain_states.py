"""F.1's exhaustive drain set: schedule 0 and the contradiction schedules of ordinals 0 to 18, drained
from every state each visits, with no drain reused (`ralphd.testing.distfake.batches`).

The items run in `tests/e2e/test_dist_drain_states_*.py`, which only the extended build holds, by
`run_states` here; ``RALPHD_DIST_SEED=<base>`` and ``RALPHD_DIST_SCHEDULE=<base>:<index>`` set the base
seed the items run at. This module tests what the set is made of.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.testing.distfake import batches
from ralphd.testing.distfake import schedule as scheduling
from ralphd.testing.distfake.driver import Driver
from ralphd.testing.distfake.schedule import SETTINGS, Schedule, ScheduleFailed
from tests.component.distributed.test_dist_drain import in_order
from tests.component.distributed.test_dist_schedule_driver import composed

pytestmark = pytest.mark.component

E2E = Path(__file__).resolve().parents[2] / "e2e"
# a schedule with few states, of which a slice in forty holds a few
SHORT = Schedule(SETTINGS.base, 17)


def node_of(module: int, index: int, part: int, parts: int) -> str:
    """The pytest id that runs that item."""
    return f"tests/e2e/test_dist_drain_states_{module:02d}.py::test_states[{batches.item_id(index, part, parts)}]"


def items_of(module: int):
    items = batches.module_items(module)
    return pytest.mark.parametrize(
        "index, part, parts", items, ids=[batches.item_id(*one) for one in items]
    )


async def run_states(directory: Path, monkeypatch, module: int, index: int, part: int, parts: int) -> None:
    """One item of module `module`: every drain of its slice of schedule `index`."""
    print(f"base seed {SETTINGS.base}, index {index}, part {part + 1} of {parts}")
    found = await batches.check_states(
        composed, monkeypatch.context, directory, Schedule(SETTINGS.base, index),
        node_of(module, index, part, parts), part, parts, watch=in_order,
    )
    print(f"states {found.first} to {found.last}: {len(found.lengths)} drained")


# ---- the set -----------------------------------------------------------------------------------------


def test_the_set_is_schedule_0_and_the_contradiction_schedules_of_ordinals_0_to_18() -> None:
    indexes = list(batches.EXHAUSTIVE)
    assert indexes == batches.exhaustive_indexes()
    assert indexes[0] == 0 and scheduling.ordinal_of(0) is None
    assert [scheduling.ordinal_of(index) for index in indexes[1:]] == list(range(19))


async def test_the_twenty_schedules_plant_all_19_kinds(tmp_path, monkeypatch) -> None:
    planted: set[str] = set()
    for index in batches.EXHAUSTIVE:
        schedule = Schedule(SETTINGS.base, index)
        (tmp_path / str(index)).mkdir()
        with monkeypatch.context() as patch:
            driver = composed(tmp_path / str(index), patch.setattr, schedule)
            driver.synced = False
            try:
                await driver.start()
                for one in scheduling.draw(schedule, batches.STEPS):
                    await driver.apply(one)
            finally:
                await driver.close()
        planted |= {one.kind for one in driver.planted}
    assert planted == set(scheduling.INJECTIONS) and len(planted) == 19


# ---- the slicing -------------------------------------------------------------------------------------


def test_the_slices_of_a_schedule_cover_each_of_its_states_exactly_once() -> None:
    for first in (0, 41):
        for count in range(1, 321):
            states = list(range(first, first + count))
            for parts in range(1, 9):
                slices = [batches.state_slice(states[0], states[-1], part, parts) for part in range(parts)]
                assert sorted(state for one in slices for state in one) == states
                assert max(map(len, slices)) - min(map(len, slices)) <= 1
    for part, parts in ((-1, 3), (3, 3), (0, 0)):
        with pytest.raises(ValueError):
            batches.state_slice(0, 10, part, parts)


def test_the_modules_hold_every_item_once_and_write_its_time_limit() -> None:
    items = batches.state_items()
    assert len(set(items)) == len(items) == sum(batches.EXHAUSTIVE.values())
    for index, parts in batches.EXHAUSTIVE.items():
        assert [part for held, part, of in items if (held, of) == (index, parts)] == list(range(parts))
    modules = range(batches.states_modules())
    assert [one for module in modules for one in batches.module_items(module)] == items
    assert sorted(one.name for one in E2E.glob("test_dist_drain_states_*.py")) == [
        f"test_dist_drain_states_{module:02d}.py" for module in modules
    ]
    for module in modules:
        text = (E2E / f"test_dist_drain_states_{module:02d}.py").read_text(encoding="utf-8")
        assert f"@pytest.mark.timeout(600)\n@items_of({module})\n" in text
        assert f"run_states(tmp_path, monkeypatch, {module}, index, part, parts)" in text
    with pytest.raises(ValueError):
        batches.module_items(batches.states_modules())


# ---- an item -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("holds_the_last", [False, True])
async def test_an_item_drains_each_state_of_its_slice_by_a_driver_of_its_own(
    tmp_path, monkeypatch, holds_the_last
) -> None:
    async def item(directory: Path, part: int, parts: int):
        watched: list[tuple[Driver, int]] = []
        found = await batches.check_states(
            composed, monkeypatch.context, directory, SHORT, node_of(0, SHORT.index, part, parts), part, parts,
            watch=lambda driver: watched.append((driver, driver.transitions)),
        )
        return found, watched

    probe, _ = await item(tmp_path / "probe", 399, 400)  # a slice that holds no state: it only counts
    assert probe.lengths == {} and probe.last - probe.first < 399
    parts = 40
    part = (probe.last - probe.first) % parts if holds_the_last else (probe.last - probe.first + 1) % parts
    found, watched = await item(tmp_path / "item", part, parts)
    states = list(batches.state_slice(found.first, found.last, part, parts))
    assert (found.last in states) is holds_the_last and len(states) > 1
    assert sorted(found.lengths) == states == sorted(state for _, state in watched)
    assert len({id(driver) for driver, _ in watched}) == len(states)
    assert list((tmp_path / "item").iterdir()) == []


async def test_a_failed_drain_of_an_item_prints_its_seed_index_state_steps_and_replay(
    tmp_path, monkeypatch
) -> None:
    begun: list[int] = []

    def break_one(driver: Driver) -> None:
        begun.append(driver.transitions)
        look = driver.look
        driver.look = lambda: [*look(), "J1: planted"]

    schedule = Schedule(7, 17)
    node = node_of(0, schedule.index, 1, 40)
    with pytest.raises(ScheduleFailed) as failed:
        await batches.check_states(composed, monkeypatch.context, tmp_path, schedule, node, 1, 40, watch=break_one)
    report, [state] = str(failed.value), begun
    assert report.startswith("schedule failed: base seed 7, index 17\n") and "J1: planted" in report
    assert f"in the drain from state {state} (the last state is " in report
    assert "drawn" not in report and "steps run:\n  0. " in report
    assert f"replay: RALPHD_DIST_SCHEDULE=7:17 .venv/bin/python -m pytest -q '{node}'" in report
