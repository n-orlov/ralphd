"""The run-dir lock (PRD P.1 engine, P.5): a kernel ``flock`` on ``<run dir>/.lock``.

The lock is the ``flock``, never the file's existence: the kernel drops it when its holder dies, so a
killed engine leaves the file behind and no lock. Nothing here blocks, and nothing here removes the
file.

* `try_lock` takes it exclusively. This is the take an engine keeps for its life and a launcher holds
  across a never-started decision.
* `read_lock` says whether it is free or held and never takes it that way. It asks with a momentary
  *shared* lock, so two readings never read each other as a holder and a reading never creates
  anything. An exclusive take that races a reading can still find the lock busy, which is why the
  launcher reads under the same per-run serialization as its decisions (P.5).

Only "another descriptor holds it" reads as held. Any other failure raises `OSError`: an error is
neither a free lock nor a held one.
"""

from __future__ import annotations

import enum
import errno
import fcntl
import os
import stat

LOCK_FILE = ".lock"


class LockState(enum.Enum):
    FREE = "free"
    HELD = "held"


def lock_path(run_dir: str | os.PathLike[str]) -> str:
    return os.path.join(os.fspath(run_dir), LOCK_FILE)


class RunLock:
    """A held run-dir lock: kept until `release`, or until the holding process dies."""

    def __init__(self, path: str, fd: int) -> None:
        self.path = path
        self._fd: int | None = fd

    @property
    def held(self) -> bool:
        return self._fd is not None

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)

    def __enter__(self) -> RunLock:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def _open(path: str, flags: int) -> int:
    # a symlink, a FIFO or a directory at the path is nobody's lock file
    fd = os.open(path, flags | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(errno.EINVAL, "the lock file is not a regular file", path)
    return fd


def _flock(fd: int, mode: int) -> bool:
    try:
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def try_lock(run_dir: str | os.PathLike[str]) -> RunLock | None:
    """Take the run's lock without waiting; ``None`` when another holder has it.

    The run directory and the lock file are created when absent: a never-started decision locks a
    run no engine has touched.
    """
    os.makedirs(run_dir, exist_ok=True)
    return try_lock_file(lock_path(run_dir))


def try_lock_file(path: str) -> RunLock | None:
    """Take the exclusive `flock` of the file at `path` without waiting, creating it when absent."""
    fd = _open(path, os.O_RDWR | os.O_CREAT)
    taken = False
    try:
        taken = _flock(fd, fcntl.LOCK_EX)
    finally:
        if not taken:
            os.close(fd)
    return RunLock(path, fd) if taken else None


def read_lock(run_dir: str | os.PathLike[str]) -> LockState:
    """Whether the run's lock is free or held. A run with no lock file has a free lock."""
    try:
        fd = _open(lock_path(run_dir), os.O_RDONLY)
    except FileNotFoundError:
        return LockState.FREE
    try:
        return LockState.FREE if _flock(fd, fcntl.LOCK_SH) else LockState.HELD
    finally:
        os.close(fd)
