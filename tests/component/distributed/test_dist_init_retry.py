"""A retry of `--init` (A.3) over an unfinished store, interrupted a second time at each of its steps: the
`--init` after it ends as one without a kill, with the same two ids. Here over a mark alone, the retry
killed. Each store and each loss has its module, `test_dist_init_retry_*.py`, and
`test_every_retry_has_its_module` holds the list.
"""

from __future__ import annotations

import itertools
import sys
from pathlib import Path

import pytest

from ralphd.dist.store import mark
from ralphd.testing.distfake.crashes import LOST
from tests.component.distributed.test_dist_init import (
    CATALOGUE_TEMP,
    JOURNAL_TEMP,
    NAMING,
    STEPS,
    World,
)


def step(operation: str, path: str) -> int:
    return STEPS.index((operation, path)) + 1


def with_side_files(world: World) -> None:
    """Beside the catalogue's temporary file, what a kill inside SQLite leaves."""
    temporary, = (world.root / "state").glob(".catalogue-init.*.tmp")
    for suffix in ("-wal", "-shm", "-journal"):
        Path(f"{temporary}{suffix}").write_bytes(b"left")


# what the first `--init` left of an unfinished store: the step at which it was killed, and what else is there
LEFT = {
    "a-mark-alone": (NAMING[1], None),
    "the-journals-temporary-file": (step("write", JOURNAL_TEMP), None),
    "the-catalogues-temporary-and-side-files": (step("open_append", CATALOGUE_TEMP), with_side_files),
}
# the second interruption: a kill, or a power loss
LOSSES = {"killed": None, "power-lost": LOST}
SLICES = 16  # the points of a retry are dealt into this many items
# what this module runs
WHICHES, LOSSES_HERE = ("a-mark-alone",), ("killed",)


def left_by_the_first(root: Path, left: tuple) -> World:
    k, more = left
    root.mkdir()
    world = World(root)
    world.killed(k)
    if more is not None:
        more(world)
    return world


def interrupted_at_each_step(root: Path, left: tuple, loss, part: int) -> None:
    """Interrupt the retry over `left` before each of its steps, and after the last, the one before the
    answer; of these points the `part`-th of `SLICES`."""
    clean = left_by_the_first(root / "clean", left)
    ids = clean.ids()
    assert ids is not None and clean.mark().state in (mark.INITIALISING, mark.READY)
    clean.finished(clean.again(), ids)
    steps = list(clean.fs.steps)
    points = [*((k, True) for k in range(1, len(steps) + 1)), (len(steps), False)]
    for k, before in points[part::SLICES]:
        world = left_by_the_first(root / f"{k}-{before}", left)
        ids = world.ids()
        world.killed(k, before, loss)
        assert world.fs.steps[k - 1] == steps[k - 1]
        # the mark, which was durable or which the retry made durable first, keeps its ids
        assert world.ids() == ids, f"{'before' if before else 'after'} step {k} {steps[k - 1]}"
        world.finished(world.again(), ids)


def retries(whiches: tuple[str, ...], losses: tuple[str, ...]):
    """The marks of the test of one module: `whiches` of what is left, under `losses`, in every slice."""

    def mark_the(test):
        test = pytest.mark.parametrize("which", whiches)(test)
        test = pytest.mark.parametrize("loss", [LOSSES[name] for name in losses], ids=losses)(test)
        return pytest.mark.parametrize("part", range(SLICES))(test)

    return mark_the


@retries(WHICHES, LOSSES_HERE)
def test_a_retry_that_is_interrupted_at_each_step_is_finished_by_the_next(tmp_path, which, loss, part):
    interrupted_at_each_step(tmp_path, LEFT[which], loss, part)


def test_every_retry_has_its_module():
    from tests.component.distributed import test_dist_init_retry_catalogue as catalogue
    from tests.component.distributed import (
        test_dist_init_retry_catalogue_power_lost as catalogue_lost,
    )
    from tests.component.distributed import test_dist_init_retry_journal as journal
    from tests.component.distributed import test_dist_init_retry_mark_power_lost as mark_lost
    from tests.component.distributed import test_dist_init_retry_named as named
    from tests.component.distributed import test_dist_init_retry_named_power_lost as named_lost
    from tests.component.distributed import test_dist_init_retry_renamed as renamed

    modules = (sys.modules[__name__], mark_lost, journal, catalogue, catalogue_lost, named, named_lost, renamed)
    run = [pair for one in modules for pair in itertools.product(one.WHICHES, one.LOSSES_HERE)]
    assert sorted(run) == sorted(itertools.product([*LEFT, *named.LEFT], LOSSES))
