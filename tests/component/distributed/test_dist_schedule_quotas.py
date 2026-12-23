"""F.1's coverage quotas: every window of 20 consecutive schedules, replayed without drains.

A window meets each quota of `ralphd.testing.distfake.quotas` from what its schedules were seen to do,
every planting of the fixed table takes place in it and every piece of planted evidence raises a cause its
kind requires. J1 to J8 are asked after every transition, as in the batches. A replay
(``RALPHD_DIST_SCHEDULE=<base>:<index>``) makes the window that holds `index` run that schedule alone and
skips only its quota check. The windows run in the modules `test_dist_schedules_windows_0.py` and
`test_dist_schedules_windows_1.py`, by `run_window` here; this module tests what the quotas are made of.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.testing.distfake import batches, injections, quotas
from ralphd.testing.distfake import schedule as scheduling
from ralphd.testing.distfake.schedule import SETTINGS, Schedule, ScheduleFailed
from tests.component.distributed.test_dist_schedule_driver import composed

pytestmark = pytest.mark.component

MODULES = 2


def module_windows(module: int) -> range:
    """The windows that test module `module` runs."""
    if not 0 <= module < MODULES:
        raise ValueError(f"there is no module {module}")
    count = quotas.window_count()
    return range(module * count // MODULES, (module + 1) * count // MODULES)


def windows_of(module: int):
    return pytest.mark.parametrize("window", module_windows(module), ids=quotas.window_id)


def node_of(window: int) -> str:
    """The pytest id that runs `window`."""
    module = next(one for one in range(MODULES) if window in module_windows(one))
    path = f"tests/component/distributed/test_dist_schedules_windows_{module}.py"
    return f"{path}::test_schedule_quotas[{quotas.window_id(window)}]"


async def run_window(directory: Path, monkeypatch, judging, window: int, replay: Schedule | None) -> None:
    indexes = quotas.chosen(window, replay)
    print(f"base seed {SETTINGS.base}, indexes {list(indexes)}")

    def judged() -> list[str]:
        found, judging.found[:] = list(judging.found), []
        return found

    shown = {}
    for index in indexes:
        shown[index] = await quotas.replayed(
            composed, monkeypatch.context, directory / str(index), Schedule(SETTINGS.base, index),
            node_of(window), judged=judged,
        )
    if replay is None or replay.index not in quotas.indexes(window):
        missed = quotas.short(shown)
        assert not missed, f"base seed {SETTINGS.base}, {quotas.window_id(window)}: {missed}"


# ---- what the quotas are made of -----------------------------------------------------------------------


def test_the_batches_and_the_windows_each_hold_every_index_once() -> None:
    every = list(range(scheduling.SCHEDULE_COUNT))
    assert [index for batch in range(batches.batch_count()) for index in batches.indexes(batch)] == every
    assert [index for window in range(quotas.window_count()) for index in quotas.indexes(window)] == every
    assert quotas.window_count() == 15 and {len(quotas.indexes(window)) for window in range(15)} == {20}
    run = [window for module in range(MODULES) for window in module_windows(module)]
    assert run == list(range(quotas.window_count()))
    here = Path(__file__).parent
    assert sorted(one.name for one in here.glob("test_dist_schedules_windows_*.py")) == [
        f"test_dist_schedules_windows_{module}.py" for module in range(MODULES)
    ]
    for module in range(MODULES):
        assert f"@windows_of({module})\n" in (here / f"test_dist_schedules_windows_{module}.py").read_text()


def test_the_table_gives_each_kind_its_quota() -> None:
    at_twenty = {
        4: ("cut_past_deadline", "controller_death_unsettled", "worker_death_live_engine", "retried_command"),
        2: (
            "launcher_death", "duplicated_frame", "reordered_frame", "dropped_last_frame", "concurrent_retry",
            "completion_across_reconnect", "legal_resume", "abort",
        ),
        1: ("unfinished_command_across_death", "hold_or_stop_across_death", *quotas.BOUNDS),
    }
    assert dict(quotas.QUOTAS) == {name: count for count, names in at_twenty.items() for name in names}
    assert dict(quotas.BOUNDS) == {
        "three_runs_active": 3, "two_deaths_of_one_actor": 2, "five_links_to_a_node": 5,
        "three_events_in_an_epoch": 3, "two_ids_retried_at_once": 2,
    }
    # every window holds the same scenarios of the coverage table, none in a contradiction schedule
    for window in range(quotas.window_count()):
        found = Counter(scheduling.coverage(index) for index in quotas.indexes(window))
        del found[None]
        assert found == {"severed": 2, "retried": 2, "resumed": 2, "unfinished": 1}, window
    for index in range(scheduling.SCHEDULE_COUNT):
        if scheduling.coverage(index) is not None:
            assert scheduling.ordinal_of(index) is None
    # and every planting of the fixed table is in one window or another
    ordinals = [scheduling.ordinal_of(index) for index in range(scheduling.SCHEDULE_COUNT)]
    assert [one for one in ordinals if one is not None] == list(range(100))


def test_a_window_is_short_of_a_quota_one_schedule_below_it() -> None:
    every = {index: set(quotas.QUOTAS) for index in quotas.indexes(0)}
    assert quotas.short(every) == {}
    for name, need in quotas.QUOTAS.items():
        shown = {index: every[index] - ({name} if index >= need - 1 else set()) for index in every}
        assert quotas.short(shown) == {name: list(range(need - 1))}
        shown[need - 1] = every[need - 1]
        assert quotas.short(shown) == {}


# what the scenario alone shows on the driver
SHOWN = {
    "severed": {
        "cut_past_deadline", "worker_death_live_engine", "two_deaths_of_one_actor", "five_links_to_a_node",
        "launcher_death", "completion_across_reconnect", "three_events_in_an_epoch",
    },
    "retried": {
        "controller_death_unsettled", "duplicated_frame", "retried_command", "concurrent_retry",
        "two_ids_retried_at_once", "reordered_frame", "three_events_in_an_epoch",
    },
    "resumed": {
        "cut_past_deadline", "worker_death_live_engine", "dropped_last_frame", "retried_command", "abort",
        "legal_resume",
    },
    "unfinished": {
        "three_runs_active", "worker_death_live_engine", "unfinished_command_across_death",
        "controller_death_unsettled",
    },
}


def test_the_scenarios_between_them_show_every_configured_bound() -> None:
    assert set(SHOWN) == set(scheduling.SCENARIOS)
    assert set(quotas.BOUNDS) <= set().union(*SHOWN.values())


@pytest.mark.parametrize("scenario", scheduling.SCENARIOS)
async def test_the_driver_executes_what_a_scenario_is_for(tmp_path, monkeypatch, scenario) -> None:
    index = next(at for at in range(scheduling.SCHEDULE_COUNT) if scheduling.coverage(at) == scenario)
    steps = scheduling.draw(Schedule(1, index), batches.STEPS)
    begun = scheduling.scenario_steps(scenario)
    assert steps[:len(begun)] == begun and len(steps) == batches.STEPS
    one = composed(tmp_path, monkeypatch.setattr, Schedule(1, index))
    one.synced = False
    observed = quotas.Observed(one)
    try:
        await one.start()
        await one.run(begun)
    finally:
        await one.close()
    assert SHOWN[scenario] <= observed.shown, SHOWN[scenario] - observed.shown


# ---- a failure and a replay ----------------------------------------------------------------------------


def contradiction() -> int:
    return next(index for index in range(20) if scheduling.ordinal_of(index) is not None)


@pytest.mark.parametrize("planted, why", [(False, "did not take place"), (True, "raised no cause it requires")])
async def test_a_planting_that_fails_fails_the_schedule(tmp_path, monkeypatch, planted, why) -> None:
    async def nothing(driver, node, plants) -> bool:
        if planted:
            driver.planted += plants
        return planted

    monkeypatch.setattr(injections, "inject", nothing)
    index = contradiction()
    with pytest.raises(ScheduleFailed) as failed:
        await quotas.replayed(composed, monkeypatch.context, tmp_path / "one", Schedule(1, index), node_of(0))
    report = str(failed.value)
    assert why in report and report.startswith(f"schedule failed: base seed 1, index {index}\n")
    assert f"replay: RALPHD_DIST_SCHEDULE=1:{index} .venv/bin/python -m pytest -q '{node_of(0)}'" in report


async def test_a_replay_skips_only_the_quota_check(tmp_path, monkeypatch, judging) -> None:
    replay = Schedule(SETTINGS.base, 3)
    assert list(quotas.chosen(0, replay)) == [3] and quotas.chosen(1, replay) == quotas.indexes(1)
    assert quotas.chosen(0, None) == quotas.indexes(0)
    # one schedule meets no window's quotas, and passes as a replay
    await run_window(tmp_path / "replayed", monkeypatch, judging, 0, replay)
    with monkeypatch.context() as patch, pytest.raises(AssertionError, match=r"window00: \{"):
        patch.setattr(quotas, "indexes", lambda window: range(3, 4))
        await run_window(tmp_path / "counted", monkeypatch, judging, 0, None)

    async def nothing(driver, node, plants) -> bool:
        return False

    monkeypatch.setattr(injections, "inject", nothing)
    with pytest.raises(ScheduleFailed, match="did not take place"):
        await run_window(tmp_path / "failing", monkeypatch, judging, 0, Schedule(SETTINGS.base, contradiction()))
