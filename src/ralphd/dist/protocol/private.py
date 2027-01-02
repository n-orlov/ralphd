"""The directories of a service are its user's alone (PRD A.3) [``private_directories``].

The directory of the controller's catalogue and of its admin socket, the worker's state directory,
its run root and the directory of the launcher's socket, and the launcher's run root, with each node's
authority directory under its run root: a start that finds one of them open to group or others, or another user's, refuses it before it opens anything.
"""

from __future__ import annotations

import contextlib
import os
import stat
from collections.abc import Iterable, Iterator

from ralphd.dist.protocol import seam
from ralphd.dist.protocol.durable import REAL, Filesystem, is_absent

NOT_PRIVATE = "directory_not_private"


@contextlib.contextmanager
def creating_closed() -> Iterator[None]:
    """What is created inside, parents included, is closed to group and others.

    It sets the process's umask, so it is for a start that runs nothing beside it.
    """
    previous = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(previous)


def problem(directories: Iterable[str]) -> str | None:
    """Why the first of `directories` that is not this user's alone is refused, else ``None``.

    What is not there, or is no directory, is left to whatever needs it.
    """
    for path in directories:
        try:
            found = os.stat(path)
        except OSError:
            continue
        if not stat.S_ISDIR(found.st_mode):
            continue
        mode = stat.S_IMODE(found.st_mode)
        if found.st_uid != os.geteuid():
            why = f"{path} belongs to uid {found.st_uid}, not to the service's uid {os.geteuid()}"
        elif mode & (stat.S_IRWXG | stat.S_IRWXO):
            why = f"{path} is open to group or others (mode {mode:04o})"
        else:
            continue
        if seam.enabled("private_directories"):
            return why
    return None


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
        # only where something is made: the umask is the whole process's
        with creating_closed() if missing else contextlib.nullcontext():
            for new in reversed(missing):
                fs.make_dir(new, 0o700)
                fs.fsync_dir(os.path.dirname(new))
        _confirm_entry(level, fs)


def confirm_directories(directory: str, *, fs: Filesystem = REAL) -> None:
    """Make durable what is in `directory`, an empty one's too, and its own entry with each above it, as
    `make_directories` does, making nothing. Of a missing one this is its nearest level that is there.
    `OSError` where a look or a sync fails: nothing then rests on what was found there, or not found."""
    level = directory
    while is_absent(level, fs):
        level = os.path.dirname(level)
    fs.fsync_dir(level)
    _confirm_entry(level, fs)


def _confirm_entry(level: str, fs: Filesystem) -> None:
    """Sync the parent of `level`, and of each level above it, that this user could have made."""
    while _may_have_been_made(level, fs):
        parent = os.path.dirname(level)
        try:
            fs.fsync_dir(parent)
        except PermissionError:
            if os.access(parent, os.W_OK):
                raise
            break  # this user made no entry there
        level = parent


def _may_have_been_made(path: str, fs: Filesystem) -> bool:
    """Whether what is at `path` could be a directory that `make_directories` made."""
    if path == os.path.dirname(path):
        return False
    found = fs.lstat(path)
    return stat.S_ISDIR(found.st_mode) and found.st_uid == os.geteuid() and not found.st_mode & 0o077
