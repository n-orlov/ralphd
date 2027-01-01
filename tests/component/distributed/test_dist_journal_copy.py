"""Backups (PRD I): a copy of the journal taken while an entry is being appended, and put back, whole or
short of what the mark counts; what `backup` refuses as its target.

The copies are plain file copies, as an operator takes them, made from inside the append of the controller's
own writer. Each is put in the journal's place and the controller is started as it is. The mark stays as the
controller left it: it is part of no backup.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import admin_server, enrolment
from ralphd.dist.protocol.durable import Filesystem
from ralphd.dist.store import journal, mark
from ralphd.testing.distfake import line as socket_line
from tests.component.distributed.killed_controllers import Stores, die_here, killed
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixture
from tests.component.distributed.test_dist_key_crashes import Doors, _set_up
from tests.component.distributed.test_dist_opening import listening
from tests.component.distributed.test_dist_revocation import asked_revocation

pytestmark = pytest.mark.component

# the moments of one append at which the journal is copied
BEFORE, HALF, WRITTEN = "before-its-line", "half-of-its-line", "its-line"
NODE = ("node-a", "inst-a")
RUN = "run-1"


class Copying(Filesystem):
    """The filesystem of a controller whose journal is copied, into `into`, at each moment of the next
    append after `armed` is set. With `dies`, the process ends at the moment `HALF`."""

    def __init__(self, journal_path: Path, into: Path, *, dies: bool = False) -> None:
        self.path, self.into, self.dies = str(journal_path), into, dies
        self.armed = False
        self._appending: int | None = None

    def open_append(self, path: str) -> int:
        fd = super().open_append(path)
        if path == self.path:
            self._appending = fd
        return fd

    def write(self, fd: int, data: bytes) -> None:
        if not (self.armed and fd == self._appending):
            super().write(fd, data)
            return
        self.armed = False
        self._copy(BEFORE)
        super().write(fd, data[: len(data) // 2])
        self._copy(HALF)
        if self.dies:
            die_here()
        super().write(fd, data[len(data) // 2 :])
        self._copy(WRITTEN)

    def _copy(self, moment: str) -> None:
        shutil.copyfile(self.path, self.into / moment)


async def _submit(admin: admin_server.Admin) -> None:
    asked = {"verb": "submit", "id": "r-submit", "run": RUN, "payload": {}, "node": "node-a"}
    answer = await admin.handle(socket_line.line(asked))
    assert answer["ok"], answer


async def _last_change(stores: Stores, last: str, copying: Copying, controller, ledger) -> None:
    """The last change of the controller, a submission or node-a's revocation, copied as it is appended."""
    copying.armed = True
    if last == "revocation":
        enrolment.revoke(controller, ledger, asked_revocation("node-a", "v-1"))
    else:
        await _submit(admin_server.Admin(controller, ledger, catalogue=str(stores.catalogue)))
    assert not copying.armed, "the change appended nothing"


async def _holds(stores: Stores, last: str, there: bool, controller, ledger) -> None:
    """Whether the last change is there, as a node and as a reader meet it."""
    async with listening(SimpleNamespace(controller=controller, ledger=ledger)) as url:
        doors = Doors(stores, url)
        if last == "revocation" and there:
            assert await doors.answer(NODE, "old") == "node_revoked"
        else:
            assert await doors.logs_in(NODE, "old")
    runs = ledger.read(
        lambda view: view.execute("SELECT run_id FROM runs UNION SELECT run_id FROM jobs").fetchall()
    )
    assert [run for run, in runs] == ([RUN] if there and last == "submission" else [])


def _refused(stores: Stores, capsys, reason: str, *says: str) -> None:
    found = stores.held()
    capsys.readouterr()

    assert stores.start() == 1

    said = capsys.readouterr().err
    assert f"controller: {reason}: " in said, said
    assert all(text in said for text in (*says, "nothing was changed")), said
    assert stores.held() == found


@pytest.mark.parametrize("last", ["submission", "revocation"])
def test_a_journal_copied_during_an_append_is_put_back(short, capsys, last: str) -> None:  # noqa: F811
    stores = Stores(short)
    _set_up(stores)
    copies = short / "copies"
    copies.mkdir()
    copying = Copying(stores.journal, copies)

    async def serve(controller, ledger) -> None:
        async with listening(SimpleNamespace(controller=controller, ledger=ledger)) as url:
            assert await Doors(stores, url).logs_in(NODE, "old")
        await _last_change(stores, last, copying, controller, ledger)

    assert stores.start(serve, fs=copying) == 0
    whole = stores.journal.read_bytes()
    counted = mark.read(str(stores.mark)).entries
    assert counted == len(journal.read(str(stores.journal)).entries)
    # the three copies: one entry short at its boundary, one inside that entry's line, and the whole of it
    lines = whole.splitlines(keepends=True)
    short_of_it, half, written = ((copies / moment).read_bytes() for moment in (BEFORE, HALF, WRITTEN))
    assert (short_of_it, written) == (b"".join(lines[:-1]), whole)
    assert whole.startswith(half) and len(short_of_it) < len(half) < len(whole)

    # a journal that lacks the last entry, which the mark counts, is not run on: the change stands
    shutil.copyfile(copies / BEFORE, stores.journal)
    _refused(stores, capsys, "journal_rolled_back", f"counts {counted} entries", f"holds {counted - 1}")
    # a line that the mark counts and that is cut is an entry that can't be read (P.3 row 5)
    shutil.copyfile(copies / HALF, stores.journal)
    _refused(stores, capsys, "journal_unreadable", f"at entry {counted}", f"counts {counted} entries")

    async def after(controller, ledger) -> None:
        await _holds(stores, last, True, controller, ledger)

    shutil.copyfile(copies / WRITTEN, stores.journal)
    assert stores.start(after) == 0, capsys.readouterr().err


# --- a copy from inside an append that the mark never counted ------------------------------------------------


def dying(root: str, last: str) -> None:
    """A controller that copies its journal inside the append of `last` and ends there."""
    stores = Stores(Path(root), made=True)
    copying = Copying(stores.journal, stores.root / "copies", dies=True)

    async def serve(controller, ledger) -> None:
        await _last_change(stores, last, copying, controller, ledger)
        print("told", flush=True)

    stores.start(serve, fs=copying)


@pytest.mark.parametrize("last", ["submission", "revocation"])
def test_a_journal_copied_inside_an_append_that_never_counted(short, capsys, last: str) -> None:  # noqa: F811
    stores = Stores(short)
    _set_up(stores)
    (short / "copies").mkdir()
    counted = mark.read(str(stores.mark)).entries

    assert killed(dying, short, last) == "", "the caller of a change that was never committed was told of it"

    stores.journal.unlink()  # the disk's journal is gone, and the copy is put in its place
    shutil.copyfile(short / "copies" / HALF, stores.journal)
    assert journal.read(str(stores.journal)).torn_tail(counted)

    async def after(controller, ledger) -> None:
        await _holds(stores, last, False, controller, ledger)

    assert stores.start(after) == 0, capsys.readouterr().err
    assert stores.journal.read_bytes() == (short / "copies" / BEFORE).read_bytes()


# --- a catalogue put back over a revocation ------------------------------------------------------------------


async def _backup(admin: admin_server.Admin, path: Path, request: str) -> dict:
    return await admin.handle(socket_line.line({"verb": "backup", "id": request, "path": str(path)}))


def _put_back_catalogue(stores: Stores, copy: Path) -> None:
    for suffix in ("-wal", "-shm"):
        Path(f"{stores.catalogue}{suffix}").unlink(missing_ok=True)
    shutil.copyfile(copy, stores.catalogue)


def _position(ledger) -> int:
    return ledger.read(lambda view: view.one("SELECT position FROM catalogue_meta")[0])


@pytest.mark.parametrize("behind", ["one-entry", "the-backup-verb"])
def test_a_catalogue_put_back_keeps_a_revoked_key_refused(short, capsys, behind: str) -> None:  # noqa: F811
    stores = Stores(short)
    _set_up(stores)
    copy = short / "copy.db"

    async def take(controller, ledger) -> None:
        if behind == "the-backup-verb":  # its finishing entry follows the copy that it made
            admin = admin_server.Admin(controller, ledger, catalogue=str(stores.catalogue))
            assert (await _backup(admin, copy, "b-1"))["ok"]

    assert stores.start(take) == 0
    if behind == "one-entry":
        shutil.copyfile(stores.catalogue, copy)  # the controller is stopped: the file is the whole catalogue

    async def revoke(controller, ledger) -> None:
        enrolment.revoke(controller, ledger, asked_revocation("node-a", "v-1"))

    assert stores.start(revoke) == 0
    current = short / "current.db"
    shutil.copyfile(stores.catalogue, current)
    _put_back_catalogue(stores, copy)

    async def after(controller, ledger) -> None:
        await _holds(stores, "revocation", True, controller, ledger)
        assert _position(ledger) == len(journal.read(str(stores.journal)).entries)

    if behind == "the-backup-verb":
        _refused(stores, capsys, "catalogue_old")
        _put_back_catalogue(stores, current)
    assert stores.start(after) == 0, capsys.readouterr().err


# --- what `backup` refuses as its target ---------------------------------------------------------------------


@pytest.mark.parametrize("spelled", ["as-configured", "through-a-link"])
@pytest.mark.parametrize("store", ["journal", "mark"])
def test_backup_refuses_the_path_of(short, store: str, spelled: str) -> None:  # noqa: F811
    stores = Stores(short)
    target: Path = getattr(stores, store)
    if spelled == "through-a-link":
        (short / "link").symlink_to(target.parent, target_is_directory=True)
        target = short / "link" / target.name

    async def serve(controller, ledger) -> None:
        admin = admin_server.Admin(controller, ledger, catalogue=str(stores.catalogue))
        refused = await _backup(admin, target, "b-1")

        assert (refused["ok"], refused["reason"]) == (False, "backup_target"), refused
        # refused for the path alone, so the id is bound to nothing: it takes a backup to another path
        assert ledger.read(lambda view: view.one("SELECT COUNT(*) FROM request_bindings")[0]) == 0
        elsewhere = short / "copy.db"
        made = await _backup(admin, elsewhere, "b-1")
        assert made["ok"], made
        assert os.path.getsize(elsewhere)

    assert stores.start(serve) == 0
