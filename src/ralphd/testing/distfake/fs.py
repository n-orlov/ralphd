"""Filesystem seams for tests, to hand to the durable helpers or an engine instead of the real one.

`RecordingFilesystem` records the order of durable writes (PRD E.5). Every step still happens on the
real filesystem; `ops` lists each one that returned, in order, with the path it acted on (a rename
also carries its target).

`PowerLossFilesystem` also keeps what a power loss would leave, and leaves that when told to.

`StandInLock` is for a fake engine that runs in the test's process under a stand-in process's pid. It
makes the stand-in a real holder of the run's lock, as an engine's own process is.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import stat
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

    def lock_file(self, path: str) -> RunLock:
        lock = super().lock_file(path)
        self.ops.append(Op("lock_file", path))
        return lock

    def unlock(self, lock: RunLock) -> None:
        super().unlock(lock)
        self.ops.append(Op("unlock", os.path.dirname(lock.path)))

    def make_dir(self, path: str, mode: int = 0o777) -> None:
        super().make_dir(path, mode)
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

    def truncate(self, fd: int, size: int) -> None:
        super().truncate(fd, size)
        self.ops.append(Op("truncate", self._open[fd]))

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


class _Synced:
    """One file, with its content as last synced."""

    def __init__(self, content: bytes = b"", mode: int = 0o600) -> None:
        self.content = content
        self.mode = mode


class PowerLossFilesystem(RecordingFilesystem):
    """What a power loss leaves of the tree under `root`: of a directory the entries it had at its last
    `fsync_dir`, of a file the content it had at its last `fsync`. Modes are kept as they were last seen.

    What is there when this is made counts as durable, and `root` itself always is. Only what goes
    through this object is synced: a file written past it is lost unless it was there at the start.
    """

    def __init__(self, root: str | os.PathLike[str]) -> None:
        super().__init__()
        self.root = os.path.abspath(root)
        self._take_as_durable()

    def _take_as_durable(self) -> None:
        self._files: dict[int, _Synced] = {}  # inode -> the file that has it now
        # directory -> the entries a power loss leaves: a file, or None for a directory
        self._entries: dict[str, dict[str, _Synced | None]] = {}
        self._modes = {self.root: stat.S_IMODE(os.stat(self.root).st_mode)}  # of each directory
        for directory, _, names in os.walk(self.root):
            for name in names:
                path = os.path.join(directory, name)
                with open(path, "rb") as handle:
                    self._files[os.stat(path).st_ino] = _Synced(handle.read())
            self._entries[directory] = self._listed(directory)

    def _listed(self, directory: str) -> dict[str, _Synced | None]:
        found: dict[str, _Synced | None] = {}
        with os.scandir(directory) as entries:
            for entry in entries:
                mode = stat.S_IMODE(entry.stat().st_mode)
                if entry.is_dir():
                    found[entry.name], self._modes[entry.path] = None, mode
                else:
                    found[entry.name] = self._files.setdefault(entry.inode(), _Synced())
                    found[entry.name].mode = mode
        return found

    def create(self, path: str) -> int:
        fd = super().create(path)
        self._files[os.fstat(fd).st_ino] = _Synced()  # a new file, even where its inode was another's
        return fd

    def create_temp(self, directory: str, name: str) -> tuple[int, str]:
        fd, path = super().create_temp(directory, name)
        self._files[os.fstat(fd).st_ino] = _Synced()
        return fd, path

    def fsync(self, fd: int) -> None:
        super().fsync(fd)
        with open(self._open[fd], "rb") as handle:
            self._files.setdefault(os.fstat(fd).st_ino, _Synced()).content = handle.read()

    def fsync_dir(self, directory: str) -> None:
        super().fsync_dir(directory)
        path = os.path.abspath(directory)
        if os.path.commonpath([path, self.root]) == self.root:  # not one above it, where others work too
            self._entries[path] = self._listed(directory)

    def rename_new(self, source: str, target: str) -> None:
        super().rename_new(source, target)
        if os.path.isdir(target):  # what was synced of a directory is its own, under either name
            self._entries[os.path.abspath(target)] = dict(self._entries.get(os.path.abspath(source), {}))

    def power_loss(self) -> None:
        """Leave under `root` only what is durable."""
        shutil.rmtree(self.root)
        os.mkdir(self.root)
        self._restore(self.root)
        os.chmod(self.root, self._modes[self.root])
        self._take_as_durable()

    def _restore(self, directory: str) -> None:
        for name, file in self._entries.get(directory, {}).items():
            path = os.path.join(directory, name)
            if file is None:
                os.mkdir(path)
                self._restore(path)
                os.chmod(path, self._modes[path])
            else:
                with open(path, "wb") as handle:
                    handle.write(file.content)
                os.chmod(path, file.mode)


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
