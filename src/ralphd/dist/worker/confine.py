"""The files of a run directory that an operation of the run service may read (PRD E.4).

The run writes its own directory, so nothing in it is trusted: a name, or a link on its way, may lead
anywhere. Each operation has its own files, told by their place under the run directory. A file is
served only when the place it is reached at, after every link, is one of them, and it is a regular
file [``path_confined``].

**The check and the open are one step.** The path is walked one component at a time, each directory
held open and no link followed by the system: a link is read and its target walked in its place. What
is opened is the entry that was judged, in the directory that was judged, so a run that swaps a link
meanwhile gets the file judged or a refusal.
"""

from __future__ import annotations

import errno
import os
import stat
from collections import deque
from collections.abc import Callable, Generator

from ralphd.dist.protocol import seam
from ralphd.dist.protocol.durable import REAL, Filesystem

MAX_LINKS = 8  # links followed on the way to one file

# whether the place, one component for each directory and the file's name, is one of the operation's own
Own = Callable[[tuple[str, ...]], bool]

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# O_NONBLOCK: a FIFO swapped in is refused below, not waited on
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC


class Outside(Exception):
    """What is asked, or what it leads to, is none of the operation's own files."""


def open_confined(
    run_root: str, run: str, name: str, own: Own, fs: Filesystem = REAL
) -> tuple[int, os.stat_result]:
    """The file `name` of the run `run`, open for reading, and its status. `FileNotFoundError` when an
    own file of that name is not there, `Outside` when the name, or where it leads, is not one."""
    if not seam.enabled("path_confined"):
        return fs.open_read(os.path.join(run_root, run, name))
    asked = tuple(name.split("/"))
    if "\0" in name or any(part in ("", ".", "..") for part in asked) or not own(asked):
        raise Outside(name)
    try:
        return _walk(run_root, run, asked, own, fs)
    except OSError as exc:
        # a link, or no directory, where the walk had judged otherwise: it was swapped meanwhile
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.ENAMETOOLONG):
            raise Outside(name) from None
        raise


def list_confined(run_root: str, run: str, name: str, fs: Filesystem = REAL) -> list[str]:
    """The names in the directory `name` of the run `run`, which is its own entry there and no link.
    `FileNotFoundError` when there is none, `Outside` when something else is at its place."""
    if not seam.enabled("path_confined"):
        return os.listdir(os.path.join(run_root, run, name))
    top = os.open(os.path.join(run_root, run), _DIRECTORY)
    try:
        try:
            directory = fs.open_at(name, _DIRECTORY, top)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise Outside(name) from None
            raise
        try:
            return fs.names_in(directory)
        finally:
            os.close(directory)
    finally:
        os.close(top)


def tree_confined(
    run_root: str, run: str, name: str, fs: Filesystem = REAL, *, turn: int = 64
) -> Generator[str | None, None, None]:
    """The names below the directory `name` of the run `run` that are no directory, each relative to it:
    files, links and special files alike, which `open_confined` judges. No link is followed, to a
    directory either. ``None`` after every `turn` entries, and after each directory: the reader's turn
    may end there. Nothing when `name` is not there, `Outside` when something else is at its place."""
    top = os.open(os.path.join(run_root, run), _DIRECTORY)
    try:
        waiting: list[tuple[str, ...]] = [()]  # the directories still to list, as their parts below `name`
        while waiting:
            parts = waiting.pop()
            directory = os.dup(top)
            try:
                for part in (name, *parts):  # one component at a time, none of them a link
                    try:
                        within = fs.open_at(part, _DIRECTORY, directory)
                    except FileNotFoundError:
                        break
                    except OSError as exc:
                        if exc.errno not in (errno.ELOOP, errno.ENOTDIR, errno.ENAMETOOLONG):
                            raise
                        if not parts:
                            raise Outside(name) from None
                        break  # swapped since it was listed
                    os.close(directory)
                    directory = within
                else:
                    for count, entry in enumerate(fs.names_in(directory), 1):
                        if not count % turn:
                            yield None
                        try:
                            found = fs.stat_at(entry, directory)
                        except FileNotFoundError:
                            continue
                        if stat.S_ISDIR(found.st_mode):
                            waiting.append((*parts, entry))
                        else:
                            yield "/".join((*parts, entry))
            finally:
                os.close(directory)
            yield None
    finally:
        os.close(top)


def _walk(
    run_root: str, run: str, asked: tuple[str, ...], own: Own, fs: Filesystem
) -> tuple[int, os.stat_result]:
    top = os.open(os.path.join(run_root, run), _DIRECTORY)
    held: list[tuple[str, int]] = []  # the directories walked into, below `top`
    try:
        waiting = deque(asked)
        links = 0
        while waiting:
            part = waiting.popleft()
            if part in ("", "."):
                continue
            if part == "..":
                if not held:
                    break
                os.close(held.pop()[1])
                continue
            at = held[-1][1] if held else top
            found = fs.stat_at(part, at)
            if stat.S_ISLNK(found.st_mode):
                links += 1
                if links > MAX_LINKS:
                    break
                target = fs.read_link_at(part, at)
                if target.startswith("/"):  # one that names a place in this run directory goes on there
                    inside = os.path.join(os.path.realpath(run_root), run) + "/"
                    if not target.startswith(inside):
                        break
                    while held:
                        os.close(held.pop()[1])
                    target = target.removeprefix(inside)
                waiting.extendleft(reversed(target.split("/")))
            elif waiting:
                held.append((part, fs.open_at(part, _DIRECTORY, at)))
            else:
                if not own((*(one for one, _ in held), part)) or not stat.S_ISREG(found.st_mode):
                    break
                return _regular(fs.open_at(part, _FILE, at))
        raise Outside("/".join(asked))
    finally:
        for _, directory in held:
            os.close(directory)
        os.close(top)


def _regular(fd: int) -> tuple[int, os.stat_result]:
    """`fd` and its status, when it is a regular file."""
    status = os.fstat(fd)
    if not stat.S_ISREG(status.st_mode):
        os.close(fd)
        raise Outside("not a regular file")
    return fd, status
