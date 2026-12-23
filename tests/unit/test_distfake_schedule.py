"""A schedule's seed, its steps and the replay it reads from the environment (PRD F.1)."""

from __future__ import annotations

import hashlib
import importlib.util
import random

import pytest

from ralphd.testing.distfake import schedule
from ralphd.testing.distfake.schedule import Schedule, ScheduleFailed, Settings, draw, seed_of, step


def test_each_seed_is_the_stated_function_of_base_and_index() -> None:
    found = {}
    for base in (0, 1, 2**31):
        for index in range(600):
            digest = hashlib.sha256(f"{base}:{index}".encode()).digest()
            assert seed_of(base, index) == int.from_bytes(digest[:8], "big")
            found[seed_of(base, index)] = (base, index)
    assert len(found) == 3 * 600


def test_a_schedule_is_drawn_from_its_seed_alone() -> None:
    random.seed(0)
    first = draw(Schedule(1, 7), 30)
    random.seed(1)
    assert draw(Schedule(1, 7), 30) == first and len(first) == 30
    assert draw(Schedule(1, 8), 30) != first and draw(Schedule(2, 7), 30) != first


def test_every_step_of_the_alphabet_is_drawn() -> None:
    chance = random.Random(1)
    assert {schedule.draw_step(chance).name for _ in range(3000)} == set(schedule.STEPS)


@pytest.mark.parametrize(
    ("environ", "settings"),
    [
        ({}, Settings(schedule.DEFAULT_BASE, None)),
        ({"RALPHD_DIST_SEED": "42"}, Settings(42, None)),
        ({"RALPHD_DIST_SCHEDULE": "3:17"}, Settings(3, Schedule(3, 17))),
        ({"RALPHD_DIST_SEED": "42", "RALPHD_DIST_SCHEDULE": "3:17"}, Settings(3, Schedule(3, 17))),
    ],
)
def test_the_seed_and_the_replay_are_read_as_the_module_is_imported(monkeypatch, environ, settings) -> None:
    for name in ("RALPHD_DIST_SEED", "RALPHD_DIST_SCHEDULE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location("schedule_read_again", schedule.__file__)
    fresh = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(__import__("sys").modules, spec.name, fresh)  # a dataclass looks itself up there
    spec.loader.exec_module(fresh)
    monkeypatch.delenv("RALPHD_DIST_SEED", raising=False)
    monkeypatch.delenv("RALPHD_DIST_SCHEDULE", raising=False)
    replay = fresh.SETTINGS.replay
    assert (fresh.SETTINGS.base, replay and tuple(replay)) == (
        settings.base, settings.replay and tuple(settings.replay)
    )


@pytest.mark.parametrize("value", ["3", "3:", ":4", "a:b"])
def test_a_mistyped_replay_is_refused(value) -> None:
    with pytest.raises(ValueError):
        schedule.read_settings({"RALPHD_DIST_SCHEDULE": value})


def test_a_failure_names_the_schedule_its_steps_and_the_replay() -> None:
    steps = [step("cut", "node-a"), step("advance", 6)]
    report = str(ScheduleFailed(Schedule(3, 17), steps, "tests/x.py::test_y", "J2: broken"))
    assert report == (
        "schedule failed: base seed 3, index 17\n"
        "J2: broken\n"
        "steps run:\n"
        "  0. cut('node-a')\n"
        "  1. advance(6)\n"
        "replay: RALPHD_DIST_SCHEDULE=3:17 .venv/bin/python -m pytest -q 'tests/x.py::test_y'"
    )


def test_a_step_outside_the_alphabet_is_refused() -> None:
    with pytest.raises(ValueError):
        step("reboot")
