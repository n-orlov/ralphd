"""A filesystem seam that records the order of durable writes (PRD E.5).

Hand it to the durable helpers instead of the real one. Every step still happens on the real
filesystem; `ops` lists each one that returned, in order, with the path it acted on (a rename also
carries its target).
"""

from __future__ import annotations

import os
from typing import NamedTuple

from ralphd.dist.lock import RunLock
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
        self.ops.append(Op("close", self._open.pop(fd)))

    def rename(self, source: str, target: str) -> None:
        super().rename(source, target)
        self.ops.append(Op("rename", source, target))

    def fsync_dir(self, directory: str) -> None:
        super().fsync_dir(directory)
        self.ops.append(Op("fsync_dir", directory))

    def unlink(self, path: str) -> None:
        super().unlink(path)
        self.ops.append(Op("unlink", path))
