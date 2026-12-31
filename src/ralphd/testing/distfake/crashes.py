"""A process that is killed, or a step that is cut, at a named point of P.2.2 and P.14, with a power
loss that keeps or loses what was not synced.

`CrashFilesystem` is the filesystem seam of such a process, over the real files under `root`. `arm`
names a point and what happens there:

* without a `Loss` the process only ends: what it wrote stays, and what it did not sync is still not
  synced, so that a later power loss can take it;
* with a `Loss` the power goes too, and of what was not synced stays what the `Loss` says.

By default the step is cut: `Killed` is raised, and the object does nothing until `restart`, as a dead
process does; its files are closed and its locks free. With ``end=KILL`` the process that runs this is
killed (SIGKILL), for a test that runs one of its own; give both processes the same `state` file, and
the second knows what the first did not sync.

A `Point` is an operation of the seam on a file, or a place the seam does not see (the catalogue's
commit, an effect), which the test's code says it has reached with `reach`. `arm` once more for each
further kill, to come in the recovery from the one before.

The catalogue is SQLite's to sync, past the seam: keep it outside `root`.
"""

from __future__ import annotations

import collections
import contextlib
import os
import pickle
import signal
from dataclasses import dataclass
from typing import NamedTuple

from ralphd.dist.lock import RunLock
from ralphd.dist.protocol.durable import Filesystem
from ralphd.testing.distfake.faults import FaultingFilesystem
from ralphd.testing.distfake.fs import PowerLossFilesystem, _Synced

# the names of the controller's two files, which this package may not import; a test holds them equal
JOURNAL = "journal.jsonl"
MARK = "mark.json"

CUT = "cut"
KILL = "kill"


class Killed(BaseException):
    """The process is dead. No `except Exception` or `except OSError` of the code under test takes it."""


@dataclass(frozen=True)
class Point:
    """Just after the operation `step` of the seam on the file named `file` (of `fsync_dir`, on the
    directory that holds it), or just before it. A temporary file counts as the one it is to be. Without
    a `step` the point is one that the test's code reaches."""

    name: str
    step: str | None = None
    file: str = ""
    before: bool = False

    def on(self, path: str) -> bool:
        if self.step == "fsync_dir":
            return os.path.lexists(os.path.join(path, self.file))
        return os.path.basename(path) == self.file


# P.2.2, in order: the five points of a counted change
DECIDED = Point("decided", "write", JOURNAL, before=True)  # the statements ran, nothing is appended
APPENDED = Point("appended", "write", JOURNAL)  # before the append's fsync returned
JOURNALLED = Point("journalled", "fsync", JOURNAL)
MARKED = Point("marked", "fsync_dir", MARK)  # the commit point
COMMITTED = Point("committed")  # the catalogue committed, no effect yet
MARK_RENAMED = Point("mark_renamed", "rename", MARK)  # within step 4: the directory is not yet synced

# P.14's rows past the two files. The task that writes the file of one of them may name it as a step.
RESERVED = Point("reserved")  # the reservation of a resume, before its outage
REFUSED = Point("refused")  # at the worker: the refusal written, nothing else
UNCONSUMED = Point("unconsumed")  # at the launcher: starting, armed or committed; the permit not consumed
CONSUMED = Point("consumed")  # at the launcher: the permit consumed
SIGNALLED = Point("signalled")  # at the launcher: the signal sent, `signalled` not written

P22 = (DECIDED, APPENDED, JOURNALLED, MARKED, COMMITTED)
P14 = (RESERVED, REFUSED, UNCONSUMED, CONSUMED, SIGNALLED)


@dataclass(frozen=True)
class Loss:
    """What a power loss does with what no sync confirmed."""

    # of what was written to a file: "lost", "kept", or "torn", where the first half of what was
    # appended stays
    data: str = "lost"
    names: bool = False  # whether a rename, a new directory entry and a removal stay

    def __post_init__(self) -> None:
        if self.data not in ("lost", "kept", "torn"):
            raise ValueError(f"data is lost, kept or torn, not {self.data!r}")


LOST = Loss()


class _Armed(NamedTuple):
    point: Point
    loss: Loss | None
    nth: int
    end: str


class CrashFilesystem(FaultingFilesystem, PowerLossFilesystem):
    """See the module. `crashed` names the points at which it ended, in order. It also fails single
    operations, as a `FaultingFilesystem` does."""

    def __init__(self, root: str | os.PathLike[str], state: str | os.PathLike[str] | None = None) -> None:
        super().__init__(root)
        self.dead = False
        self.crashed: list[str] = []
        self._armed: collections.deque[_Armed] = collections.deque()
        self._seen = 0  # how often the first of `_armed` was passed
        self._locks: list[RunLock] = []
        self._target: dict[str, str] = {}  # a temporary file -> the file it is to be
        self._state = None if state is None else os.fspath(state)
        if self._state is not None and os.path.exists(self._state):
            with open(self._state, "rb") as handle:  # the test's own, of the process before
                self._files, self._entries, self._modes = pickle.load(handle)

    def arm(self, point: Point, loss: Loss | None = None, *, nth: int = 1, end: str = CUT) -> None:
        """End the process where it passes `point` for the `nth` time, counted from the crash armed
        before this one, or from now."""
        if end not in (CUT, KILL):
            raise ValueError(f"a process ends by {CUT} or {KILL}, not {end!r}")
        self._armed.append(_Armed(point, loss, nth, end))

    def reach(self, name: str) -> None:
        """The code has come to the point `name`, which the seam does not see."""
        self._alive()
        if self._armed and self._armed[0].point.step is None and self._armed[0].point.name == name:
            self._passed()

    def restart(self) -> None:
        """A new process over what is there."""
        self.dead = False

    def save(self) -> None:
        """Keep what is not synced, for the process after this one."""
        if self._state is not None:
            with open(self._state, "wb") as handle:
                pickle.dump((self._files, self._entries, self._modes), handle)

    def power_loss(self, loss: Loss = LOST) -> None:
        """Leave under `root` what is durable and what `loss` keeps beside it, and count that as
        durable."""
        if loss.names:
            for directory, _, _ in os.walk(self.root):
                self._entries[directory] = self._listed(directory)
        if loss.data != "lost":
            for directory, _, names in os.walk(self.root):
                for name in names:
                    with open(os.path.join(directory, name), "rb") as handle:
                        written = handle.read()
                        file = self._files.setdefault(os.fstat(handle.fileno()).st_ino, _Synced())
                    file.content = written if loss.data == "kept" else _torn(file.content, written)
        super().power_loss()

    def lock(self, run_dir: str) -> RunLock | None:
        self._alive()
        if (lock := super().lock(run_dir)) is not None:
            self._locks.append(lock)
        return lock

    def unlock(self, lock: RunLock) -> None:
        self._alive()
        super().unlock(lock)
        self._locks.remove(lock)

    def _alive(self) -> None:
        if self.dead:
            raise Killed(f"the process ended at {self.crashed[-1]}")

    def _path_of(self, step: str, args: tuple) -> str:
        """The path that the operation `step` with `args` is on, of a temporary file its target's."""
        if step in ("write", "truncate", "fsync", "close", "read_open", "read_range"):
            path = self._open.get(args[0]) or self._reading.get(args[0], "")
        elif step in ("rename", "rename_new"):
            path = args[1]
        elif step == "create_temp":
            path = os.path.join(args[0], args[1])
        else:
            path = str(args[0])
        return self._target.get(path, path)

    def _at(self, step: str, path: str, before: bool) -> None:
        if not self._armed:
            return
        point = self._armed[0].point
        if point.step == step and point.before is before and point.on(path):
            self._passed()

    def _passed(self) -> None:
        self._seen += 1
        armed = self._armed[0]
        if self._seen < armed.nth:
            return
        self._armed.popleft()
        self._seen = 0
        self.crashed.append(armed.point.name)
        self.dead = True
        for fd in [*self._open, *self._reading]:  # a dead process holds nothing open
            with contextlib.suppress(OSError):
                os.close(fd)
        self._open.clear()
        self._reading.clear()
        while self._locks:
            self._locks.pop().release()
        if armed.loss is not None:
            self.power_loss(armed.loss)
        if armed.end == KILL:
            self.save()
            os.kill(os.getpid(), signal.SIGKILL)
        self._alive()


def _torn(synced: bytes, written: bytes) -> bytes:
    """What a torn append leaves: `synced` and the first half of what was appended to it."""
    if not written.startswith(synced):
        return synced
    return written[: len(synced) + (len(written) - len(synced)) // 2]


def _stepped(step: str):
    def operation(self: CrashFilesystem, *args):
        self._alive()
        path = self._path_of(step, args)
        self._at(step, path, before=True)
        result = getattr(super(CrashFilesystem, self), step)(*args)
        if step == "create_temp":
            self._target[result[1]] = path
        self._at(step, path, before=False)
        return result

    operation.__name__ = step
    return operation


# every operation of the seam, so that a dead process does none; `read` and `close_read` are made of these
for _step in (name for name, found in vars(Filesystem).items() if callable(found) and name[0] != "_"):
    if _step not in ("lock", "unlock", "read", "close_read"):
        setattr(CrashFilesystem, _step, _stepped(_step))
