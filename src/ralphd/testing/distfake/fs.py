"""A filesystem seam that records the order of durable writes (PRD E.5).

Hand it to the durable helpers instead of the real one. Every step still happens on the real
filesystem; `ops` lists each one that returned, in order, with the path it acted on (a rename also
carries its target).
"""

from __future__ import annotations

from typing import NamedTuple

from ralphd.dist.protocol.durable import Filesystem


class Op(NamedTuple):
    op: str
    path: str
    target: str | None = None


class RecordingFilesystem(Filesystem):
    def __init__(self) -> None:
        self.ops: list[Op] = []
        self._open: dict[int, str] = {}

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
