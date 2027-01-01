"""`--init` (A.3) over stores that are there, with one operation that fails: while it reads them, which is
never taken for a store that is missing, and in each later step of a retry. An error on a file that is
open counts whatever it says, "not found" and that of closing it too. Here the retry is over a mark alone;
the retries of the rest of what is left: `test_dist_init_retry_faults.py` and
`test_dist_init_retry_faults_journal.py`.
"""

from __future__ import annotations

import errno
import os
import shutil
from pathlib import Path

import pytest

from ralphd.dist.store import classify as cls
from ralphd.dist.store import reading, startup
from ralphd.testing.distfake.faults import ON_AN_OPEN_FILE
from tests.component.distributed.test_dist_init import (
    FAILED,
    MIGRATIONS,
    NAMING,
    ROW,
    World,
    both_named,
    committed,
    one_behind,
    only_in_the_wal,
)
from tests.component.distributed.test_dist_init_retry import LEFT as UNFINISHED
from tests.component.distributed.test_dist_init_retry import left_by_the_first
from tests.component.distributed.test_dist_init_retry_named import LEFT as NAMED

# what is there -> how it comes about, and why an `--init` without a fault refuses it, if it does
THERE = {
    "both-stores-named": (both_named, None),
    "a-later-change": (
        lambda world: [both_named(world), committed(world.paths.catalogue, ROW)], startup.INIT_UNFINISHED),
    "a-change-only-in-the-wal": (
        lambda world: [both_named(world), only_in_the_wal(world.paths.catalogue, ROW)], startup.INIT_UNFINISHED),
    "a-change-only-in-the-wal-without-the-journal": (
        lambda world: [both_named(world), only_in_the_wal(world.paths.catalogue, ROW),
                       os.unlink(world.paths.journal)], startup.INIT_UNFINISHED),
    "finished-stores": (lambda world: world.init(), None),
    "one-behind": (lambda world: [world.init(), one_behind(world)], startup.ALREADY_INITIALISED),
    "a-catalogue-alone": (
        lambda world: [world.init(), os.unlink(world.paths.mark), os.unlink(world.paths.journal)],
        startup.ALREADY_INITIALISED),
}


def faults(steps: list[tuple[str, str]]) -> list[tuple[int, int]]:
    """Each step to fail, and with what: one on an open file also with "not found"."""
    return [(k, code) for k, (step, _) in enumerate(steps, 1)
            for code in ((errno.EIO, errno.ENOENT) if step in ON_AN_OPEN_FILE else (errno.EIO,))]


@pytest.mark.parametrize("what", THERE)
def test_a_failed_reading_is_no_missing_store_and_changes_nothing(tmp_path, agreeing_stores, what):
    make, refused_for = THERE[what]
    world = World(tmp_path)
    make(world)
    if what in ("a-change-only-in-the-wal-without-the-journal", "one-behind", "a-catalogue-alone"):
        agreeing_stores.damaged(world.paths.catalogue)
    held, ids = world.files(), world.ids()
    world.fs.begin()
    reading.read(world.paths, init=True, migrations=MIGRATIONS, fs=world.fs)
    steps = list(world.fs.steps)
    read = {name for name in held if ("close", name) in steps}
    assert read == {name for name in held if not name.endswith("-shm")}, "every store is read through the seam"
    for k, code in faults(steps):
        world.fs.begin()
        world.fs.broken, world.fs.broken_with = k, code
        with pytest.raises(FAILED):
            world.init()
        assert world.fs.steps[:k] == steps[:k]
        assert world.files() == held, f"{errno.errorcode[code]} at step {k} {steps[k - 1]}"
    if refused_for is None:
        world.finished(world.again(), ids)
        return
    with pytest.raises(startup.Refused) as refused:
        world.again()
    assert refused.value.reason == refused_for
    assert world.files() == held


@pytest.mark.parametrize("code", [errno.EIO, errno.ENOENT], ids=["EIO", "ENOENT"])
@pytest.mark.parametrize("nth", [1, 2], ids=["the-first-copy", "the-copy-for-the-last-entry"])
def test_a_catalogue_that_cannot_be_copied_is_unreadable(tmp_path, agreeing_stores, nth, code):
    world = World(tmp_path)
    world.init()
    one_behind(world)
    agreeing_stores.damaged(world.paths.catalogue)
    world.fs.begin()
    world.fs.fail_once("close", world.paths.catalogue, nth, code)
    found = reading.read(world.paths, init=False, migrations=MIGRATIONS, fs=world.fs)
    assert world.fs.failed is not None
    assert (found.catalogue.reason, found.catalogue.fits) == (cls.UNREADABLE, None)
    verdict = startup.decide(found)
    assert (verdict.reason, verdict.underneath) == (startup.CATALOGUE_UNUSABLE, cls.UNREADABLE)


# a second failure: each step of the retry that comes after the reading
LEFT = {**UNFINISHED, "both-stores-named": NAMED["both-stores-named"]}
SLICES = 16  # the points of one of them are dealt into this many items
# those of this module; the others are in the modules of the docstring
HERE = ("a-mark-alone",)


def a_step_that_fails(tmp_path, agreeing_stores, which: str, part: int) -> None:
    left = left_by_the_first(tmp_path / "left", LEFT[which])
    agreeing_stores.crashed(left.paths.catalogue)  # copied as it is, and never finished itself
    ids = left.ids()

    def over(name: str) -> World:
        shutil.copytree(left.root, tmp_path / name)
        world = World(Path(tmp_path / name))
        world.fs.begin()
        return world

    clean = over("clean")
    clean.finished(clean.init(), ids)
    steps = list(clean.fs.steps)
    after_reading = steps.index(("list_dir", "marks")) + 1
    points = [(k, code) for k, code in faults(steps) if k >= after_reading]
    assert len(points) > len(NAMING)
    for k, code in points[part::SLICES]:
        world = over(f"{k}-{code}")
        world.fs.broken, world.fs.broken_with = k, code
        with pytest.raises(FAILED):
            world.init()
        assert world.fs.steps[k - 1] == steps[k - 1]
        assert world.ids() == ids, f"{errno.errorcode[code]} at step {k} {steps[k - 1]}"
        world.finished(world.again(), ids)


@pytest.mark.parametrize("part", range(SLICES))
@pytest.mark.parametrize("which", HERE)
def test_a_retry_with_a_step_that_fails_is_finished_by_the_next(tmp_path, agreeing_stores, which, part):
    a_step_that_fails(tmp_path, agreeing_stores, which, part)


def test_every_retry_with_faults_has_its_module():
    from tests.component.distributed import test_dist_init_retry_faults as others
    from tests.component.distributed import test_dist_init_retry_faults_journal as journal

    assert [*HERE, *journal.HERE, *others.HERE] == list(LEFT)
