"""The directories of a service are its user's alone (PRD A.3) [``private_directories``].

The directory of the controller's catalogue and of its admin socket, the worker's state directory,
its run root and the directory of the launcher's socket, and the launcher's run root: a start that
finds one of them open to group or others, or another user's, refuses it before it opens anything.
"""

from __future__ import annotations

import contextlib
import os
import stat
from collections.abc import Iterable, Iterator

from ralphd.dist.protocol import seam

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
