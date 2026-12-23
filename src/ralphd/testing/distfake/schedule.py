"""Seeded fault schedules (PRD F.1): the step alphabet, the seeds and the replay.

A schedule is a list of `Step`s that `ralphd.testing.distfake.driver` executes. Its seed derives from
a base seed and its index by `seed_of`:

    the first 8 bytes, big-endian, of the SHA-256 of the ASCII text "<base>:<index>"

``RALPHD_DIST_SEED`` sets the base seed (`DEFAULT_BASE` without it) and
``RALPHD_DIST_SCHEDULE=<base>:<index>`` replays one schedule. Both are read **as this module is
imported** (`SETTINGS`), before the hermetic fixture drops every ``RALPHD_*`` name. A schedule that
fails raises `ScheduleFailed`, which names the base seed, the index, the steps and the command that
replays it.
"""

from __future__ import annotations

import hashlib
import os
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple

SEED_ENV = "RALPHD_DIST_SEED"
SCHEDULE_ENV = "RALPHD_DIST_SCHEDULE"
DEFAULT_BASE = 1

NODES: tuple[str, ...] = ("node-a", "node-b")
RUNS: tuple[str, ...] = ("run-1", "run-2", "run-3")

# F.1's step alphabet
STEPS: tuple[str, ...] = (
    "cut",
    "stall",
    "blackhole",
    "half_close",
    "restore",
    "reconnect",
    "kill_controller_at",
    "kill_controller",
    "kill_worker",
    "kill_launcher",
    "kill_engine",
    "detach_engine",
    "take_lock",
    "release_lock",
    "truncate_source",
    "duplicate_frame",
    "duplicate_ack",
    "reorder_frame",
    "reorder_ack",
    "delay_frame",
    "delay_ack",
    "drop_frame",
    "drop_ack",
    "submit",
    "dispatch",
    "resume",
    "abort",
    "note",
    "retry",
    "retry_concurrent",
    "finish",
    "advance",
    "inject",
)

# where a process can be killed: the ledger's commits of D.2, and E.2's points of a launcher and of a
# worker beside it
COMMITS: tuple[str, ...] = (
    "submission", "assignment", "accept", "event", "binding", "completion", "verdict", "hold", "stop",
)
CONTROLLER_BARRIERS: tuple[str, ...] = tuple(f"{side}_{what}" for what in COMMITS for side in ("before", "after"))
LAUNCHER_BARRIERS: tuple[str, ...] = (
    "starting", "spawn", "spawned", "live", "exit_record", "exited", "unconfirmed", "decided",
)
WORKER_BARRIERS: tuple[str, ...] = ("before_start", "before_source", "before_mark", "in_decision")

DIRECTIONS: tuple[str, ...] = ("worker", "controller")
INJECTIONS: tuple[str, ...] = ("conflicting_event", "unknown_binding")
# how long a random schedule lets the clock run at one step, in seconds
ADVANCES: tuple[int, ...] = (1, 6, 20, 45)


class Step(NamedTuple):
    name: str
    args: tuple[Any, ...] = ()

    def __repr__(self) -> str:
        return f"{self.name}({', '.join(map(repr, self.args))})"


def step(name: str, *args: Any) -> Step:
    if name not in STEPS:
        raise ValueError(f"not a step of the alphabet: {name!r}")
    return Step(name, args)


class Schedule(NamedTuple):
    base: int
    index: int


@dataclass(frozen=True)
class Settings:
    base: int = DEFAULT_BASE
    replay: Schedule | None = None


def read_settings(environ: Mapping[str, str]) -> Settings:
    """What `SEED_ENV` and `SCHEDULE_ENV` ask for. A value that is not one raises `ValueError`: a
    replay that was mistyped must not pass as the default schedules."""
    base = int(environ[SEED_ENV]) if environ.get(SEED_ENV) else DEFAULT_BASE
    text = environ.get(SCHEDULE_ENV)
    if not text:
        return Settings(base)
    first, colon, second = text.partition(":")
    if not colon:
        raise ValueError(f"{SCHEDULE_ENV} is <base>:<index>, not {text!r}")
    replay = Schedule(int(first), int(second))
    return Settings(replay.base, replay)


SETTINGS = read_settings(os.environ)


def seed_of(base: int, index: int) -> int:
    """The seed of schedule `index` of the base seed `base`."""
    return int.from_bytes(hashlib.sha256(f"{base}:{index}".encode("ascii")).digest()[:8], "big")


def replay_command(base: int, index: int, node: str) -> str:
    """The command that runs that schedule again; `node` is the pytest id that runs it."""
    return f"{SCHEDULE_ENV}={base}:{index} .venv/bin/python -m pytest -q '{node}'"


class ScheduleFailed(AssertionError):
    def __init__(self, schedule: Schedule, steps: Sequence[Step], node: str, why: str) -> None:
        listed = "\n".join(f"  {number}. {one!r}" for number, one in enumerate(steps))
        super().__init__(
            f"schedule failed: base seed {schedule.base}, index {schedule.index}\n"
            f"{why}\n"
            f"steps run:\n{listed}\n"
            f"replay: {replay_command(schedule.base, schedule.index, node)}"
        )
        self.schedule = schedule
        self.steps = tuple(steps)


# how often a random schedule takes each step, where that is not once
_WEIGHTS: Mapping[str, int] = {
    "reconnect": 8, "restore": 4, "submit": 6, "dispatch": 2, "finish": 5, "advance": 5, "note": 3, "retry": 2,
}


def draw_step(chance: random.Random) -> Step:
    """One step with its arguments, all drawn from `chance`."""
    [name] = chance.choices(STEPS, weights=[_WEIGHTS.get(one, 1) for one in STEPS])
    node, run = chance.choice(NODES), chance.choice(RUNS)
    if name in ("cut", "duplicate_frame", "duplicate_ack", "reorder_frame", "reorder_ack",
                "delay_frame", "delay_ack", "drop_frame", "drop_ack"):
        return step(name, node)
    if name in ("stall", "blackhole", "half_close"):
        return step(name, node, chance.choice(DIRECTIONS))
    if name == "restore":
        return step(name, None)
    if name == "reconnect":
        return step(name, tuple(chance.sample(NODES, len(NODES))))
    if name == "kill_controller_at":
        return step(name, chance.choice(CONTROLLER_BARRIERS))
    if name == "kill_worker":
        return step(name, node, chance.choice((None, *WORKER_BARRIERS)))
    if name == "kill_launcher":
        return step(name, node, chance.choice((None, *LAUNCHER_BARRIERS)))
    if name in ("take_lock", "release_lock"):
        return step(name, run, node)
    if name == "submit":
        return step(name, run, chance.choice((None, *NODES)), chance.random() < 0.3)
    if name in ("kill_engine", "detach_engine", "truncate_source", "resume", "abort", "note", "finish"):
        return step(name, run)
    if name == "advance":
        return step(name, chance.choice(ADVANCES))
    if name == "inject":
        return step(name, chance.choice(INJECTIONS), run)
    return step(name)


def draw(schedule: Schedule, length: int) -> list[Step]:
    """The `length` steps of a schedule."""
    chance = random.Random(seed_of(*schedule))
    return [draw_step(chance) for _ in range(length)]
