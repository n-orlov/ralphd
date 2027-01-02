"""The run-dir lock (PRD P.1 engine, P.5): a kernel ``flock`` on ``<run dir>/.lock``.

The lock is the ``flock``, never the file's existence: the kernel drops it when its holder dies, so a
killed engine leaves the file behind and no lock. No take of a run's lock blocks, and nothing here
removes the file.

One more lock lives here, which makes no file: for its life a worker holds `try_lock_directory` on its
state directory, and a controller on the journal's.

* `try_lock` takes it exclusively. This is the take an engine keeps for its life and a launcher holds
  across a never-started decision.
* `read_lock` says whether it is free or held and never takes it that way. It asks with a momentary
  *shared* lock, so two readings never read each other as a holder and a reading never creates
  anything. An exclusive take that meets only readings tries again, so a reading does not turn an
  engine away from a free lock: an engine takes its lock from its own process, outside the launcher's
  per-run serialization, under which the launcher reads and decides (P.5).
* `process_holds_lock` says whether one process is the holder: whether `/proc` shows the exclusive
  lock on a descriptor of its own. That the process runs says nothing: an engine gives the lock up
  before it ends, and another may have taken it since.
* `wait_lock_file` is the one take that waits. It is not of a run's lock but of a lock file whose
  holders keep it for a few file operations and one process creation
  (``ralphd.dist.protocol.authority_dir``).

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
# tries of an exclusive take that meets only shared holders, the processor given up between them
_PAST_READERS = 10_000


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
        taken = _take_past_readers(fd)
    finally:
        if not taken:
            os.close(fd)
    return RunLock(path, fd) if taken else None


def _take_past_readers(fd: int) -> bool:
    """Take the exclusive lock unless another holds it exclusively.

    A shared lock that can be had shows that only readings were in the way, each gone in a moment.
    """
    for _ in range(_PAST_READERS):
        if _flock(fd, fcntl.LOCK_EX):
            return True
        if not _flock(fd, fcntl.LOCK_SH):
            return False  # held exclusively
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.sched_yield()
    return False


def wait_lock_file(path: str) -> RunLock:
    """Take the exclusive `flock` of the file at `path`, creating it when absent, and wait for as long as
    another holds it."""
    fd = _open(path, os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
    except BaseException:
        os.close(fd)
        raise
    return RunLock(path, fd)


def try_lock_directory(path: str | os.PathLike[str]) -> RunLock | None:
    """Take the exclusive `flock` of the directory at `path` itself, creating nothing; ``None`` when
    another holds it. `OSError` when there is no such directory."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    taken = False
    try:
        taken = _flock(fd, fcntl.LOCK_EX)
    finally:
        if not taken:
            os.close(fd)
    return RunLock(os.fspath(path), fd) if taken else None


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


def process_holds_lock(pid: int, run_dir: str | os.PathLike[str]) -> bool:
    """Whether the process of that pid now holds the run's exclusive lock.

    A process that is gone, or whose descriptors may not be looked at, is not shown to hold it.
    """
    unshown = (FileNotFoundError, ProcessLookupError, PermissionError)
    try:
        lock = os.stat(lock_path(run_dir), follow_symlinks=False)
        descriptors = os.listdir(f"/proc/{pid}/fd")
    except unshown:
        return False
    for descriptor in descriptors:
        try:
            with open(f"/proc/{pid}/fdinfo/{descriptor}", encoding="ascii", errors="replace") as info:
                if not any(_is_exclusive_flock(line) for line in info):
                    continue
            held = os.stat(f"/proc/{pid}/fd/{descriptor}")
        except unshown:  # closed since it was listed
            continue
        if os.path.samestat(held, lock):
            return True
    return False


def _is_exclusive_flock(line: str) -> bool:
    # "lock:  1: FLOCK  ADVISORY  WRITE <pid> <device>:<inode> 0 EOF", of the open file itself
    fields = line.split()
    return fields[:1] == ["lock:"] and fields[2:5] == ["FLOCK", "ADVISORY", "WRITE"]
