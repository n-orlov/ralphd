"""The start table (P.3) on real files, through the controller's command: what its refusals leave. The
table: `test_startup_table.py`; its row 0: `test_startup_table_row0.py`.
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec
from ralphd.dist.store import journal, mark, startup
from tests.component.distributed.test_dist_init import (
    ROW,
    World,
    committed,
    one_behind,
    only_in_the_wal,
)
from tests.component.distributed.test_startup_table import (
    FORMS,
    OTHER,
    TORN,
    OnFiles,
    append,
    catalogue_of_version,
    id_of,
    journal_bytes,
    mark_as,
    with_wal_and_shm,
)

pytestmark = pytest.mark.component


def rewrite_mark(world: World, **changes) -> None:
    mark.replace(world.paths.mark, dataclasses.replace(world.mark(), **changes))


def one_more_entry(world: World) -> bytes:
    """The line of an entry that follows the journal's last good one."""
    last = journal.read(world.paths.journal).entries[-1]
    return journal.encode(last.position + 1, last.digest, 99, [], [])[1]


def newer_entry(world: World) -> None:
    last = journal.read(world.paths.journal).entries[-1]
    body = {"position": last.position + 1, "previous": last.digest, "format": 2, "clock": 2}
    body["digest"] = hashlib.sha256(codec.canonical_dumps(body)).hexdigest()
    append(world, codec.canonical_dumps(body) + b"\n")


def two_past(world: World) -> None:
    """A journal of three entries under a mark that counts them, and the catalogue at the first."""
    for _ in range(2):
        append(world, one_more_entry(world))
    third = journal.read(world.paths.journal).entries[-1]
    rewrite_mark(world, entries=3, digest=third.digest)


def bad_middle(world: World) -> None:
    one_behind(world)
    first, second = journal_bytes(world).splitlines(keepends=True)
    Path(world.paths.journal).write_bytes(first + b"rubbish\n" + second)


def cut_to_one(world: World) -> None:
    one_behind(world)
    Path(world.paths.journal).write_bytes(journal_bytes(world).splitlines(keepends=True)[0])


def a_wal_alone(world: World) -> None:
    os.unlink(world.paths.mark)
    os.unlink(world.paths.journal)
    os.rename(world.paths.catalogue, f"{world.paths.catalogue}-wal")


def of_a1(world: World) -> None:
    catalogue_of_version(world, 1)
    os.unlink(world.paths.mark)
    os.unlink(world.paths.journal)


def meta(column: str, value: str):
    return lambda world: committed(world.paths.catalogue, f"UPDATE catalogue_meta SET {column} = {value}")


# name: how it comes about over finished stores, the row, the reason of a start and of the offline tool,
# and of `--init` (None: `--init` does not refuse it)
AI, IU = startup.ALREADY_INITIALISED, startup.INIT_UNFINISHED


ON_FILES = {
    "mark-unreadable": (lambda w: os.truncate(w.paths.mark, 7), 0, "mark_unreadable", "mark_unreadable"),
    "mark-newer": (lambda w: mark_as(w, format=2), 0, "mark_newer_schema", "mark_newer_schema"),
    "init-unfinished": (lambda w: mark_as(
        w, state=mark.INITIALISING, entries=0, digest=None, catalogue=id_of(w)), 1, IU, None),
    "init-unfinished-and-changed": (lambda w: [
        mark_as(w, state=mark.INITIALISING, entries=0, digest=None, catalogue=id_of(w)),
        committed(w.paths.catalogue, ROW)], 1, IU, IU),
    "upgrade-of-another-journal": (lambda w: mark_as(
        w, state=mark.UPGRADING, entries=0, digest=None, journal=OTHER), 2, "upgrade_unfinished",
        "upgrade_unfinished"),
    "a-wal-alone": (a_wal_alone, 3, "not_initialised", AI),
    "a1-catalogue": (of_a1, 3, "mark_missing", AI),
    "catalogue-alone": (lambda w: [os.unlink(w.paths.mark), os.unlink(w.paths.journal)], 3, "mark_missing", AI),
    "journal-missing": (lambda w: os.unlink(w.paths.journal), 4, "journal_missing", AI),
    "journal-newer": (newer_entry, 5, "journal_newer_schema", AI),
    "journal-bad-middle": (bad_middle, 5, "journal_unreadable", AI),
    "mark-gone": (lambda w: os.unlink(w.paths.mark), 6, "mark_missing", AI),
    "mark-of-another-journal": (lambda w: rewrite_mark(w, journal=OTHER), 6, "mark_missing", AI),
    "journal-rolled-back": (cut_to_one, 7, "journal_rolled_back", AI),
    "mark-behind": (lambda w: [append(w, one_more_entry(w)) for _ in range(2)], 8, "mark_behind", AI),
    "catalogue-gone": (lambda w: os.unlink(w.paths.catalogue), 9, "catalogue_missing", AI),
    "catalogue-empty": (lambda w: os.truncate(w.paths.catalogue, 0), 9, "catalogue_missing", AI),
    "catalogue-corrupt": (lambda w: Path(w.paths.catalogue).write_bytes(b"rubbish" * 40), 10,
                          "catalogue_unusable", AI),
    "catalogue-too-new-in-the-wal": (lambda w: only_in_the_wal(
        w.paths.catalogue, "UPDATE catalogue_meta SET schema_version = 4"), 10, "catalogue_unusable", AI),
    "catalogue-foreign": (meta("catalogue_id", f"'{OTHER}'"), 11, "catalogue_foreign", AI),
    "catalogue-ahead": (meta("position", "9"), 12, "catalogue_ahead", AI),
    "catalogue-two-behind": (two_past, 13, "catalogue_old", AI),
    "catalogue-of-b1": (lambda w: catalogue_of_version(w, 2), 13, "catalogue_old", AI),
    "catalogue-one-behind-that-does-not-fit": (
        lambda w: [one_behind(w), committed(w.paths.catalogue, ROW)], 14, "catalogue_old", AI),
}


# the cases that leave a journal and a catalogue which agree, or neither; the others leave them disagreeing,
# and so does an entry past the catalogue
AGREEING = (
    "mark-unreadable", "mark-newer", "init-unfinished", "init-unfinished-and-changed",
    "upgrade-of-another-journal", "a-wal-alone", "a1-catalogue", "mark-gone", "mark-of-another-journal",
    "journal-rolled-back",
)


NO_JOURNAL = ("a-wal-alone", "a1-catalogue", "catalogue-alone", "journal-missing")


TAILS = ("as-left", "a-torn-tail", "an-extra-entry")


def test_the_cases_on_files_hold_every_row_that_refuses():
    assert {row for _, row, _, _ in ON_FILES.values()} == set(range(15))


@pytest.mark.parametrize("what, tail", [
    (what, tail) for what in ON_FILES for tail in TAILS if tail == "as-left" or what not in NO_JOURNAL])
def test_a_refusal_leaves_the_bytes_of_the_stores_as_found(tmp_path, capsys, agreeing_stores, what, tail):
    change, row, reason, of_init = ON_FILES[what]
    controller = OnFiles(tmp_path)
    world = controller.world
    world.init()
    change(world)
    if what not in AGREEING or tail == "an-extra-entry":
        agreeing_stores.damaged(world.paths.catalogue)
    if tail == "a-torn-tail":
        append(world, TORN)
        if what == "journal-rolled-back":  # the mark counts that line, so it is no tail: row 5
            reason = "journal_unreadable"
    elif tail == "an-extra-entry":
        append(world, one_more_entry(world))
        if what == "init-unfinished":  # a journal of more than `init` is nothing to begin again over
            of_init = IU
    with_wal_and_shm(world)
    held = controller.files()
    assert any(name.endswith("-shm") for name in held)
    if tail == "as-left":
        assert controller.decided().row == row

    for form in FORMS:
        expected = of_init if form == "init" else reason
        if expected is None:
            continue
        said_reason, said = controller.refused(form, capsys)
        assert said_reason == expected, (form, said)
        assert "nothing was changed" in said
        assert controller.files() == held, form
    assert controller.served == 0


def test_a_newer_schema_that_is_only_in_the_wal_is_seen(tmp_path, capsys, agreeing_stores):
    controller = OnFiles(tmp_path)
    world = controller.world
    world.init()
    agreeing_stores.damaged(world.paths.catalogue)
    only_in_the_wal(world.paths.catalogue, "UPDATE catalogue_meta SET schema_version = 4")
    alone = tmp_path / "main-file-alone.db"
    shutil.copyfile(world.paths.catalogue, alone)
    conn = sqlite3.connect(alone)
    assert conn.execute("SELECT schema_version FROM catalogue_meta").fetchone() == (3,)
    conn.close()
    alone.unlink()
    held = controller.files()

    reason, said = controller.refused("start", capsys)

    assert (reason, "catalogue_too_new" in said) == ("catalogue_unusable", True), said
    assert controller.files() == held
