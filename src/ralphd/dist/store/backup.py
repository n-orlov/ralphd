"""The online catalogue backup (Decision 8, D.1): the SQLite backup API, one step, its own connection.

A backup copies the live catalogue to a **new** path while the controller keeps writing. It opens its
own connection through the factory (WAL and ``synchronous=FULL`` verified, like every connection) and
runs the backup API in a single step (``pages=-1``): the copy is the one read snapshot that connection
holds, never a mix of two commits. The target must be an absolute path to a file that does not exist
yet, in an existing directory, and must not be the catalogue, its ``-wal``, its ``-shm`` or its lock
(``<catalogue>.lock``), nor the journal or the mark, which the caller names (``kept``), whatever spelling
or link reaches them: anything else is ``backup_target`` and nothing is written. The target is created
with ``O_EXCL`` (mode ``0600``) before the copy, so two backups racing for one path cannot both win; a copy that fails is removed again, so no half-written
backup is left under the requested name. What putting a copy back does is the start table's to say
(docs/distributed.md).
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
from collections.abc import Sequence
from pathlib import Path

from ralphd.dist.store.catalogue import Connect, open_connection

BACKUP_TARGET = "backup_target"

# The refusals this module raises (the docs check names each one).
REFUSAL_REASONS: tuple[str, ...] = (BACKUP_TARGET,)

ONE_STEP = -1  # sqlite3.Connection.backup(pages=-1): the whole database in one step


class BackupRefused(Exception):
    """The target is not an acceptable new path; ``reason`` is always ``backup_target``."""

    reason = BACKUP_TARGET

    def __init__(self, detail: str) -> None:
        super().__init__(f"{BACKUP_TARGET}: {detail}")
        self.detail = detail


def lock_path(catalogue: str | Path) -> str:
    """The controller lock beside the catalogue."""
    return f"{os.fspath(catalogue)}.lock"


def _resolved(path: str) -> str:
    """``path`` with its directory's links resolved, the final component kept as written."""
    return os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))


def check_target(catalogue: str | Path, target: str | Path) -> str:
    """The target as a string if it may be written, else :class:`BackupRefused`; touches nothing."""
    text = check_path(catalogue, target)
    if os.path.lexists(text):
        raise BackupRefused("the target already exists")
    return text


def check_path(catalogue: str | Path, target: str | Path, *, kept: Sequence[str] = ()) -> str:
    """`check_target` but for whether a file is there: what the path alone is refused for. `kept` are
    the controller's other files, the journal and the mark."""
    text = os.fspath(target)
    if not text or "\x00" in text:
        raise BackupRefused("the target is not a usable path")
    if not os.path.isabs(text):
        raise BackupRefused("the target is not an absolute path")
    if os.path.basename(text) in ("", ".", ".."):
        raise BackupRefused("the target does not name a file")
    parent = os.path.dirname(text)
    if not os.path.isdir(parent):
        raise BackupRefused("the target's directory does not exist")
    cat = os.fspath(catalogue)
    protected = (cat, f"{cat}-wal", f"{cat}-shm", lock_path(cat), *kept)
    resolved = _resolved(text)
    if resolved in {_resolved(p) for p in protected}:
        raise BackupRefused("the target is the catalogue, its -wal, its -shm or its lock, the journal or the mark")
    return text


def backup(catalogue: str | Path, target: str | Path, *, connect: Connect = sqlite3.connect) -> Path:
    """Copy the catalogue to the new path ``target`` in one backup step; return the target.

    Refuses with :class:`BackupRefused` before anything is written. ``connect`` is the seam a test
    substitutes to observe or wrap the source connection (it is also what opens the destination).
    """
    text = check_target(catalogue, target)
    source = open_connection(catalogue, connect=connect)
    try:
        try:
            fd = os.open(text, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except FileExistsError as exc:
            raise BackupRefused("the target already exists") from exc
        except OSError as exc:
            raise BackupRefused(f"the target cannot be created: {exc.strerror or exc}") from exc
        os.close(fd)
        try:
            dest = connect(text, isolation_level=None)
            try:
                source.backup(dest, pages=ONE_STEP)
            finally:
                dest.close()
            _fsync(text)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(text)
            raise
    finally:
        source.close()
    return Path(text)


def _fsync(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    dir_fd = os.open(os.path.dirname(path), os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
