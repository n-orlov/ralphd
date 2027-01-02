"""Every pair of failures: an operation of one use fails, then an operation of the next use.

`run_pairs` takes how a worker is made and two uses of its records, and lists nothing by hand:

* it runs the first use undisturbed, and notes each filesystem operation of it;
* for each of these it starts afresh, lets that one fail, and notes the operations of the next use;
* for each of those it starts afresh once more, lets the first fail and then the second, and then lets
  everything succeed.

Failures that leave the very same worker and files (`_state`) have the same sequel, which is run once and
counted for each.

An operation fails with EIO before it did anything, but for one that says it failed when it was done
(a close); a write fails also when it was half done. None says "not found" of a thing that is there:
that would be no failure, but the word that nothing is there.

One judge decides every pair, whatever the uses are:

* after an attempt that a failure ended, each file holds what it held before, or what the use writes,
  whole; a file that is appended to may also hold a torn tail beside that, and after an append that
  was refused it may have lost the torn last line it had; nothing else is taken from it;
* a check comes before the change that rests on it: where one of a file fails, the attempt does not change
  that file, not even to what the use writes, but for a torn last line that it may have dropped. A check is a
  look, a listing, an opening, a reading, and a sync that was done already since the change; what only
  prepares the change, as the making of its directory or of a temporary file, counts as one. One of a
  directory is a check of each buffer in it, and to an attempt that appends any check is one of the buffer.
  Only a use that `reads_back` the record it made durable may fail in that. A failed sync excuses a change
  only as one that the change needs: of that file, of its directory, or of a directory above while its
  own entry that leads to the file is not durable. A sync of any other path excuses nothing, also of a
  directory above whose entry is durable, whether what was changed is durable or not;
* an attempt writes nothing more to a file once an operation on it, or a look at its directory, failed in
  that same attempt, also where it recovered the file since;
* nothing is appended to a buffer, nothing of it is written anew, and no use says a thing (`World.say`:
  it was advertised, sent or acknowledged) that rests on a file, unless since the last failure on that
  file it was read well, and then it and its directory were synced;
* what is said is durable at that moment, and still at the end, and a power loss then leaves it;
* the next attempt succeeds, and another run goes on after each failure, and a new process
  over what the power loss left goes on too.

A use is an attempt that may raise, and a sign that it did its work. This package may not import the
worker's records, so `World` carries them, and what makes them anew.

The authority directory of a node is not the worker's alone, and its two writes of a launch are here: a
request for a start, which writes the permit, and a refusal (`AUTHORITY_ITEMS`). No request number is used
twice, so the next request after a failed one may pass over the number that the failed one left (a use's
`between`).
"""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, is_dataclass
from typing import Any, NamedTuple

from ralphd.dist.protocol import authority_dir, codec
from ralphd.dist.protocol.durable import Filesystem, is_temporary
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.faults import STOPPED

APPENDED = ".jsonl"  # the files that are appended to
READS = ("read_open", "read_range")
LOOKS = ("lstat", "list_dir")
WRITES = ("create", "create_temp", "write", "rename", "rename_new", "truncate")
CHECKS = (*LOOKS, "open_read", *READS, "close_read", "open_append")
PREPARES = ("make_dir", "create", "create_temp", "rename", "rename_new")  # these too come before a file is changed
SYNCS = ("fsync", "close", "fsync_dir")  # what makes a change durable; the same one again is a check


class Fault(NamedTuple):
    """The `at`-th operation of an attempt fails."""

    at: int
    step: str
    path: str
    part: bool = False  # of a write: half of it was done

    def __str__(self) -> str:
        return f"EIO at {self.step} {self.path} (#{self.at}{', half done' if self.part else ''})"


class _HalfDone(OSError):
    """A write that is to fail when half of it was done."""


class _File:
    """One file: its content, and that as last synced."""

    def __init__(self, inode: int) -> None:
        self.inode = inode
        self.data = b""
        self.synced = b""


class PairFilesystem(Filesystem):
    """A filesystem in memory, from `root` on. It notes each operation of an attempt, lets one of them
    fail, and judges as they come what may be done and said after a failure.

    A look past this seam finds nothing at `root`. Of a directory a power loss leaves the entries it had
    at its last sync, and of a file the content it had at its last."""

    def __init__(self, root: str) -> None:
        self.root = root
        self._files: dict[str, _File | None] = {root: None}  # by path; None is a directory
        self._kept: dict[str, dict[str, _File | None]] = {root: {}}  # directory -> its synced entries
        self._open: dict[int, tuple[str, _File]] = {}
        self._made = 0
        self.failing: Callable[[str, str], bool] = lambda step, path: False  # each time, with EIO
        self.noted: list[tuple[str, str]] = []  # (step, path), of one attempt
        self.fault: Fault | None = None
        self.fired = False
        self.wrong: list[str] = []
        self._target: dict[str, str] = {}  # a temporary file -> the file it is to be
        # a file on which something failed -> how far it was recovered since: 0 not, 1 read, 2 synced
        # itself; back from 2 by its directory's sync
        self.owed: dict[str, int] = {}
        self.ended: set[str] = set()  # what failed in this attempt, a directory only by a look
        self.before: dict[str, bytes] | None = None  # the files as the attempt found them
        # the checks that failed in it: (step, path, the files whose change that does not refuse)
        self.refused: list[tuple[str, str, set[str]]] = []
        self.appends = self.reads_back = False  # as the use of the attempt has them

    def attempt(self, fault: Fault | None = None, appends: bool = False, reads_back: bool = False) -> None:
        """An attempt starts, in which `fault` comes. The others are those of its `Use`."""
        self.noted, self.fault, self.fired = [], fault, False
        self.before, self.appends, self.reads_back = self.files(), appends, reads_back
        self.ended.clear()
        self.refused.clear()

    def _try(self, step: str, path: str) -> None:
        # on a new file that has not taken the place of one that is appended to, which stays as it was
        beside = step == "create_temp" or (step not in ("rename", "rename_new") and path in self._target)
        path = self._target.get(path, path)
        beside = beside and path.endswith(APPENDED)
        fault, at = self.fault, len(self.noted)
        self.noted.append((step, path))
        if fault is not None and fault.at == at:
            assert (step, path) == (fault.step, os.path.normpath(os.path.join(self.root, fault.path))), (
                f"{fault} is now {step} {path}: the attempts are not alike"
            )
            self.fired = True
            if not beside:
                self._failed(step, path)
            raise (_HalfDone if fault.part else OSError)(errno.EIO, f"no {step}", path)
        if self.failing(step, path):  # as the making of a world has it
            if not beside:
                self._failed(step, path)
            raise OSError(errno.EIO, f"no {step}", path)
        if step in WRITES and (path in self.ended or os.path.dirname(path) in self.ended):
            self.wrong.append(f"{step} of {os.path.relpath(path, self.root)} by the attempt that failed on it")
        if step in ("write", "create_temp") and path.endswith(APPENDED):
            self.rest(f"{step} of", [path])
        self._worked(step, path)

    def _failed(self, step: str, path: str) -> None:
        """What a failure of `step` on `path` leaves owed. On a directory it is a failure on each file in
        it that a power loss would now take back: a new name, or an old one with new content. A sync of the
        directory that fails is also one on the file in it that the attempt worked on last, and a look
        that fails one on every buffer in it, for an append rests on that look. A record that is whole
        and durable loses nothing by a look."""
        self._refuses(step, path)
        if step in LOOKS or self._files.get(path) is not None:
            self.ended.add(path)
        inside = self._in(path)
        last = next((one for _, one in reversed(self.noted[:-1]) if os.path.dirname(one) == path), None)
        looked = step in LOOKS
        for name in inside:
            if (name.endswith(APPENDED) if looked else name == last) or self.durable(name) != self.data(name):
                self.owed[name] = 0
        if not inside:
            self.owed[path] = 0

    def _refuses(self, step: str, path: str) -> None:
        """The failure of `step` on `path` refuses the change of what it is a check of, or prepares: note it,
        with the files whose change was there before and is not refused by it."""
        if self.before is None or step not in (*CHECKS, *PREPARES, *SYNCS):
            return
        done = {
            name
            for name, now in self.files().items()
            if now != self.before.get(name)
            and (
                (step in SYNCS and self._makes_durable(step, path, name))
                or (self.reads_back and not name.endswith(APPENDED) and self.durable(name) == now)
            )
        }
        self.refused.append((step, path, done))

    def between(self, appends: bool) -> None:
        """One of the whole steps of an attempt that has several is done: what a failed check of it
        refuses is judged now, and is none of the next, which appends to a buffer or does not."""
        self.over()
        self.before, self.appends = self.files(), appends
        self.ended.clear()

    def over(self) -> None:
        """The attempt ended: find each file that it changed although a check of it failed, whether before
        the check or after."""
        before, now = self.before or {}, self.files()
        for step, path, done in self.refused:
            for name in before.keys() | now.keys():
                buffer = name.endswith(APPENDED)
                of_it = path == name or (buffer and (self.appends or name.startswith(path + os.sep)))
                if not of_it or name in done or now.get(name) == (was := before.get(name)):
                    continue
                if was is None or now.get(name) != _whole(name, was):
                    changed = os.path.relpath(name, self.root)
                    self.wrong.append(f"{changed} was changed, and a check of it failed: {step}")
        self.refused.clear()

    def _makes_durable(self, step: str, path: str, name: str) -> bool:
        """Whether the sync just noted is one that the last change of the file `name` needs, and not one
        more: of the file, of its directory, or of a directory above whose entry that leads to the file is
        not durable. A worker that did not see the file's directory synced syncs it once after a change, also
        where it was durable."""
        if path != name and not name.startswith(path + os.sep):
            return False
        if path not in (name, os.path.dirname(name)):
            return os.path.relpath(name, path).split(os.sep)[0] not in self._kept[path]
        since = self.noted[:-1]
        while since and not (since[-1][0] in WRITES and since[-1][1] == name):
            since.pop()
        return (step, path) not in self.noted[len(since) : -1]

    def _in(self, directory: str) -> list[str]:
        """The paths of the files in `directory`, but for the temporary ones."""
        return [path for path in self.files() if os.path.dirname(path) == directory]

    def _worked(self, step: str, path: str) -> None:
        if step in READS:
            if self.owed.get(path) == 0:
                self.owed[path] = 1
        elif step == "fsync":
            if self.owed.get(path) == 1:
                self.owed[path] = 2
        elif step in ("rename", "rename_new"):  # a new file, synced before this
            if path in self.owed:
                self.owed[path] = 2
        elif step == "fsync_dir":
            for name in [one for one, stage in self.owed.items() if stage == 2 and os.path.dirname(one) == path]:
                del self.owed[name]

    def rest(self, what: str, paths: Iterable[str]) -> None:
        """Something is done that rests on the files at `paths`."""
        for path in paths:
            if (stage := self.owed.get(path)) is not None and path in self._files:
                done = ("not read well", "read and not synced", "synced without its directory")[stage]
                self.wrong.append(f"{what} {os.path.relpath(path, self.root)}, {done} since it failed")

    # ---- the operations -----------------------------------------------------------------------------

    def _at(self, path: str, directory: bool = False) -> _File:
        """The file, or the directory, at `path`."""
        if path not in self._files:
            raise FileNotFoundError(errno.ENOENT, "nothing is there", path)
        if (self._files[path] is None) != directory:
            raise OSError(errno.EISDIR if self._files[path] is None else errno.ENOTDIR, "of the other kind", path)
        return self._files[path]

    def _opened(self, path: str, file: _File) -> int:
        fd = os.open(os.devnull, os.O_RDONLY | os.O_CLOEXEC)  # a real one, that any close takes
        self._open[fd] = path, file
        return fd

    def _new(self, path: str) -> int:
        self._at(os.path.dirname(path), directory=True)
        if path in self._files:
            raise FileExistsError(errno.EEXIST, "it is there", path)
        self._made += 1
        self._files[path] = _File(self._made)
        return self._opened(path, self._files[path])

    def lock_file(self, path: str) -> str:
        """Nothing else is in this memory to wait for; taking the lock can fail all the same."""
        self._try("lock_file", path)
        return path

    def unlock(self, lock: str) -> None:
        pass

    def lstat(self, path: str) -> os.stat_result:
        self._try("lstat", path)
        if path not in self._files:
            raise FileNotFoundError(errno.ENOENT, "nothing is there", path)
        file = self._files[path]
        mode, inode, size = (stat.S_IFDIR, 0, 0) if file is None else (stat.S_IFREG, file.inode, len(file.data))
        return os.stat_result((mode | 0o600, inode, 0, 1, 0, 0, size, 0, 0, 0))

    def make_dir(self, path: str, mode: int = 0o777) -> None:
        self._try("make_dir", path)
        if path not in self._files:
            self._at(os.path.dirname(path), directory=True)
            self._files[path], self._kept[path] = None, {}

    def list_dir(self, directory: str) -> list[str]:
        self._try("list_dir", directory)
        self._at(directory, directory=True)
        return sorted(self._entries(directory))

    def _entries(self, directory: str) -> dict[str, _File | None]:
        return {os.path.basename(path): file for path, file in self._files.items() if os.path.dirname(path) == directory}

    def open_read(self, path: str) -> tuple[int, os.stat_result]:
        self._try("open_read", path)
        fd = self._opened(path, self._at(path))
        return fd, os.stat_result((stat.S_IFREG | 0o600, 0, 0, 1, 0, 0, 0, 0, 0, 0))

    def read_open(self, fd: int) -> bytes:
        path, file = self._open[fd]
        self._try("read_open", path)
        return file.data

    def read_range(self, fd: int, start: int, stop: int) -> bytes:
        path, file = self._open[fd]
        self._try("read_range", path)
        return file.data[start:stop]

    def create(self, path: str) -> int:
        self._try("create", path)
        fd = self._new(path)
        self.owed.pop(path, None)  # it is new: nothing was there that could be owed
        return fd

    def open_append(self, path: str) -> int:
        self._try("open_append", path)
        return self._opened(path, self._at(path))

    def create_temp(self, directory: str, name: str) -> tuple[int, str]:
        self._try("create_temp", os.path.join(directory, name))
        path = os.path.join(directory, f".{name}.{self._made}.tmp")
        self._target[path] = os.path.join(directory, name)
        return self._new(path), path

    def write(self, fd: int, data: bytes) -> None:
        path, file = self._open[fd]
        try:
            self._try("write", path)
        except _HalfDone as exc:
            file.data += data[: len(data) // 2]
            raise OSError(exc.errno, exc.strerror, exc.filename) from None
        file.data += data

    def truncate(self, fd: int, size: int) -> None:
        path, file = self._open[fd]
        self._try("truncate", path)
        file.data = file.data[:size]

    def fsync(self, fd: int) -> None:
        path, file = self._open[fd]
        self._try("fsync", path)
        file.synced = file.data

    def close(self, fd: int) -> None:
        os.close(fd)  # also where it then says it failed
        self._try("close", self._open.pop(fd)[0])

    def close_read(self, fd: int) -> None:
        os.close(fd)
        self._try("close_read", self._open.pop(fd)[0])

    def rename(self, source: str, target: str) -> None:
        self._try("rename", target)
        self._files[target] = self._at(source)
        del self._files[source]

    def rename_new(self, source: str, target: str) -> None:
        self._try("rename_new", target)
        if target in self._files:
            raise FileExistsError(errno.EEXIST, "it is there", target)
        self._files[target] = self._at(source)
        del self._files[source]

    def unlink(self, path: str) -> None:
        self._try("unlink", path)
        self._at(path)
        del self._files[path]

    def fsync_dir(self, directory: str) -> None:
        self._try("fsync_dir", directory)
        self._at(directory, directory=True)
        self._kept[directory] = self._entries(directory)

    # ---- what is there, for a test ------------------------------------------------------------------

    def files(self) -> dict[str, bytes]:
        """The content of each file that is no temporary one."""
        return {
            path: file.data
            for path, file in self._files.items()
            if file is not None and not is_temporary(os.path.basename(path))
        }

    def data(self, path: str) -> bytes | None:
        file = self._files.get(path)
        return None if file is None else file.data

    def tear(self, path: str, part: bytes) -> None:
        """Put `part` at the end of the file at `path`, as an append did that failed on the way."""
        self._at(path).data += part

    def durable(self, path: str) -> bytes | None:
        """What a power loss now would leave of the file at `path`, ``None`` for nothing."""
        directory = os.path.dirname(path)
        while directory != self.root:
            above, name = os.path.split(directory)
            if name not in self._kept[above]:
                return None
            directory = above
        file = self._kept.get(os.path.dirname(path), {}).get(os.path.basename(path))
        return None if file is None else file.synced

    def state(self) -> list[Any]:
        """What is there, what a power loss would leave, and what is owed."""
        numbered = {
            path: None if file is None else [file.inode, file.data, file.synced] for path, file in self._files.items()
        }
        kept = {
            directory: {name: file and [file.inode, file.synced] for name, file in entries.items()}
            for directory, entries in self._kept.items()
        }
        return [numbered, kept, self.owed]

    def power_loss(self) -> None:
        """Leave only what is durable."""
        kept, self._files, self._kept = self._kept, {self.root: None}, {self.root: {}}
        directories = [self.root]
        for directory in directories:
            self._kept[directory] = kept[directory]
            for name, file in kept[directory].items():
                path = os.path.join(directory, name)
                self._files[path] = file
                if file is None:
                    directories.append(path)
                else:
                    file.data = file.synced
        self.owed.clear()  # nothing is held of any file


Claim = Callable[[Callable[[str], bytes | None]], bool]


@dataclass
class World:
    """One worker: its records, on `fs`, and what it said."""

    records: Any
    fs: PairFilesystem
    start: Callable[[PairFilesystem], Any]  # the records of a new process over the same files
    stops: tuple[type[Exception], ...] = ()  # the records' own errors that end an attempt
    of: dict = field(default_factory=dict)  # what else the uses need
    # of each kind of thing in `of` that is not plain, all that a later attempt can depend on
    shown: Mapping[type, Callable[[Any], Any]] = field(default_factory=dict)
    claims: list[tuple[str, Claim]] = field(default_factory=list)

    def say(self, what: str, claim: Claim, *rests: str) -> None:
        """`what` was advertised, sent or acknowledged. It rests on the files at `rests`, and says what
        `claim` finds true of them, given what reads a path."""
        self.fs.rest(what, rests)
        self.claims.append((what, claim))
        if not claim(self.fs.durable):
            self.fs.wrong.append(f"{what}, which is not durable")

    def restart(self) -> None:
        """A new process, which holds nothing. A record's file was synced before it got its name, so one
        that a power loss leaves is owed nothing to a process that did not see the failure."""
        for path in [one for one in self.fs.owed if not one.endswith(APPENDED)]:
            if self.fs.durable(path) == self.fs.data(path):
                del self.fs.owed[path]
        self.records, self.of = self.start(self.fs), {}


@dataclass(frozen=True)
class Use:
    attempt: Callable[[World], Awaitable[None]]
    did: Callable[[World], bool]  # whether an attempt, this one or one before, did what the use is for
    appends: bool = False  # whether it appends to a buffer: only then may a refused attempt change one
    reads_back: bool = False  # whether it reads a record again after it made it durable
    # whether `found` of a file is on the way from `was` to `wanted`, where a failed attempt may leave
    # what is neither: (was, found, wanted)
    between: Callable[[bytes | None, bytes | None, bytes | None], bool] | None = None


def _faults(fs: PairFilesystem) -> list[Fault]:
    """Each way in which one of the operations just noted can fail."""
    found = []
    for at, (step, path) in enumerate(fs.noted):
        path = os.path.relpath(path, fs.root)
        found.append(Fault(at, step, path))
        if step == "write":
            found.append(Fault(at, step, path, part=True))
    return found


def _whole(path: str, data: bytes | None) -> bytes:
    """What `path` held, without the torn tail of an append."""
    data = data or b""
    return data[: data.rfind(b"\n") + 1] if path.endswith(APPENDED) else data


def _on_the_way(found: bytes, was: bytes, wanted: bytes) -> bool:
    """Whether `found` is on the way from `was` to `wanted` in a file that is appended to and trimmed in
    one use: it has all of `was` and a part of what `wanted` appends, trimmed off as far as `wanted` is,
    or not yet."""
    at = 0  # where in `was` the lines start that `wanted` begins with: what is below is trimmed off
    while at < len(was) and not wanted.startswith(was[at:]):
        at = was.index(b"\n", at) + 1
    if at == len(was) and was:  # nothing of `was` is in `wanted`
        return found.startswith(was) and wanted.startswith(found)
    history = was + wanted[len(was) - at :]
    return any(history[cut:].startswith(found) and cut + len(found) >= len(was) for cut in (0, at))


def left_wrong(
    before: dict[str, bytes], now: dict[str, bytes], after: dict[str, bytes], appends: bool,
    between: Callable[[bytes | None, bytes | None, bytes | None], bool] | None = None,
) -> list[str]:
    """The files that an attempt which a failure ended left neither as they were in `before`, nor as they
    are `after` the use succeeds. A file that is appended to may be on the way there, by the attempt of a
    use that `appends`: without the torn last line it had, and with a part of what comes after. One that
    trims too may leave that part without its trim."""
    wrong = []
    for path in before.keys() | now.keys():
        was, found, wanted = before.get(path), now.get(path), after.get(path)
        if found in (was, wanted) or (between is not None and between(was, found, wanted)):
            continue
        if not (appends and path.endswith(APPENDED) and found is not None
                and _on_the_way(found, _whole(path, was), wanted or b"")):
            wrong.append(path)
    return wrong


def _plain(value: Any) -> Any:
    """`value` as something to compare, made of plain ones alone; `TypeError` for any other."""
    if value is None or isinstance(value, (bool, int, float, str, bytes)):
        return value
    if isinstance(value, Mapping):
        return frozenset((_plain(key), _plain(one)) for key, one in value.items())
    if isinstance(value, (set, frozenset)):
        return frozenset(map(_plain, value))
    if is_dataclass(value):
        return type(value).__name__, _plain(vars(value))
    if isinstance(value, (list, tuple)):
        return tuple(map(_plain, value))
    raise TypeError(f"{value!r} is not plain")


def _itself(value: Any) -> Any:
    return value


def _state(world: World) -> Any:
    """All that a later attempt can depend on."""
    left_out = ("fs", "serializer", "authority")
    records = {name: value for name, value in vars(world.records).items() if name not in left_out}
    of = {name: world.shown.get(type(value), _itself)(value) for name, value in world.of.items()}
    return _plain([records, of, world.fs.state(), [what for what, _ in world.claims], world.fs.wrong])


async def _attempt(world: World, use: Use, fault: Fault | None = None) -> bool:
    """Whether an error ended the attempt, in which `fault` comes."""
    world.fs.attempt(fault, use.appends, use.reads_back)
    try:
        await use.attempt(world)
    except (*STOPPED, *world.stops):
        return True
    finally:
        world.fs.over()
    return False


async def run_pairs(
    make: Callable[[], Awaitable[World]], first: Use, then: Use, other: Callable[[World], Awaitable[None]],
    part: tuple[int, int] = (0, 1),
) -> int:
    """Run and judge every pair of `first` and `then`; how many there are. `other` is what another run
    does, whose files are well: it raises where that does not go on. With `part`, `(i, k)`, only the
    pairs of the i-th of every k first failures: the k parts together are all of them."""

    async def after_the_first(fault: Fault) -> World:
        world = await make()
        before = world.fs.files()
        await _attempt(world, first, fault)
        assert world.fs.fired, f"{fault}: it never came"
        wrong = left_wrong(before, world.fs.files(), done, first.appends, first.between)
        assert not wrong, f"{fault}: a file is not as it was: {wrong}"
        return world

    async def judged(world: World, name: str, before: dict[str, bytes]) -> None:
        """Let everything succeed, after an attempt from `before` in which a failure came."""
        left = world.fs.files()
        assert not await _attempt(world, then) and then.did(world), f"{name}: the next attempt does not succeed"
        wrong = left_wrong(before, left, world.fs.files(), then.appends, then.between)
        assert not wrong, f"{name}: a file is not as it was: {wrong}"
        assert not world.fs.wrong, f"{name}: {world.fs.wrong}"
        lost = [what for what, claim in world.claims if not claim(world.fs.durable)]
        assert not lost, f"{name}: a power loss takes back {lost}"
        world.fs.power_loss()
        world.restart()
        assert not await _attempt(world, then) and then.did(world), f"{name}: a new process does not go on"
        lost = [what for what, claim in world.claims if not claim(world.fs.durable)]
        assert not lost and not world.fs.wrong, f"{name}: after the power loss {lost} {world.fs.wrong}"

    world = await make()
    assert not await _attempt(world, first) and first.did(world), "an undisturbed attempt does not succeed"
    assert not world.fs.wrong, world.fs.wrong
    faults, done = _faults(world.fs), world.fs.files()
    count = 0
    ran: dict[Any, int] = {}  # what a first failure left -> the pairs it has
    passed: set[Any] = set()  # what a second one left, and what was there before it
    for one in faults[part[0] :: part[1]]:
        world = await after_the_first(one)
        # a failure that leaves the very same worker and files as one before has the same pairs
        if (left := _state(world)) in ran:
            count += ran[left]
            continue
        assert not await _attempt(world, then) and then.did(world), f"{one}: the next use does not succeed"
        after = _faults(world.fs)
        ran[left] = len(after)
        await judged(world, str(one), world.fs.files())
        for two in after:
            count += 1
            name = f"{one}, then {two}"
            world = await after_the_first(one)
            before = world.fs.files()
            await _attempt(world, then, two)
            assert world.fs.fired, f"{name}: it never came"
            if (both := (_state(world), _plain(before))) in passed:
                continue  # as with the first failures: all that follows would be the same
            passed.add(both)
            world.fs.attempt()
            await other(world)
            await judged(world, name, before)
    return count


# ---- the authority directory: a failed permit or refusal write --------------------------------------
# The worlds here have an `authority_dir.AuthorityDir` as their records.

RUN = "run-1"
ASSIGNMENT = "a-1"
RUN_ROOT = "runs"  # under the world's root


def _assigned(run: str, assignment: str) -> dict[str, Any]:
    text = '{"task":"t"}'
    return {
        "run": run, "assignment": assignment, "job": "j-1", "epoch": 1, "node": "node-a",
        "installation": "i-1", "catalogue": "c-1", "generation": 1, "payload": text,
        "sha256": hashlib.sha256(text.encode()).hexdigest(), "stop_timeout_seconds": 30,
    }


def _refusal(kind: str) -> dict[str, Any]:
    return manifests.refusal(kind, run=RUN, assignment=ASSIGNMENT)


def _refusals(world: World, refusal: Mapping[str, Any]) -> list[str]:
    """The files that hold `refusal`."""
    wanted = codec.canonical_dumps(dict(refusal))
    return sorted(path for path, data in world.fs.files().items() if data == wanted)


def _numbered(path: str, number: int) -> Claim:
    def claim(read: Callable[[str], bytes | None]) -> bool:
        data = read(path)
        return data is not None and codec.decode(data)["number"] >= number

    return claim


def _passed_over(was: bytes | None, found: bytes | None, wanted: bytes | None) -> bool:
    """Whether `found` is the permit with a number that a failed request left: one above that of `was`
    and below that of `wanted`, and in all else `wanted`."""
    if found is None or wanted is None:
        return False
    one, last = codec.decode(found), codec.decode(wanted)
    least = 0 if was is None else codec.decode(was).get("number", 0)
    number = one.pop("number", 0)
    return least < number < last.pop("number", 0) and one == last


async def _request(world: World) -> None:
    world.of.pop("requested", None)
    with world.records.locked() as held:
        request = held.request(RUN, ASSIGNMENT)
    if request is not None:  # the number is sent now
        path = world.records.path_of(authority_dir.PERMIT, request)
        world.say(f"request {request['number']} sent", _numbered(path, request["number"]), path)
    world.of["requested"] = True


def _refuse(kind: str) -> Use:
    refusal = _refusal(kind)

    async def attempt(world: World) -> None:
        world.of.pop(kind, None)
        with world.records.locked() as held:
            path = held.refuse(refusal)
        wanted = codec.canonical_dumps(refusal)
        world.say(f"{kind} refusal taken", lambda read: any(read(one) == wanted for one in _refusals(world, refusal)), path)
        world.of[kind] = True

    def beside(was: bytes | None, found: bytes | None, wanted: bytes | None) -> bool:
        """Whether `found` is this refusal in a new file, which one gets beside a name that failed."""
        return was is None and found == codec.canonical_dumps(refusal)

    return Use(attempt, lambda world: world.of.get(kind, False), between=beside)


AUTHORITY_ITEMS: dict[str, Use] = {
    "request": Use(_request, lambda world: world.of.get("requested", False), between=_passed_over),
    "refusal": _refuse("abort"),
}


class _OwnedFilesystem(PairFilesystem):
    """The directories below the root are this user's, so that the entry of one that a failed try made is
    synced again (``private.make_directories``)."""

    def lstat(self, path: str) -> os.stat_result:
        found = super().lstat(path)
        if path == self.root or not stat.S_ISDIR(found.st_mode):
            return found
        return os.stat_result((found.st_mode, 0, 0, 1, os.geteuid(), 0, 0, 0, 0, 0))


async def _stored(root: str, *before: str) -> World:
    """A node with one assignment stored, after each of `before`: ``asked``, a request made, or ``refused``,
    a refusal by a stop."""
    fs = _OwnedFilesystem(root)
    fs.make_dir(os.path.join(root, RUN_ROOT))
    fs.fsync_dir(root)
    authority = authority_dir.AuthorityDir(os.path.join(root, RUN_ROOT), fs=fs)
    with authority.locked() as held:
        held.assign(_assigned(RUN, ASSIGNMENT))
        if "asked" in before:
            assert held.request(RUN, ASSIGNMENT)
        if "refused" in before:
            held.refuse(_refusal("stop"))
    return World(authority, fs, lambda fs: authority_dir.AuthorityDir(authority.run_root, fs=fs))


AUTHORITY_WORLDS: dict[str, tuple[str, ...]] = {"stored": (), "asked": ("asked",), "refused": ("refused",)}


def authority_world(name: str, root: str) -> Callable[[], Awaitable[World]]:
    """What makes the world of that name (`AUTHORITY_WORLDS`), at `root` of its filesystem."""

    async def make() -> World:
        return await _stored(root, *AUTHORITY_WORLDS[name])

    return make


async def another_assignment(world: World) -> None:
    """What another run, whose files are well, does meanwhile."""
    with world.records.locked() as held:
        held.assign(_assigned("run-9", "a-9"))
        request = held.request("run-9", "a-9")
    assert request is not None, "the other run's request was not made"
