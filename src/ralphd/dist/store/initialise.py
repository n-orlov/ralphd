"""`--init` (A.3): the mark (``initialising``), the journal, the catalogue, the mark (``ready``).

The journal and the catalogue are each made whole under a temporary name in their own directory, synced,
and only then named, never over a file, and the name is synced before the next step. So under its name
a store is finished or not there. The temporary names carry the ids of the mark, so a retry finds what
an earlier try of this mark left by name.

The mark that says ``initialising`` stays until both stores are there, and every retry uses its two
ids. A retry first makes durable what it found, and, only after the start table has accepted both stores
as this initialisation's, removes them and makes them anew.

The journal's and the mark's directories are made first, where they are missing, by `make_directories`:
closed, and durable in their parents. The caller holds the controller's locks for `init`. One of them is
on the journal's directory itself: `made_locked` makes that directory with its lock already held.
"""

from __future__ import annotations

import contextlib
import errno
import functools
import os
import sqlite3
import stat
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import NoReturn

from ralphd.dist.protocol import private
from ralphd.dist.protocol.durable import REAL, Filesystem, is_absent, is_temporary
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import journal as journal_mod
from ralphd.dist.store import mark as mark_mod
from ralphd.dist.store import reading, startup

_SIDE_FILES = ("-wal", "-shm", "-journal")  # SQLite's, beside a database


@dataclass(frozen=True)
class _Making:
    migrations: reading.Migrations
    now: Callable[[], int]
    fs: Filesystem
    connect: store.Connect


def make_directories(*directories: str, fs: Filesystem = REAL) -> None:
    """Make each of `directories` that is missing closed to group and others (mode 0700), every new
    level of it, and each level durable in its parent before the next is made.

    A level that was there may be one that an earlier try made and did not sync: the parent of each that
    this user could have made (its own, closed, in a directory it may write) is synced again. An
    `OSError` leaves what was made, and the next call finishes it.
    """
    for directory in directories:
        level = directory.rstrip(os.sep) or os.sep
        missing = []
        while is_absent(level, fs):
            missing.append(level)
            level = os.path.dirname(level)
        with private.creating_closed():
            for new in reversed(missing):
                fs.make_dir(new, 0o700)
                fs.fsync_dir(os.path.dirname(new))
        while _may_have_been_made(level, fs):
            parent = os.path.dirname(level)
            try:
                fs.fsync_dir(parent)
            except PermissionError:
                if os.access(parent, os.W_OK):
                    raise
                break  # this user made no entry there
            level = parent


@contextlib.contextmanager
def made_locked(
    directory: str, lock: Callable[[str], contextlib.AbstractContextManager[object]], fs: Filesystem = REAL
) -> Iterator[bool]:
    """Make the missing `directory` as `make_directories` does, with what `lock` gives for it held from
    before it has its name and for the block. The block is given whether it was made here: ``False``, with
    no lock held and nothing left of this try, where another made it first.

    It is made under the temporary name ``.<name>.tmp`` beside it. One that an earlier try left there is
    used again, and means nothing until then. An `OSError` leaves what was made.
    """
    path = directory.rstrip(os.sep)
    parent, name = os.path.split(path)
    make_directories(parent, fs=fs)
    temporary = os.path.join(parent, f".{name}.tmp")
    with private.creating_closed():
        fs.make_dir(temporary, 0o700)
    if (why := private.problem([temporary])) is not None:  # not one that this made
        raise PermissionError(errno.EACCES, why, temporary)
    with lock(temporary):
        made = True
        try:
            fs.rename_new(temporary, path)
        except FileExistsError:
            made = False
            with contextlib.suppress(OSError):
                os.rmdir(temporary)  # nothing was put in it
        if made:
            fs.fsync_dir(parent)
            yield True
            return
    yield False


def _may_have_been_made(path: str, fs: Filesystem) -> bool:
    """Whether what is at `path` could be a directory that `make_directories` made."""
    if path == os.path.dirname(path):
        return False
    found = fs.lstat(path)
    return stat.S_ISDIR(found.st_mode) and found.st_uid == os.geteuid() and not found.st_mode & 0o077


def init(
    paths: startup.Paths,
    *,
    migrations: reading.Migrations,
    now: Callable[[], int],
    fs: Filesystem = REAL,
    connect: store.Connect = sqlite3.connect,
) -> str:
    """Make the stores at `paths`, or finish or answer for those an earlier `--init` made, and return
    the catalogue's id. `migrations` give the catalogue its position; `now` is the controller's time.

    `startup.Refused` changes nothing. An `OSError`, or a failure of SQLite or of a migration, leaves
    what the next `--init` finishes.
    """
    making = _Making(migrations, now, fs, connect)
    found = reading.read(paths, init=True, migrations=migrations, fs=fs)
    actions = startup.Actions(
        initialise=functools.partial(_initialise, making=making),
        begin_again=functools.partial(_begin_again, making=making),
        upgrade=_never,
        continue_upgrade=_never,
        apply_last_entry=_never,
        start=_never,
        keep=functools.partial(_keep, fs=fs),
    )
    answer = startup.perform(found, actions)
    assert isinstance(answer, str)
    return answer


def _never(found: startup.Found) -> NoReturn:
    raise AssertionError("the start table gives `--init` no such action")


def _initialise(found: startup.Found, making: _Making) -> str:
    mark = mark_mod.Mark(mark_mod.INITIALISING, uuid.uuid4().hex, catalogue=uuid.uuid4().hex)
    write_mark(found.paths, mark, making.fs)
    return _make(found.paths, mark, making)


def _begin_again(found: startup.Found, making: _Making) -> str:
    paths, mark, fs = found.paths, found.mark, making.fs
    assert isinstance(mark, mark_mod.Mark) and mark.catalogue is not None
    # what was read may not be durable yet: the mark, then the names of the stores
    write_mark(paths, mark, fs)
    fs.fsync_dir(os.path.dirname(paths.journal))
    fs.fsync_dir(os.path.dirname(paths.catalogue))
    remove(fs, _journal_temporary(paths, mark))
    temporary = _catalogue_temporary(paths, mark)
    remove(fs, *(f"{temporary}{suffix}" for suffix in _SIDE_FILES), temporary)
    # the catalogue's side files before it, and it before the journal
    remove(fs, *(f"{paths.catalogue}{suffix}" for suffix in _SIDE_FILES))
    remove(fs, paths.catalogue)
    remove(fs, paths.journal)
    return _make(paths, mark, making)


def _keep(found: startup.Found, fs: Filesystem) -> str:
    """Finished stores that hold nothing: nothing changes. Their names are made durable before the
    answer rests on them."""
    for path in (found.paths.mark, found.paths.journal, found.paths.catalogue):
        fs.fsync_dir(os.path.dirname(path))
    return startup.keep_id(found)


def write_mark(paths: startup.Paths, mark: mark_mod.Mark, fs: Filesystem) -> None:
    """Write the first mark of `--init` or of the upgrade, after removing what cut replacements of a mark
    left: the directory's sync in the replacement confirms the removals too."""
    directory = os.path.dirname(paths.mark)
    of_the_mark = f".{os.path.basename(paths.mark)}."
    for name in fs.list_dir(directory):
        if is_temporary(name) and name.startswith(of_the_mark):
            fs.unlink(os.path.join(directory, name))
    mark_mod.replace(paths.mark, mark, fs)


def _journal_temporary(paths: startup.Paths, mark: mark_mod.Mark) -> str:
    return os.path.join(os.path.dirname(paths.journal), f".journal-init.{mark.journal}.tmp")


def _catalogue_temporary(paths: startup.Paths, mark: mark_mod.Mark) -> str:
    return os.path.join(os.path.dirname(paths.catalogue), f".catalogue-init.{mark.catalogue}.tmp")


def remove(fs: Filesystem, *paths: str) -> None:
    """Remove what is at `paths`, all in one directory, and make that durable: also where nothing is
    there, as the removal by an earlier try may not be."""
    for path in paths:
        if not is_absent(path, fs):
            fs.unlink(path)
    fs.fsync_dir(os.path.dirname(paths[0]))


def _make(paths: startup.Paths, mark: mark_mod.Mark, making: _Making) -> str:
    """The journal, the catalogue and the ``ready`` mark, where neither store is."""
    assert mark.catalogue is not None
    facts = [journal_mod.init_fact(mark.journal, mark.catalogue)]
    entry, line = journal_mod.encode(1, None, making.now(), (), facts)
    journal_mod.make(paths.journal, _journal_temporary(paths, mark), line, making.fs)
    _make_catalogue(paths, mark, entry, making)
    ready = mark_mod.Mark(mark_mod.READY, mark.journal, entry.position, entry.digest)
    mark_mod.replace(paths.mark, ready, making.fs)
    return mark.catalogue


def _make_catalogue(paths: startup.Paths, mark: mark_mod.Mark, entry: journal_mod.Entry, making: _Making) -> None:
    """The catalogue with all its migrations, holding `entry`: closed and without a ``-wal``, synced,
    and only then named."""
    assert mark.catalogue is not None
    fs, temporary = making.fs, _catalogue_temporary(paths, mark)
    fs.close(fs.create(temporary))
    conn = store.create_catalogue(temporary, mark.catalogue, making.migrations, connect=making.connect)
    try:
        startup.set_position(conn, entry.position, entry.digest)
        busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
    finally:
        conn.close()
    # a close says nothing of a checkpoint that failed, and what is only in the -wal would not be renamed
    if busy or not is_absent(f"{temporary}-wal", fs):
        raise OSError(errno.EBUSY, "the new catalogue has not taken in its -wal", temporary)
    fd = fs.open_append(temporary)
    try:
        fs.fsync(fd)
    finally:
        fs.close(fd)
    fs.rename_new(temporary, paths.catalogue)
    fs.fsync_dir(os.path.dirname(paths.catalogue))
