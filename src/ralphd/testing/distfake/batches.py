"""The schedules of PRD F.1 and the states they are drained from: the items of the gate, one drain each,
the two earlier states a schedule is drained from, one schedule run with one of its drains, and the
exhaustive set, whose schedules are drained from every state they visit.

The gate's items are `gate_items`: each of the `schedule.SCHEDULE_COUNT` schedules with each of its
`DRAINS`, from its last state and from the two drawn earlier ones. The three items of one schedule are in
one of the `MODULES` test modules. The composition of the real parts is the caller's: it is handed over as
`compose(directory, patch, schedule)`.

The exhaustive set is schedule 0 and the contradiction schedules of ordinals 0 to 18. The states of one
of them are shared among `EXHAUSTIVE[index]` test items by `state_slice`, and the items run
`ITEMS_A_MODULE` to a module (`check_states`).
"""

from __future__ import annotations

import hashlib
import random
import shutil
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, NamedTuple

from ralphd.testing.distfake import schedule as scheduling
from ralphd.testing.distfake.drain import drain, reach
from ralphd.testing.distfake.driver import Driver, ProcessDied

# the three drains of a schedule: from its last state, and from the first and the second drawn state
DRAINS: tuple[str, ...] = ("last", "drawn1", "drawn2")
# 10 schedules to a module: its items run one after another on one worker, and the whole of it stays
# well under half its lane's limit on a CI agent that runs at less than half the usual speed
MODULES = 30
STEPS = 30  # of one schedule
# a schedule of the exhaustive set -> the items that share its states, about 30 states to an item at most
EXHAUSTIVE: dict[int, int] = {
    0: 5, 2: 4, 5: 7, 8: 5, 11: 6, 14: 4, 17: 3, 20: 7, 23: 5, 26: 10,
    29: 5, 32: 4, 35: 4, 38: 4, 41: 5, 44: 6, 47: 6, 50: 6, 53: 5, 56: 6,
}
ITEMS_A_MODULE = 3


def gate_items() -> list[tuple[int, int]]:
    """The items of the gate, in order, each (index, drain): a drain is a position in `DRAINS`."""
    return [(index, drain) for index in range(scheduling.SCHEDULE_COUNT) for drain in range(len(DRAINS))]


def module_indexes(module: int) -> range:
    """The schedules whose items test module `module` of the gate runs."""
    if not 0 <= module < MODULES:
        raise ValueError(f"there is no module {module}")
    count = scheduling.SCHEDULE_COUNT
    return range(module * count // MODULES, (module + 1) * count // MODULES)


def module_of(index: int) -> int:
    return next(module for module in range(MODULES) if index in module_indexes(module))


def module_gate_items(module: int) -> list[tuple[int, int]]:
    """The items that test module `module` of the gate runs."""
    return [(index, drain) for index in module_indexes(module) for drain in range(len(DRAINS))]


def gate_id(index: int, drain: int) -> str:
    return f"s{index:03d}-{DRAINS[drain]}"


def drawn_states(base: int, index: int, first: int, last: int) -> list[int]:
    """The two earlier states that schedule `index` of `base` is drained from, in order: two different
    transitions of ``range(first, last)``, from the initial state `first` to the one before the last.

    Their stream is seeded by the first 8 bytes, big-endian, of the SHA-256 of the ASCII text
    ``drains:<base>:<index>``, apart from the stream that draws the schedule's steps."""
    seed = hashlib.sha256(f"drains:{base}:{index}".encode("ascii")).digest()[:8]
    return sorted(random.Random(int.from_bytes(seed, "big")).sample(range(first, last), 2))


def exhaustive_indexes() -> list[int]:
    """Schedule 0 and the contradiction schedules of ordinals 0 to 18, one for each injected kind."""
    ordinals = {scheduling.ordinal_of(index): index for index in range(scheduling.SCHEDULE_COUNT)}
    return [0, *(ordinals[ordinal] for ordinal in range(len(scheduling.INJECTIONS)))]


def state_slice(first: int, last: int, part: int, parts: int) -> range:
    """The states that item `part` (from 0) of `parts` drains, of those from `first` to `last`: every
    `parts`-th one. The `parts` slices hold each state exactly once, however many there are."""
    if not 0 <= part < parts:
        raise ValueError(f"there is no part {part} of {parts}")
    return range(first + part, last + 1, parts)


def state_items() -> list[tuple[int, int, int]]:
    """The items of the exhaustive set, in order, each (index, part, parts)."""
    return [(index, part, parts) for index, parts in EXHAUSTIVE.items() for part in range(parts)]


def states_modules() -> int:
    return -(-len(state_items()) // ITEMS_A_MODULE)


def module_items(module: int) -> list[tuple[int, int, int]]:
    """The items that test module `module` of the exhaustive set runs."""
    if not 0 <= module < states_modules():
        raise ValueError(f"there is no module {module}")
    return state_items()[module * ITEMS_A_MODULE:(module + 1) * ITEMS_A_MODULE]


def item_id(index: int, part: int, parts: int) -> str:
    return f"s{index:02d}-{part + 1}of{parts}"


class _Drivers:
    """The drivers of one schedule, each new and closed after its use, and the report of what fails in
    one. `ran` is the steps the latest has begun, `drawn` the earlier states drawn, if any were."""

    def __init__(
        self,
        compose: Callable[[Path, Callable[..., None], scheduling.Schedule], Driver],
        context: Callable[[], AbstractContextManager[Any]],
        directory: Path,
        schedule: scheduling.Schedule,
        node: str,
        judged: Callable[[], Sequence[str]],
    ) -> None:
        self.compose, self.context, self.directory = compose, context, directory
        self.schedule, self.node, self.judged = schedule, node, judged
        self.ran: list[scheduling.Step] = []
        self.drawn: list[int] = []

    async def use(
        self, name: str, where: Callable[[], str], body: Callable[[Driver], Any], *, judging: bool = True
    ) -> None:
        """Start a driver in the directory `name` and hand it to `body`; without `judging` it asks no
        oracle."""
        (self.directory / name).mkdir(parents=True)
        at = 0  # the transition the driver stood at last
        try:
            with self.context() as patch:
                driver = self.compose(self.directory / name, patch.setattr, self.schedule)
                driver.synced = False  # no copy is read after a power loss
                driver.judging = judging
                try:
                    await driver.start()
                    await body(driver)
                finally:
                    at = driver.transitions
                    await driver.close()
            if problems := list(self.judged()):
                raise AssertionError("; ".join(problems))
        except (Exception, ProcessDied) as exc:
            drawn = f"; the earlier states drawn are {self.drawn}" if self.drawn else ""
            why = f"{where()}, at transition {at}{drawn}\n{type(exc).__name__}: {exc}"
            raise scheduling.ScheduleFailed(self.schedule, self.ran, self.node, why) from exc


class Drained(NamedTuple):
    """One item that held: its schedule's initial and last transition, the earlier states drawn, the
    state it drained from and the transitions of that drain."""

    first: int
    last: int
    drawn: list[int]
    state: int
    length: int


async def check_drain(
    compose: Callable[[Path, Callable[..., None], scheduling.Schedule], Driver],
    context: Callable[[], AbstractContextManager[Any]],
    directory: Path,
    schedule: scheduling.Schedule,
    drain_of: int,
    node: str,
    *,
    watch: Callable[[Driver], Any] = lambda driver: None,
    judged: Callable[[], Sequence[str]] = lambda: (),
) -> Drained:
    """Run schedule `schedule` and drain it once: `drain_of` 0 from its last state, 1 and 2 from the
    first and the second of its two drawn states (`DRAINS`).

    No drain stands for another. The one from the last state is made by the driver that ran the
    schedule, which asks the oracles after every transition. A drawn state needs the schedule's count
    of states: a driver that asks no oracle runs the schedule to count them, and a new one reaches the
    state again, asking them after every transition. `context` gives a patcher that is undone on
    leaving, `watch` is told of a driver as its drain is about to begin and `judged` is asked after
    each driver what else was found against it. Any failure is a `ScheduleFailed` that says which state
    it was at and replays by the pytest id `node`.
    """
    if not 0 <= drain_of < len(DRAINS):
        raise ValueError(f"there is no drain {drain_of}")
    steps = scheduling.draw(schedule, STEPS)
    drivers = _Drivers(compose, context, directory, schedule, node, judged)
    lengths: list[int] = []
    states: list[int] = []  # first and last, once the schedule has run

    async def drained(driver: Driver) -> None:
        watch(driver)
        lengths.append(len(await drain(driver, prefix=drivers.ran)))

    async def run(driver: Driver) -> None:
        first = driver.transitions
        for one in steps:
            drivers.ran.append(one)
            await driver.apply(one)
        states.extend((first, driver.transitions))
        drivers.drawn = drawn_states(*schedule, *states)

    if not drain_of:
        async def whole(driver: Driver) -> None:
            await run(driver)
            await drained(driver)

        def of_the_whole() -> str:
            return f"in the drain from the last state, {states[1]}" if states else "as the schedule ran"

        await drivers.use("whole", of_the_whole, whole)
        state = states[1]
    else:
        await drivers.use("count", lambda: "as the schedule ran to count its states", run, judging=False)
        state = drivers.drawn[drain_of - 1]

        async def earlier(driver: Driver) -> None:
            drivers.ran.clear()
            drivers.ran.extend(await reach(driver, steps, state))
            await drained(driver)

        def of_it() -> str:
            return f"in the drain from state {state} (the last state is {states[1]})"

        await drivers.use(f"state-{state}", of_it, earlier)
    first, last = states
    return Drained(first, last, drivers.drawn, state, lengths[0])


class Sliced(NamedTuple):
    """One item that held: its schedule's initial and last transition, and for each state it drained the
    transitions of that drain."""

    first: int
    last: int
    lengths: dict[int, int]


async def check_states(
    compose: Callable[[Path, Callable[..., None], scheduling.Schedule], Driver],
    context: Callable[[], AbstractContextManager[Any]],
    directory: Path,
    schedule: scheduling.Schedule,
    node: str,
    part: int,
    parts: int,
    *,
    watch: Callable[[Driver], Any] = lambda driver: None,
) -> Sliced:
    """Run schedule `schedule`, which counts its states, and drain it from each state of its
    `state_slice` `part` of `parts`.

    No drain stands for another: the last state is drained by the driver that ran the schedule, and
    every other state is reached again by a new driver. `context`, `watch` and `node` are those of
    `check_drain`, and so is the report of a failure. The directory of a driver that held is removed.
    """
    steps = scheduling.draw(schedule, STEPS)
    drivers = _Drivers(compose, context, directory, schedule, node, lambda: ())
    lengths: dict[int, int] = {}
    states: list[int] = []  # first and last, once the schedule has run

    async def drained(driver: Driver) -> None:
        watch(driver)
        state = driver.transitions
        lengths[state] = len(await drain(driver, prefix=drivers.ran))

    async def whole(driver: Driver) -> None:
        first = driver.transitions
        for one in steps:
            drivers.ran.append(one)
            await driver.apply(one)
        states.extend((first, driver.transitions))
        if driver.transitions in state_slice(*states, part, parts):
            await drained(driver)

    def of_the_whole() -> str:
        return f"in the drain from the last state, {states[1]}" if states else "as the schedule ran"

    await drivers.use("whole", of_the_whole, whole)
    shutil.rmtree(directory / "whole")
    first, last = states
    for state in state_slice(first, last, part, parts):
        if state == last:
            continue

        async def earlier(driver: Driver, state: int = state) -> None:
            drivers.ran.clear()
            drivers.ran.extend(await reach(driver, steps, state))
            await drained(driver)

        def of_it(state: int = state) -> str:
            return f"in the drain from state {state} (the last state is {last})"

        await drivers.use(f"state-{state}", of_it, earlier)
        shutil.rmtree(directory / f"state-{state}")
    return Sliced(first, last, lengths)
