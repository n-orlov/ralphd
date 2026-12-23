"""The batched schedules of PRD F.1: which indexes a batch holds, the two earlier states a schedule is
drained from, and one schedule run with its three drains.

Batch `b` holds the indexes ``[b * BATCH_SIZE, (b + 1) * BATCH_SIZE)`` of the `schedule.SCHEDULE_COUNT`
schedules, and the batches are spread over `MODULES` test modules. The composition of the real parts is
the caller's: it is handed over as `compose(directory, patch, schedule)`.
"""

from __future__ import annotations

import hashlib
import random
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, NamedTuple

from ralphd.testing.distfake import schedule as scheduling
from ralphd.testing.distfake.drain import drain, reach
from ralphd.testing.distfake.driver import Driver, ProcessDied

BATCH_SIZE = 4
MODULES = 10
STEPS = 30  # of one schedule


def batch_count() -> int:
    count, left = divmod(scheduling.SCHEDULE_COUNT, BATCH_SIZE)
    assert not left, "the batches do not hold every schedule"
    return count


def indexes(batch: int) -> range:
    return range(batch * BATCH_SIZE, (batch + 1) * BATCH_SIZE)


def module_batches(module: int) -> range:
    """The batches that test module `module` runs."""
    if not 0 <= module < MODULES:
        raise ValueError(f"there is no module {module}")
    count = batch_count()
    return range(module * count // MODULES, (module + 1) * count // MODULES)


def module_of(batch: int) -> int:
    return next(module for module in range(MODULES) if batch in module_batches(module))


def batch_id(batch: int) -> str:
    return f"batch{batch:02d}"


def chosen(batch: int, replay: scheduling.Schedule | None) -> Sequence[int]:
    """The indexes a batch runs: the replayed one alone where the batch holds it."""
    held = indexes(batch)
    return [replay.index] if replay is not None and replay.index in held else held


def drawn_states(base: int, index: int, first: int, last: int) -> list[int]:
    """The two earlier states that schedule `index` of `base` is drained from, in order: two different
    transitions of ``range(first, last)``, from the initial state `first` to the one before the last.

    Their stream is seeded by the first 8 bytes, big-endian, of the SHA-256 of the ASCII text
    ``drains:<base>:<index>``, apart from the stream that draws the schedule's steps."""
    seed = hashlib.sha256(f"drains:{base}:{index}".encode("ascii")).digest()[:8]
    return sorted(random.Random(int.from_bytes(seed, "big")).sample(range(first, last), 2))


class Checked(NamedTuple):
    """One schedule that held: its initial and last transition, the earlier states drawn, and the
    transitions of the three drains, the one from the last state first."""

    first: int
    last: int
    drawn: list[int]
    lengths: list[int]


async def check_schedule(
    compose: Callable[[Path, Callable[..., None], scheduling.Schedule], Driver],
    context: Callable[[], AbstractContextManager[Any]],
    directory: Path,
    schedule: scheduling.Schedule,
    node: str,
    *,
    watch: Callable[[Driver], Any] = lambda driver: None,
    judged: Callable[[], Sequence[str]] = lambda: (),
) -> Checked:
    """Run schedule `schedule` and drain it from its last state, then from each of its two drawn states.

    No drain stands for another: the one from the last state is made by the driver that ran the
    schedule, and each earlier state is reached again by a new driver. `context` gives a patcher that
    is undone on leaving, `watch` is told of a driver as its drain is about to begin and `judged` is
    asked after each driver what else was found against it. Any failure is a `ScheduleFailed` that
    says which state it was at and replays by the pytest id `node`.
    """
    steps = scheduling.draw(schedule, STEPS)
    ran: list[scheduling.Step] = []
    lengths: list[int] = []
    states: list[int] = []  # first, last and the drawn ones, as they become known

    async def driven(name: str, where: Callable[[], str], use: Callable[[Driver], Any]) -> None:
        (directory / name).mkdir(parents=True)
        at = 0  # the transition the driver stood at last
        try:
            with context() as patch:
                driver = compose(directory / name, patch.setattr, schedule)
                driver.synced = False  # no copy is read after a power loss
                try:
                    await driver.start()
                    await use(driver)
                finally:
                    at = driver.transitions
                    await driver.close()
            if problems := list(judged()):
                raise AssertionError("; ".join(problems))
        except (Exception, ProcessDied) as exc:
            drains = f"; the earlier states drawn are {states[2:]}" if states[2:] else ""
            why = f"{where()}, at transition {at}{drains}\n{type(exc).__name__}: {exc}"
            raise scheduling.ScheduleFailed(schedule, ran, node, why) from exc

    async def drained(driver: Driver, begun: Sequence[scheduling.Step]) -> None:
        watch(driver)
        lengths.append(len(await drain(driver, prefix=begun)))

    async def whole(driver: Driver) -> None:
        first = driver.transitions
        for one in steps:
            ran.append(one)
            await driver.apply(one)
        states.extend((first, driver.transitions))
        states.extend(drawn_states(*schedule, *states))
        await drained(driver, steps)

    def of_the_whole() -> str:
        return f"in the drain from the last state, {states[1]}" if states else "as the schedule ran"

    await driven("whole", of_the_whole, whole)
    first, last, *drawn = states
    for state in drawn:
        async def earlier(driver: Driver, state: int = state) -> None:
            ran.clear()
            ran.extend(await reach(driver, steps, state))
            await drained(driver, ran)

        def of_it(state: int = state) -> str:
            return f"in the drain from state {state} (the last state is {last})"

        await driven(f"state-{state}", of_it, earlier)
    return Checked(first, last, drawn, lengths)
