"""The fault table of the upgrade of b1's catalogue (B.5): each step of the seam and of the catalogue failing,
and a directory that cannot be synced after a rename. The next start finishes what any of them leaves.
`b1_stores` has the installation."""

from __future__ import annotations

import errno
import os
import sqlite3
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start as command
from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import from_b1, reading, startup
from ralphd.testing.distfake.crashes import LOST, Loss
from tests.component.distributed.b1_stores import (
    ACTIONS,
    LOSSES,
    REST,
    STEPS,
    Installation,
    _steps,
    ahead_of_the_position,  # noqa: F401 - fixture
    copy_of,
    ends_as_without,
    without_a_kill,  # noqa: F401 - fixture
)
from tests.component.distributed.test_dist_init import MIGRATIONS, Stepper
from tests.component.distributed.test_dist_store_directories import Failing

pytestmark = pytest.mark.component


# --- the fault table: a step that fails ----------------------------------------------------------------

# what a step of the upgrade may raise where it fails
FAILED = (OSError, UnreadableRecord, startup.Refused, sqlite3.Error, store.MigrationFailed, store.CatalogueUnsupported)


@pytest.mark.parametrize("loss", LOSSES.values(), ids=LOSSES)
@pytest.mark.parametrize("k", range(1, len(STEPS) + 1), ids=[f"{k}-{s[0]}" for k, s in enumerate(STEPS, 1)])
def test_a_step_that_fails_ends_the_upgrade_and_the_next_start_finishes(
    tmp_path, capsys, without_a_kill, k, loss  # noqa: F811
):
    one = Installation(tmp_path / "one")
    fs = Stepper(one.disk)
    found = reading.read(one.paths, init=False, migrations=MIGRATIONS, fs=fs)
    fs.begin()
    fs.broken = k
    with pytest.raises(FAILED):
        from_b1.upgrade(found, migrations=MIGRATIONS, now=lambda: 7, fs=fs)
    assert _steps(fs.steps)[k - 1] == STEPS[k - 1]
    assert one.served == 0
    if loss is not None:
        fs.power_loss(loss)
    ends_as_without(one, capsys, without_a_kill)


@pytest.mark.parametrize("loss", ["killed", "power-lost"])
@pytest.mark.parametrize("k", range(1, len(REST) + 1), ids=[f"{k}-{s[0]}" for k, s in enumerate(REST, 1)])
def test_a_step_of_the_rest_that_fails_ends_it_and_the_next_start_finishes(
    tmp_path, capsys, without_a_kill, ahead_of_the_position, k, loss  # noqa: F811
):
    one = copy_of(ahead_of_the_position, tmp_path / "one")
    fs = Stepper(one.disk)
    found = reading.read(one.paths, init=False, migrations=MIGRATIONS, fs=fs)
    fs.begin()
    fs.broken = k
    # a file that is open says "not found" as a failure, never as an absence
    if REST[k - 1][0] in ("read_range", "fsync", "close"):
        fs.broken_with = errno.ENOENT
    with pytest.raises(FAILED):
        from_b1.continue_upgrade(found, migrations=MIGRATIONS, now=lambda: 7, fs=fs)
    assert _steps(fs.steps)[k - 1] == REST[k - 1]
    assert one.served == 0
    if LOSSES[loss] is not None:
        fs.power_loss(LOSSES[loss])
    ends_as_without(one, capsys, without_a_kill)


# the start's own steps ahead of the upgrade's, which make the journal's directory with its lock taken
MAKING_FAILS = {
    "the-look": ("lstat", "disk/journal"), "the-look-at-its-parent": ("lstat", "disk"),
    "the-parents-sync": ("fsync_dir", "."), "the-making": ("make_dir", "disk/.journal.tmp"),
    "its-name": ("rename_new", "disk/journal"), "the-sync-of-its-name": ("fsync_dir", "disk"),
}


@pytest.mark.parametrize("loss", LOSSES.values(), ids=LOSSES)
@pytest.mark.parametrize("what", MAKING_FAILS)
def test_a_start_that_cannot_make_the_journals_directory_writes_no_store_and_the_next_finishes(
    tmp_path, capsys, without_a_kill, what, loss  # noqa: F811
):
    one = Installation(tmp_path / "one")
    held = one.files()
    step, name = MAKING_FAILS[what]
    fs = one.fs = Failing(one.disk)
    fs.broken = (step, os.path.normpath(one.root / name))

    for _ in range(2):  # also while it still fails, when the directory may have its name already
        _, said = one.refused(capsys)
        assert f"no {step}" in said, said
        left = {name: data for name, data in one.files().items() if name not in held}
        assert set(left) <= {"disk/.journal.tmp", "disk/journal"} and len(left) <= 1  # and no store
        assert {name: one.files()[name] for name in held} == held
    assert one.served == 0

    fs.broken = None
    if loss is not None:
        fs.power_loss(loss)
    ends_as_without(one, capsys, without_a_kill)


# the directory syncs that follow a rename: which one it is of `NAMING`'s, and the directory
SYNCS = {"the-upgrading-mark": ("rename", "marks", 0), "the-journal": ("rename_new", "journal", 0),
         "the-ready-mark": ("rename", "marks", 1)}


@pytest.mark.parametrize("loss", [LOST, Loss(names=True)], ids=["the-name-is-lost", "the-name-stays"])
@pytest.mark.parametrize("which", SYNCS)
def test_nothing_rests_on_a_name_while_its_directory_cannot_be_synced(
    tmp_path, capsys, without_a_kill, which, loss  # noqa: F811
):
    rename, directory, nth = SYNCS[which]
    k = [
        k for k in range(2, len(STEPS) + 1)
        if STEPS[k - 1] == ("fsync_dir", directory) and STEPS[k - 2][0] == rename
    ][nth]
    one = Installation(tmp_path / "one")
    fs = Stepper(one.disk)
    found = reading.read(one.paths, init=False, migrations=MIGRATIONS, fs=fs)
    fs.begin()
    fs.broken = k
    with pytest.raises(OSError):
        from_b1.upgrade(found, migrations=MIGRATIONS, now=lambda: 7, fs=fs)
    position = "SELECT * FROM catalogue_meta"
    held, meta = one.files(), one.rows(position)
    # the second use, while the sync still fails: it serves nothing, and the catalogue gains nothing
    found = reading.read(one.paths, init=False, migrations=MIGRATIONS, fs=fs)
    verdict = startup.decide(found)
    if verdict.action != startup.START:  # the ready mark is there: a start syncs it before it acts
        fs.begin()
        fs.unsyncable = str(one.disk / directory)
        with pytest.raises(OSError):
            ACTIONS[verdict.action](found, migrations=MIGRATIONS, now=lambda: 7, fs=fs)
        assert ("fsync_dir", directory) in fs.steps
        assert not {"rename_new", "create", "unlink"} & {step for step, _ in fs.steps}
    else:
        assert which == "the-ready-mark"
        fs.begin()
        fs.unsyncable = str(one.disk / directory)
        with pytest.raises(OSError):
            startup.start(found, fs)
    assert one.rows(position) == meta
    assert {name: data for name, data in one.files().items() if name.startswith("disk/journal")} == {
        name: data for name, data in held.items() if name.startswith("disk/journal")}
    fs.power_loss(loss)
    ends_as_without(one, capsys, without_a_kill)


def _failing(statement: str, upgrading: str):
    """A connection whose `statement` fails once the upgrade's mark is written."""

    class Failing(sqlite3.Connection):
        def execute(self, sql, *given):
            if sql.startswith(statement) and os.path.exists(upgrading):
                raise sqlite3.OperationalError("disk I/O error")
            return super().execute(sql, *given)

    return lambda *given, **more: sqlite3.connect(*given, factory=Failing, **more)


@pytest.mark.parametrize("statement", [
    "ALTER TABLE catalogue_meta ADD COLUMN position", "UPDATE catalogue_meta SET journal_id",
    "COMMIT", "UPDATE catalogue_meta SET position",
], ids=["migration", "the-journals-id", "the-commit", "the-position"])
def test_a_catalogue_that_fails_ends_the_start_and_the_next_one_finishes(
    tmp_path, capsys, without_a_kill, statement  # noqa: F811
):
    one = Installation(tmp_path / "one")

    reason, said = one.refused(capsys, connect=_failing(statement, one.paths.mark))

    assert reason == "upgrade_unfinished" and "the next start continues it" in said, said
    assert one.served == 0
    ends_as_without(one, capsys, without_a_kill)


def test_a_migrated_catalogue_that_fails_its_check_is_not_committed(tmp_path, capsys, monkeypatch):
    one = Installation(tmp_path / "one")

    def check(conn):
        raise store.CatalogueInconsistent("made to fail")

    monkeypatch.setattr(command.upgrading, "check_migrated", check)
    reason, said = one.refused(capsys)
    assert reason == "upgrade_unfinished" and "made to fail" in said, said
    assert one.rows("SELECT schema_version FROM catalogue_meta") == [(2,)]
    assert not Path(one.paths.journal).exists()
    monkeypatch.undo()
    one.started(capsys)
    one.stores()


@pytest.mark.parametrize("code", [errno.EIO, errno.EACCES])
def test_a_catalogue_that_cannot_be_copied_to_compare_refuses_the_rest(
    tmp_path, capsys, ahead_of_the_position, code  # noqa: F811
):
    one = copy_of(ahead_of_the_position, tmp_path / "one")
    fs = Stepper(one.disk)
    found = reading.read(one.paths, init=False, migrations=MIGRATIONS, fs=fs)
    held = one.files()

    class Unreadable(Stepper):
        def open_read(self, path):
            if path == one.paths.catalogue:
                raise OSError(code, "no open", path)
            return super().open_read(path)

    with pytest.raises(startup.Refused) as refused:
        from_b1.continue_upgrade(found, migrations=MIGRATIONS, now=lambda: 7, fs=Unreadable(one.disk))
    assert refused.value.reason == "upgrade_unfinished"
    assert one.files() == held
    one.started(capsys)
