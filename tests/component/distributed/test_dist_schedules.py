"""F.1's schedule suite: 300 seeded fault schedules of 30 steps over two nodes and three runs.

Each schedule checks J1 to J8 at every transition and is drained free of faults from its last state and
from two earlier states drawn from it (`ralphd.testing.distfake.batches`), one test item for each drain.
The items run in the modules `test_dist_schedules_00.py` to `test_dist_schedules_29.py`, by `run_item`
here; an item's id names the schedule and the drain, and ``RALPHD_DIST_SCHEDULE=<base>:<index>`` gives it
the base seed it failed at. Each item records its CPU time in the junit report, beside its wall time. This
module tests what the suite is made of.
"""

from __future__ import annotations

import asyncio
import importlib
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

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


def module_path(module: int) -> str:
    return f"tests/component/distributed/test_dist_schedules_{module:02d}.py"


def node_of(index: int, drain: int) -> str:
    """The pytest id that runs drain `drain` of schedule `index`."""
    return f"{module_path(batches.module_of(index))}::test_drain[{batches.gate_id(index, drain)}]"


def items_of(module: int):
    items = batches.module_gate_items(module)
    return pytest.mark.parametrize("index, drain", items, ids=[batches.gate_id(*one) for one in items])


async def run_item(request, directory: Path, monkeypatch, judging, index: int, drain: int) -> None:
    """Schedule `index` with its drain `drain`, and the CPU time it took, which the junit report keeps."""
    started = time.process_time()
    print(f"base seed {SETTINGS.base}, index {index}, drain {batches.DRAINS[drain]}")

    def judged() -> list[str]:
        """What the area's watch over every delivery found (`conftest.Judging`), told once."""
        found, judging.found[:] = list(judging.found), []
        return found

    try:
        await batches.check_drain(
            composed, monkeypatch.context, directory, Schedule(SETTINGS.base, index), drain,
            node_of(index, drain), watch=in_order, judged=judged,
        )
    finally:
        # not `record_property`, which warns of the report's family at every item
        request.node.user_properties.append(("cpu_seconds", f"{time.process_time() - started:.2f}"))


# ---- the items ---------------------------------------------------------------------------------------


def collected() -> list[tuple[str, str, int, int]]:
    """What the gate's modules give pytest to run, each (module, id, index, drain)."""
    found = []
    for path in sorted(Path(__file__).parent.glob("test_dist_schedules_[0-9]*.py")):
        module = importlib.import_module(f"tests.component.distributed.{path.stem}")
        tests = [name for name in vars(module) if name.startswith("test")]
        assert tests == ["test_drain"], (path.name, tests)
        [mark] = [one for one in module.test_drain.pytestmark if one.name == "parametrize"]
        names, values = mark.args
        assert names == "index, drain"
        found += [(path.name, ident, *value) for ident, value in zip(mark.kwargs["ids"], values, strict=True)]
    return found


def test_the_items_are_the_300_schedules_with_three_drains_each_and_no_other() -> None:
    every = [(index, drain) for index in range(300) for drain in range(3)]
    assert scheduling.SCHEDULE_COUNT == 300 and len(batches.DRAINS) == 3 and batches.gate_items() == every
    # one module runs its items on one worker, one after another: no module holds more than 10 schedules
    assert [list(batches.module_indexes(module)) for module in range(batches.MODULES)] == [
        list(range(module * 10, module * 10 + 10)) for module in range(30)
    ]
    found = collected()
    assert Counter(module for module, *_ in found) == {
        f"test_dist_schedules_{module:02d}.py": 30 for module in range(30)
    }
    assert sorted((index, drain) for _, _, index, drain in found) == every  # none missing, none twice
    assert len({ident for _, ident, _, _ in found}) == 900
    here = Path(__file__).parent
    assert sorted(one.name for one in here.glob("test_dist_schedules_[0-9]*.py")) == [
        f"test_dist_schedules_{module:02d}.py" for module in range(batches.MODULES)
    ]


def test_an_items_id_names_its_schedule_and_drain_and_is_what_replays_it() -> None:
    for module, ident, index, drain in collected():
        assert node_of(index, drain) == f"tests/component/distributed/{module}::test_drain[{ident}]"
        assert ident == f"s{index:03d}-{('last', 'drawn1', 'drawn2')[drain]}"


async def test_each_item_runs_the_one_drain_its_id_names(tmp_path, monkeypatch, judging) -> None:
    ran: list[tuple[Schedule, int, str]] = []

    async def noted(compose, context, directory, schedule, drain, node, **kwargs) -> None:
        ran.append((schedule, drain, node))

    monkeypatch.setattr(batches, "check_drain", noted)
    for module, ident, index, drain in collected():
        request = SimpleNamespace(node=SimpleNamespace(user_properties=[]))
        await importlib.import_module(f"tests.component.distributed.{module[:-3]}").test_drain(
            request, tmp_path, monkeypatch, judging, index, drain
        )
        [(name, seconds)] = request.node.user_properties
        assert name == "cpu_seconds" and float(seconds) >= 0
    assert [(schedule, drain) for schedule, drain, _ in ran] == [
        (Schedule(SETTINGS.base, index), drain) for index, drain in batches.gate_items()
    ]
    assert all(node == node_of(schedule.index, drain) for schedule, drain, node in ran)


async def test_an_item_that_fails_records_its_cpu_time_too(tmp_path, monkeypatch, judging) -> None:
    async def failing(*args, **kwargs) -> None:
        raise ScheduleFailed(Schedule(1, 3), [], node_of(3, 0), "planted")

    monkeypatch.setattr(batches, "check_drain", failing)
    request = SimpleNamespace(node=SimpleNamespace(user_properties=[]))
    with pytest.raises(ScheduleFailed):
        await run_item(request, tmp_path, monkeypatch, judging, 3, 0)
    assert [name for name, _ in request.node.user_properties] == ["cpu_seconds"]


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


# ---- one drain ---------------------------------------------------------------------------------------


def _scripted(scenario: str) -> int:
    return next(one for one in range(scheduling.SCHEDULE_COUNT) if scheduling.coverage(one) == scenario)


# a plain schedule, two contradiction schedules and each scripted beginning
SAMPLE = (3, 2, 8, *(_scripted(one) for one in scheduling.SCENARIOS))


@pytest.mark.parametrize("index", SAMPLE)
async def test_the_three_items_drain_the_last_state_and_the_two_drawn_ones_each_by_its_own_run(
    tmp_path, monkeypatch, index
) -> None:
    schedule = Schedule(SETTINGS.base, index)
    found, drained = [], []
    for drain in range(3):
        watched: list[tuple[bool, int]] = []
        found.append(await batches.check_drain(
            composed, monkeypatch.context, tmp_path / str(drain), schedule, drain, node_of(index, drain),
            watch=lambda driver, seen=watched: seen.append((driver.judging, driver.transitions)),
        ))
        [(judging, state)] = watched  # one drain, by a driver that asks the oracles
        assert judging and state == found[-1].state and found[-1].length >= 0
        drained.append(state)
    # the states counted without the oracles are those of the run that asks them
    assert len({(one.first, one.last) for one in found}) == 1
    last = found[0].last
    drawn = batches.drawn_states(*schedule, found[0].first, last)
    assert all(one.drawn == drawn for one in found) and drained == [last, *drawn] and len(set(drained)) == 3


def test_there_is_no_fourth_drain(tmp_path) -> None:
    for drain in (-1, 3):
        with pytest.raises(ValueError, match="no drain"):
            asyncio.run(batches.check_drain(composed, None, tmp_path, Schedule(1, 3), drain, "node"))


# ---- a failure ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("drain", [0, 1, 2])
async def test_a_failed_drain_prints_its_seed_index_state_steps_and_replay(tmp_path, monkeypatch, drain) -> None:
    begun: list[int] = []

    def break_it(driver: Driver) -> None:
        begun.append(driver.transitions)
        look = driver.look
        driver.look = lambda: [*look(), "J1: planted"]

    schedule = Schedule(7, 3)
    with pytest.raises(ScheduleFailed) as failed:
        await batches.check_drain(
            composed, monkeypatch.context, tmp_path, schedule, drain, node_of(3, drain), watch=break_it
        )
    report, [state] = str(failed.value), begun
    assert report.startswith("schedule failed: base seed 7, index 3\n") and "J1: planted" in report
    assert ("from the last state, " if drain == 0 else "from state ") + str(state) in report
    assert "the earlier states drawn are [" in report
    assert "steps run:\n  0. " in report
    assert f"replay: RALPHD_DIST_SCHEDULE=7:3 .venv/bin/python -m pytest -q '{node_of(3, drain)}'" in report
    assert node_of(3, drain).endswith(f"test_dist_schedules_00.py::test_drain[s003-{batches.DRAINS[drain]}]")


def _breaking(made: list[Driver], run: int):
    """`composed`, whose driver number `run` (from 0) fails once it has submitted."""

    def compose(directory, patch, schedule) -> Driver:
        driver = composed(directory, patch, schedule)
        made.append(driver)
        if len(made) == run + 1:
            look = driver.look
            driver.look = lambda: [*look(), *(["J1: planted"] if driver.done["submit"] else [])]
        return driver

    return compose


async def test_a_failure_as_the_schedule_runs_prints_the_transition_and_the_steps_run(tmp_path, monkeypatch) -> None:
    made: list[Driver] = []
    schedule = Schedule(7, 3)
    with pytest.raises(ScheduleFailed) as failed:
        await batches.check_drain(_breaking(made, 0), monkeypatch.context, tmp_path, schedule, 0, node_of(3, 0))
    report, steps = str(failed.value), scheduling.draw(schedule, batches.STEPS)
    assert len(made) == 1 and f"as the schedule ran, at transition {made[0].transitions}\n" in report
    assert failed.value.steps == tuple(steps[:len(failed.value.steps)]) and len(failed.value.steps) < len(steps)
    assert "J1: planted" in report and "replay: RALPHD_DIST_SCHEDULE=7:3 " in report


async def test_a_failure_as_an_earlier_state_is_reached_asks_the_oracles_and_names_the_state(
    tmp_path, monkeypatch
) -> None:
    made: list[Driver] = []
    schedule = Schedule(7, 3)
    with pytest.raises(ScheduleFailed) as failed:
        await batches.check_drain(_breaking(made, 1), monkeypatch.context, tmp_path, schedule, 2, node_of(3, 2))
    report = str(failed.value)
    assert [one.judging for one in made] == [False, True]
    assert "in the drain from state " in report and f"at transition {made[1].transitions};" in report
    assert "J1: planted" in report and f"pytest -q '{node_of(3, 2)}'" in report


@pytest.mark.parametrize("drain", [0, 1])
async def test_what_the_watch_over_the_deliveries_finds_fails_the_schedule(tmp_path, monkeypatch, drain) -> None:
    with pytest.raises(ScheduleFailed, match="J5: planted"):
        await batches.check_drain(
            composed, monkeypatch.context, tmp_path, Schedule(SETTINGS.base, 3), drain, node_of(3, drain),
            judged=lambda: ["J5: planted"],
        )
