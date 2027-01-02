"""The table of faults that the recovery of a fact a worker owes is probed with.

`probe` runs one `Use` of a fact that is owed after a failed write or sync:

* once clean, which shows the operations of the recovery;
* once for each of those, with that one operation failing with EIO, and, for one on a file that was
  opened, its closing too, once more failing with ENOENT;
* once for each damaged content the caller gives, such as the outer record and its nested body.

Each time nothing that rests on the fact may be written, advertised, sent or begun in the try that
the failure ended, the file stays as it was, and the next try must work. A use that does several
things in turn, each with its own recovery (`Use.in_turns`), may rest on the fact where one of these
ran whole, before the failed operation or anew after it, never on one that the failure interrupted.
A later fact or use is one more `make` or `Use`: nothing here knows which it is given.

`make(root)` leaves the fact owed in a fresh directory and returns its `World`, which carries what
this package may not import: the worker's records and the errors of theirs that stop a use.
"""

from __future__ import annotations

import contextlib
import errno
import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ralphd.dist.lock import RunLock
from ralphd.dist.protocol.durable import Filesystem, UnreadableRecord
from ralphd.testing.distfake.fs import RecordingFilesystem

# the operations a recovery is made of
RECOVERY = (
    "lstat", "make_dir", "list_dir", "open_read", "read_open", "read_range", "open_append", "fsync", "close",
    "fsync_dir",
)
ON_AN_OPEN_FILE = ("read_open", "read_range", "fsync", "close")  # "not found" says no absence here
# the operations that write or send: a recovery comes before the first of these
EFFECTS = ("create", "create_temp", "write", "rename", "sent")
# what a use may raise where a fault stops it, beside what its `World` names
STOPPED = (OSError, UnreadableRecord)

# what makes a fact durable again, in this order: (operation, whether on the directory of the file)
DURABLE = (("open_read", False), ("fsync", False), ("fsync_dir", True))
# what shows only that the file reads well again
READ = (("open_read", False),)


class FaultingFilesystem(RecordingFilesystem):
    """Notes every operation that is tried in `tried`, and fails those it is told to."""

    def __init__(self, *args) -> None:  # `args`: of the filesystem it is mixed over
        super().__init__(*args)
        self.tried: list[tuple[str, str]] = []
        self.failing: Callable[[str, str], bool] = lambda step, path: False  # each time, with EIO
        self.failed: int | None = None  # where in `tried` the fault of `fail_once` came
        self._once: tuple[str, str, int, int] | None = None
        self._reading: dict[int, str] = {}

    def fail_once(self, step: str, path: str, nth: int, code: int) -> None:
        """Fail the `nth` next `step` on `path`, counted from 1, with the error `code`."""
        self._once = (step, path, nth, code)
        self.failed = None

    def sent(self, what: str) -> None:
        """Note that something left the worker."""
        self.tried.append(("sent", what))

    def _try(self, step: str, path: str) -> None:
        self.tried.append((step, path))
        if self._once is not None and self._once[:2] == (step, path):
            _, _, nth, code = self._once
            self._once = (step, path, nth - 1, code)
            if nth == 1:
                self._once, self.failed = None, len(self.tried) - 1
                raise OSError(code, f"no {step}", path)
        if self.failing(step, path):
            raise OSError(errno.EIO, f"no {step}", path)

    def lock_file(self, path: str) -> RunLock:
        self._try("lock_file", path)
        return super().lock_file(path)

    def lstat(self, path: str) -> os.stat_result:
        self._try("lstat", path)
        return super().lstat(path)

    def make_dir(self, path: str, mode: int = 0o777) -> None:
        self._try("make_dir", path)
        super().make_dir(path, mode)

    def list_dir(self, directory: str) -> list[str]:
        self._try("list_dir", directory)
        return super().list_dir(directory)

    def open_read(self, path: str) -> tuple[int, os.stat_result]:
        self._try("open_read", path)
        fd, status = super().open_read(path)
        self._reading[fd] = path
        return fd, status

    def read_open(self, fd: int) -> bytes:
        self._try("read_open", self._reading[fd])
        return super().read_open(fd)

    def read_range(self, fd: int, start: int, stop: int) -> bytes:
        self._try("read_range", self._reading.get(fd, ""))
        return Filesystem.read_range(self, fd, start, stop)

    def create(self, path: str) -> int:
        self._try("create", path)
        return super().create(path)

    def open_append(self, path: str) -> int:
        self._try("open_append", path)
        return super().open_append(path)

    def create_temp(self, directory: str, name: str) -> tuple[int, str]:
        self._try("create_temp", os.path.join(directory, name))
        return super().create_temp(directory, name)

    def write(self, fd: int, data: bytes) -> None:
        self._try("write", self._open[fd])
        super().write(fd, data)

    def truncate(self, fd: int, size: int) -> None:
        self._try("truncate", self._open[fd])
        super().truncate(fd, size)

    def fsync(self, fd: int) -> None:
        self._try("fsync", self._open[fd])
        super().fsync(fd)

    def close(self, fd: int) -> None:
        path = self._open.get(fd) or self._reading.pop(fd, "")
        super().close(fd)  # closed also where it then says it failed
        self._try("close", path)

    def close_read(self, fd: int) -> None:
        self.close(fd)

    def rename(self, source: str, target: str) -> None:
        self._try("rename", target)
        super().rename(source, target)

    def rename_new(self, source: str, target: str) -> None:
        self._try("rename_new", target)
        super().rename_new(source, target)

    def fsync_dir(self, directory: str) -> None:
        self._try("fsync_dir", directory)
        super().fsync_dir(directory)


@dataclass
class World:
    """One worker with a fact that is owed: its records, on `fs`, and the file the fact is of."""

    records: Any  # the worker's records; `state_dir` is read here
    fs: FaultingFilesystem
    path: str
    stops: tuple[type[Exception], ...] = ()  # the records' own errors that stop a use
    of: dict = field(default_factory=dict)  # what else the uses need


@dataclass(frozen=True)
class Use:
    """A use that rests on a fact."""

    attempt: Callable[[World], Awaitable[None]]
    rested: Callable[[World], bool]  # whether anything that rests on the fact was written, sent or begun
    needs: tuple[tuple[str, bool], ...] = DURABLE  # what must have run whole before it rests, `in_turns`
    in_turns: bool = False  # whether one try recovers more than once, each time for a thing of its own


def _ran(world: World, ops: list[tuple[str, str]], needs: tuple[tuple[str, bool], ...]) -> bool:
    """Whether the operations `needs` are among `ops`, in order and before anything left."""
    left = list(needs)
    for step, path in ops:
        if step in EFFECTS:
            break
        if left and step == left[0][0] and path == (os.path.dirname(world.path) if left[0][1] else world.path):
            del left[0]
    return not left


def _recovery(world: World, ops: list[tuple[str, str]]) -> list[tuple[str, str, int, int]]:
    """The faults of the table for the operations `ops` of a clean try: each operation of the recovery
    before anything is written or sent, on the file, its directory or the state directory."""
    directory = os.path.dirname(world.path)
    ours = {world.path, directory, world.records.state_dir}
    seen: dict[tuple[str, str], int] = {}
    faults = []
    for step, path in ops:
        if step in EFFECTS:
            break
        if step not in RECOVERY or path not in ours:
            continue
        nth = seen[step, path] = seen.get((step, path), 0) + 1
        codes = (errno.EIO, errno.ENOENT) if step in ON_AN_OPEN_FILE else (errno.EIO,)
        faults += [(step, path, nth, code) for code in codes]
    return faults


def _content(world: World) -> bytes | None:
    file = Path(world.path)
    return file.read_bytes() if file.exists() else None


async def _try(world: World, use: Use) -> None:
    with contextlib.suppress(*STOPPED, *world.stops):
        await use.attempt(world)


async def probe(
    make: Callable[[Path], Awaitable[World]],
    use: Use,
    root: Path,
    damages: Mapping[str, Callable[[bytes], bytes]],
) -> list[str]:
    """Run the table for `use` and the fact that `make` leaves owed; the names of the faults run."""
    world = await make(root / "clean")
    start = len(world.fs.tried)
    await use.attempt(world)
    assert use.rested(world), "a clean try does not do what rests on the fact"
    faults = _recovery(world, world.fs.tried[start:])
    base = world.records.state_dir
    ran = []
    for number, (step, path, nth, code) in enumerate(faults):
        name = f"{errno.errorcode[code]} at {step} {os.path.relpath(path, base)} #{nth}"
        world = await make(root / f"fault-{number}")
        where = os.path.join(world.records.state_dir, os.path.relpath(path, base))
        start, held = len(world.fs.tried), _content(world)
        world.fs.fail_once(step, os.path.normpath(where), nth, code)
        await _try(world, use)
        assert world.fs.failed is not None, f"{name}: the fault never came"
        if not use.in_turns:
            assert not use.rested(world), f"{name}: rested on what was not recovered"
            assert _content(world) == held, f"{name}: the file is not as it was"
        elif use.rested(world):
            ops = world.fs.tried[start:]
            at = world.fs.failed - start
            # a failure after anything left is one the recovery was whole before
            assert _ran(world, ops[:at], use.needs) or _ran(world, ops[at + 1 :], use.needs), (
                f"{name}: rested on what was not recovered"
            )
        await use.attempt(world)
        assert use.rested(world), f"{name}: the next try does not work"
        ran.append(name)
    for number, (name, damage) in enumerate(damages.items()):
        world = await make(root / f"damage-{number}")
        file = Path(world.path)
        held = file.read_bytes()
        file.write_bytes(damage(held))
        await _try(world, use)
        assert not use.rested(world), f"damaged {name}: rested on it"
        file.write_bytes(held)
        await use.attempt(world)
        assert use.rested(world), f"damaged {name}: does not work once it reads well again"
        ran.append(f"damaged {name}")
    return ran
