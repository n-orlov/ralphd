"""Seeded fault schedules (PRD F.1): the step alphabet, the seeds and the replay.

A schedule is a list of `Step`s that `ralphd.testing.distfake.driver` executes. Its seed derives from
a base seed and its index by `seed_of`:

    the first 8 bytes, big-endian, of the SHA-256 of the ASCII text "<base>:<index>"

``RALPHD_DIST_SEED`` sets the base seed (`DEFAULT_BASE` without it) and
``RALPHD_DIST_SCHEDULE=<base>:<index>`` replays one schedule. Both are read **as this module is
imported** (`SETTINGS`), before the hermetic fixture drops every ``RALPHD_*`` name. A schedule that
fails raises `ScheduleFailed`, which names the base seed, the index, the steps and the command that
replays it.

**The mix is stratified.** Of the `count` schedules of a run, `contradictions(count)` are contradiction
schedules, spread evenly over the indexes; `ordinal_of` numbers them and `planting` is the fixed table
from that number. The kinds (`INJECTIONS`, the refusal matrix's rows 11 to 15 and 17 to 30) go
round-robin. Two in every twenty, of the first 220, plant a second kind in the same manifest, its
neighbour in `ENTRY_KINDS`: one the first kind then the second, the next the other way round, and the
manifest's entries carry the evidence in that order. A contradiction schedule begins with the
reachable `prefix` of its planting, which leaves no launch authority for its runs outstanding, and the
`inject` that delivers the evidence; the rest of its steps are drawn as any schedule's.

**The coverage table** serves F.1's quotas (`ralphd.testing.distfake.quotas`), which steps drawn alone
do not meet in every window of `WINDOW` consecutive indexes. Seven of the other schedules of each window,
every second one from the first, begin with a scenario of `SCENARIOS`, the four in turn; the rest of
their steps are drawn too. `coverage` is the table.
"""

from __future__ import annotations

import hashlib
import math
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
# one more for the coverage table, never drawn: a command's ``begin`` is durable and nothing of it is done
AFTER_BEGIN = "after_begin"

DIRECTIONS: tuple[str, ...] = ("worker", "controller")
# the injectable kinds whose evidence is one entry of a manifest, so that the evidence of two of them comes
# in either order: the neighbours the two-kind schedules plant together are stops and holds, both ways
ENTRY_KINDS: tuple[str, ...] = (
    "execution_mismatch",  # D.3 row 27
    "unknown_assignment",  # 12
    "unknown_binding",  # 14
    "command_conflict",  # 30
    "completion_unproven",  # 22
    "launch_ambiguous",  # 26
    "unknown_run",  # 17
    "conflicting_copy",  # 18
    "rolled_back_record",  # 24
    "completion_conflict",  # 21
    "command_unproven",  # 29
    "foreign_lock",  # 19
)
# every injectable kind, one per row of D.3 from 11 to 30 but 16, in the order the mix goes round them. The
# evidence of these last seven has a place of its own in a manifest, or is what the manifest lacks
INJECTIONS: tuple[str, ...] = (
    *ENTRY_KINDS,
    "gen_ahead",  # 11
    "history_conflict",  # 20
    "watermark_ahead",  # 13
    "holder_record_missing",  # 23
    "catalogue_mismatch",  # 15
    "stale_epoch_live",  # 25
    "history_unavailable",  # 28
)
# the kinds whose evidence stops the controller; every other holds a run
STOP_KINDS: frozenset[str] = frozenset(
    {"gen_ahead", "unknown_assignment", "watermark_ahead", "unknown_binding", "catalogue_mismatch"}
)
# the causes one of which a kind must raise: its own name, where D.3 does not say otherwise
REQUIRED: Mapping[str, frozenset[str]] = {
    **{kind: frozenset({kind}) for kind in INJECTIONS},
    "foreign_lock": frozenset(
        {"unknown_run", "conflicting_copy", "unexplained_lock", "execution_mismatch", "holder_record_missing"}
    ),
    "rolled_back_record": frozenset({"completion_conflict", "live_after_verdict"}),
}
# the run no schedule submits, which a manifest the driver alters names for an unknown one
UNKNOWN_RUN = "run-9"
# how many schedules the suite of F.1 runs
SCHEDULE_COUNT = 300
# how many consecutive indexes F.1's coverage quotas count over
WINDOW = 20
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


# ---- the mix -----------------------------------------------------------------------------------------


def contradictions(count: int) -> int:
    """How many of `count` schedules are contradiction schedules."""
    return min(count, max(math.ceil(count / 4), 100))


def ordinal_of(index: int, count: int = SCHEDULE_COUNT) -> int | None:
    """The number of schedule `index` among the contradiction schedules of `count`, or ``None`` when it
    is not one. An index past `count`, as a replay may name, reads as one below it."""
    share, index = contradictions(count), index % count
    before = index * share // count
    return before if (index + 1) * share // count > before else None


class Planting(NamedTuple):
    """What one contradiction schedule plants: its kinds in the order the manifest takes them, each of
    its run, and the node that reports them. `variant` picks between two ways a kind can come about."""

    kinds: tuple[str, ...]
    runs: tuple[str, ...]
    node: str
    variant: int


def planting(ordinal: int) -> Planting:
    """The fixed table: what contradiction schedule `ordinal` plants."""
    round_, first = divmod(ordinal, len(INJECTIONS))
    node, run = NODES[ordinal % len(NODES)], round_ % len(RUNS)
    named = [INJECTIONS[first]]
    twentieth = ordinal % 20
    if twentieth in (0, 1):  # a pair of neighbours, then the same pair the other way round
        pair = ENTRY_KINDS[ordinal // 20:][:2]
        if len(pair) == 2:
            named = list(pair if twentieth == 0 else reversed(pair))
    runs = tuple(RUNS[(run + one) % len(RUNS)] for one in range(len(named)))
    return Planting(tuple(named), runs, node, round_ % 2)


def other_node(node: str) -> str:
    return NODES[(NODES.index(node) + 1) % len(NODES)]


def _reachable(kind: str, run: str, plan: Planting) -> list[Step]:
    """The steps that bring `run` to where `kind` can be planted, its launch authority spent."""
    single = len(plan.kinds) == 1
    away = kind == "conflicting_copy" or (kind == "foreign_lock" and single and plan.variant == 1)
    submit = step("submit", run, other_node(plan.node) if away else plan.node, False)
    if kind == "unknown_run":
        return []
    if kind in ("completion_conflict", "foreign_lock", "rolled_back_record"):
        return [submit, step("finish", run)]
    if kind == "command_conflict" or (kind == "command_unproven" and single):
        return [submit, step("note", run)]
    if kind == "stale_epoch_live":  # a failed first epoch, to be resumed
        return [submit, step("kill_engine", run), step("advance", 1)]
    return [submit]


def prefix(plan: Planting) -> list[Step]:
    """The steps a contradiction schedule begins with, the `inject` of its planting last."""
    steps = [one for kind, run in zip(plan.kinds, plan.runs) for one in _reachable(kind, run, plan)]
    arguments: list[Any] = [plan.kinds[0], plan.runs[0], plan.node]
    for kind, run in zip(plan.kinds[1:], plan.runs[1:]):
        arguments += [kind, run]
    return [*steps, step("inject", *arguments)]


# ---- the coverage table ------------------------------------------------------------------------------

_BOTH = step("reconnect", NODES)
_RESTORE = step("restore", None)
# a cut that stands while the clock passes a heartbeat deadline, and the link back
_LONG_CUT = (step("cut", "node-a"), step("advance", 20), _RESTORE, _BOTH)
_WORKER_AGAIN = (step("kill_worker", "node-a", None), _BOTH)
_SCENARIOS: Mapping[str, tuple[Step, ...]] = {
    # a long cut, two deaths of a worker whose engine lives, five links of its node, a launcher's death,
    # and an engine that ends while its node is cut off
    "severed": (
        step("submit", "run-1", "node-a", False),
        *_LONG_CUT,
        *_WORKER_AGAIN,
        *_WORKER_AGAIN,
        step("kill_launcher", "node-a", None),
        step("cut", "node-a"),
        step("finish", "run-1"),
        *_LONG_CUT[1:],
    ),
    # a controller's death, a command delivered twice, two commands retried at once, and an engine's last
    # frames reordered
    "retried": (
        step("submit", "run-2", "node-b", False),
        step("kill_controller"),
        _BOTH,
        step("duplicate_frame", "node-b"),
        step("note", "run-2"),
        step("note", "run-2"),
        step("retry"),
        step("retry_concurrent"),
        step("reorder_frame", "node-b"),
        step("finish", "run-2"),
        step("advance", 6),
    ),
    # a long cut and a worker's death, a command lost as the last frame of its link, an abort and a resume
    "resumed": (
        step("submit", "run-3", "node-a", False),
        *_LONG_CUT,
        *_WORKER_AGAIN,
        step("drop_frame", "node-a"),
        step("note", "run-3"),
        step("advance", 6),
        step("retry"),
        step("abort", "run-3"),
        step("advance", 6),
        step("resume", "run-3"),
    ),
    # three runs at once, and a worker's death between a command's `begin` and the engine, with the
    # controller's death before the answer
    "unfinished": (
        step("submit", "run-1", "node-a", False),
        step("submit", "run-2", "node-b", False),
        step("submit", "run-3", "node-a", False),
        step("kill_worker", "node-a", AFTER_BEGIN),
        step("note", "run-1"),
        step("kill_controller"),
        _BOTH,
    ),
}
SCENARIOS: tuple[str, ...] = tuple(_SCENARIOS)
# a schedule's place among those of its window that are no contradiction schedules -> its scenario
_TABLE: Mapping[int, str] = {place: SCENARIOS[at % len(SCENARIOS)] for at, place in enumerate(range(0, 14, 2))}


def scenario_steps(scenario: str) -> list[Step]:
    """The steps a schedule of `scenario` begins with."""
    return list(_SCENARIOS[scenario])


def coverage(index: int, count: int = SCHEDULE_COUNT) -> str | None:
    """The scenario schedule `index` of `count` begins with, or ``None``."""
    index %= count
    if ordinal_of(index, count) is not None:
        return None
    start = index - index % WINDOW
    return _TABLE.get(sum(ordinal_of(one, count) is None for one in range(start, index)))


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
        kind = chance.choice(INJECTIONS)
        if chance.random() < 0.8:
            return step(name, kind, run)
        second = chance.choice([one for one in RUNS if one != run])
        return step(name, kind, run, node, chance.choice(INJECTIONS), second)
    return step(name)


def draw(schedule: Schedule, length: int, count: int = SCHEDULE_COUNT) -> list[Step]:
    """The `length` steps of a schedule, one of `count`; a contradiction schedule begins with the
    `prefix` of its planting, one of the coverage table with its scenario."""
    chance = random.Random(seed_of(*schedule))
    ordinal = ordinal_of(schedule.index, count)
    if ordinal is not None:
        begun = prefix(planting(ordinal))
    else:
        scenario = coverage(schedule.index, count)
        begun = [] if scenario is None else scenario_steps(scenario)
    return begun + [draw_step(chance) for _ in range(length - len(begun))]
