"""Filesystem seams for tests, to hand to the durable helpers or an engine instead of the real one.

`RecordingFilesystem` records the order of durable writes (PRD E.5). Every step still happens on the
real filesystem; `ops` lists each one that returned, in order, with the path it acted on (a rename
also carries its target).

`StandInLock` is for a fake engine that runs in the test's process under a stand-in process's pid. It
makes the stand-in a real holder of the run's lock, as an engine's own process is.
"""

from __future__ import annotations

import fcntl
import os
from typing import NamedTuple

from ralphd.dist.lock import RunLock, lock_path
from ralphd.dist.protocol.durable import Filesystem


class Op(NamedTuple):
    op: str
    path: str
    target: str | None = None


class RecordingFilesystem(Filesystem):
    def __init__(self) -> None:
        self.ops: list[Op] = []
        self._open: dict[int, str] = {}

    def lock(self, run_dir: str) -> RunLock | None:
        lock = super().lock(run_dir)
        if lock is not None:
            self.ops.append(Op("lock", run_dir))
        return lock

    def unlock(self, lock: RunLock) -> None:
        super().unlock(lock)
        self.ops.append(Op("unlock", os.path.dirname(lock.path)))

    def make_dir(self, path: str) -> None:
        super().make_dir(path)
        self.ops.append(Op("make_dir", path))

    def create(self, path: str) -> int:
        fd = super().create(path)
        self._open[fd] = path
        self.ops.append(Op("create", path))
        return fd

    def open_append(self, path: str) -> int:
        fd = super().open_append(path)
        self._open[fd] = path
        self.ops.append(Op("open_append", path))
        return fd

    def create_temp(self, directory: str, name: str) -> tuple[int, str]:
        fd, path = super().create_temp(directory, name)
        self._open[fd] = path
        self.ops.append(Op("create_temp", path))
        return fd, path

    def write(self, fd: int, data: bytes) -> None:
        super().write(fd, data)
        self.ops.append(Op("write", self._open[fd]))

    def fsync(self, fd: int) -> None:
        super().fsync(fd)
        self.ops.append(Op("fsync", self._open[fd]))

    def close(self, fd: int) -> None:
        super().close(fd)
        if (path := self._open.pop(fd, None)) is not None:  # one open for reading is no write's
            self.ops.append(Op("close", path))

    def rename(self, source: str, target: str) -> None:
        super().rename(source, target)
        self.ops.append(Op("rename", source, target))

    def rename_new(self, source: str, target: str) -> None:
        super().rename_new(source, target)
        self.ops.append(Op("rename_new", source, target))

    def fsync_dir(self, directory: str) -> None:
        super().fsync_dir(directory)
        self.ops.append(Op("fsync_dir", directory))

    def unlink(self, path: str) -> None:
        super().unlink(path)
        self.ops.append(Op("unlink", path))


class _SharedLock(RunLock):
    """A lock on an open file another process shares: closing one descriptor would not free it."""

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)


class StandInLock(Filesystem):
    """The lock file of `run_dir`, opened once: start the stand-in with ``pass_fds=[lock.fd]``.

    The engine then takes and gives up the lock for both processes. `discard` closes the descriptor.
    """

    def __init__(self, run_dir: str | os.PathLike[str]) -> None:
        os.makedirs(run_dir, exist_ok=True)
        self.fd = os.open(lock_path(run_dir), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)

    def lock(self, run_dir: str) -> RunLock | None:
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        return _SharedLock(lock_path(run_dir), self.fd)

    def discard(self) -> None:
        fd, self.fd = self.fd, -1
        if fd >= 0:
            os.close(fd)
