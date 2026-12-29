"""Durable records (PRD P.2): atomic replacement, and a torn record is unreadable.

A record is one JSON object in canonical form. `write_record` replaces it whole: a temporary file in
the same directory is written and fsync'd, renamed over the old one, and then the directory is
fsync'd. It returns only after all of that, so the caller's next step never runs ahead of the record.
A crash leaves the old record or the new one, and possibly a temporary file (`is_temporary`) that no
reader takes for a record.

A record nests at most `MAX_NESTING` deep. `write_record` refuses a deeper value and `read_record`
finds one unreadable. The bound is a record's alone: a frame carries any nesting the codec decodes.

`read_record` returns the record, ``None`` when nothing is at the path, or raises
`UnreadableRecord`. Nothing is at a path only where two operations in a row find nothing there (a read
and a look, or two looks: `status_of`), never by one error alone. Where the second finds something, the
first failed, or another process has just put it there (`Appeared`): the file is then read once more,
and a caller that is its only writer, to whom that was a failure, is told so (`missed`). It never fills
in a default: what an unreadable record means is its caller's rule
(P.2: a held run, or a failed scan).

Every file operation goes through a `Filesystem`, the seam that lets a test record the order of the
steps, stop between two of them or make one fail.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import os
import stat
import tempfile
from collections.abc import Callable, Generator, Iterator, Mapping
from typing import Any, TypeVar

from ralphd.dist.lock import RunLock, try_lock
from ralphd.dist.protocol import codec

T = TypeVar("T")

MAX_NESTING = 100  # arrays and objects inside one another in a record, the record itself included

_TEMP_SUFFIX = ".tmp"
_AT_FDCWD = -100  # Linux: a relative path is resolved from the working directory
_RENAME_NOREPLACE = 1  # Linux
_READ_SIZE = 1 << 20  # the most bytes `read_range` asks for at once


class UnreadableRecord(Exception):
    """Something is at a record's path and it cannot be read as that record."""

    def __init__(self, path: str, reason: str, detail: str = "") -> None:
        super().__init__(f"{path}: {reason}" + (f": {detail}" if detail else ""))
        self.path = path
        self.reason = reason
        self.detail = detail


class Appeared(UnreadableRecord, OSError):
    """One operation found nothing at a path and the next one something: the first one failed, or
    another process has just made what is there."""


class Filesystem:
    """The real file operations of a durable write, one method per step.

    With them the steps an ordered sequence of writes is checked against: taking and releasing a
    run's lock, making a directory and creating a file that must be new.
    """

    def lock(self, run_dir: str) -> RunLock | None:
        return try_lock(run_dir)

    def unlock(self, lock: RunLock) -> None:
        lock.release()

    def make_dir(self, path: str) -> None:
        """Make the directory, its parents included; one already there is fine."""
        os.makedirs(path, exist_ok=True)

    def create(self, path: str) -> int:
        """A new owner-only file at `path`, open for appending; `FileExistsError` otherwise."""
        return os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)

    def open_append(self, path: str) -> int:
        """The file already at `path`, open for appending; a symlink is refused."""
        return os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CLOEXEC | os.O_NOFOLLOW)

    def create_temp(self, directory: str, name: str) -> tuple[int, str]:
        """A new owner-only temporary file beside the record `name`: its descriptor and path."""
        return tempfile.mkstemp(prefix=f".{name}.", suffix=_TEMP_SUFFIX, dir=directory)

    def write(self, fd: int, data: bytes) -> None:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]

    def fsync(self, fd: int) -> None:
        os.fsync(fd)

    def close(self, fd: int) -> None:
        os.close(fd)

    def rename(self, source: str, target: str) -> None:
        os.rename(source, target)

    def rename_new(self, source: str, target: str) -> None:
        """Rename `source` to `target` in one step; `FileExistsError` when anything is at `target`.

        The file never has both names, as it would between a link and an unlink. `OSError` where the
        C library or the filesystem cannot do it.
        """
        libc = ctypes.CDLL(None, use_errno=True)
        if not hasattr(libc, "renameat2"):
            raise OSError(errno.ENOSYS, "the C library has no renameat2", target)
        done = libc.renameat2(
            _AT_FDCWD, os.fsencode(source), _AT_FDCWD, os.fsencode(target), ctypes.c_uint(_RENAME_NOREPLACE)
        )
        if done != 0:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), source, None, target)

    def lstat(self, path: str) -> os.stat_result:
        return os.lstat(path)

    def stat_at(self, name: str, directory: int) -> os.stat_result:
        """The status of `name` in the open directory `directory`; of a link, its own."""
        return os.stat(name, dir_fd=directory, follow_symlinks=False)

    def read_link_at(self, name: str, directory: int) -> str:
        return os.readlink(name, dir_fd=directory)

    def open_at(self, name: str, flags: int, directory: int) -> int:
        """The entry `name` of the open directory `directory`."""
        return os.open(name, flags, dir_fd=directory)

    def names_in(self, directory: int) -> list[str]:
        """The names of the entries of the open directory `directory`."""
        return os.listdir(directory)

    def list_dir(self, directory: str) -> list[str]:
        """The names of the entries of the directory at `directory`."""
        return os.listdir(directory)

    def fsync_dir(self, directory: str) -> None:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def unlink(self, path: str) -> None:
        os.unlink(path)

    def read(self, path: str) -> bytes:
        """The bytes of the regular file at `path`; `OSError` or `UnreadableRecord` otherwise."""
        fd, _ = self.open_read(path)
        try:
            return self.read_open(fd)
        except OSError as exc:  # the file was opened: whatever this says, it is no absence
            raise UnreadableRecord(path, "io_error", str(exc)) from None
        finally:
            os.close(fd)

    def read_open(self, fd: int) -> bytes:
        """The bytes of the file that `read` opened as `fd`."""
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return handle.read()

    def open_read(self, path: str) -> tuple[int, os.stat_result]:
        """The regular file at `path`, open for reading, and its status; `OSError` or
        `UnreadableRecord` otherwise."""
        # O_NONBLOCK: a FIFO at the path is refused, not waited on
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK)
        try:
            status = os.fstat(fd)
            if not stat.S_ISREG(status.st_mode):
                raise UnreadableRecord(path, "not_a_file")
        except FileNotFoundError as exc:  # the file was opened: this is no absence
            os.close(fd)
            raise UnreadableRecord(path, "io_error", str(exc)) from None
        except BaseException:
            os.close(fd)
            raise
        return fd, status

    def read_range(self, fd: int, start: int, stop: int) -> bytes:
        """The file's bytes from `start` up to `stop`, fewer where it ends before; none at or past
        `stop` is read."""
        pieces = []
        while start < stop and (piece := os.pread(fd, min(stop - start, _READ_SIZE), start)):
            pieces.append(piece)
            start += len(piece)
        return b"".join(pieces)


REAL = Filesystem()


def status_of(path: str, fs: Filesystem = REAL) -> os.stat_result | None:
    """The status of what is at `path`, of a link its own; ``None`` when nothing is there. `OSError`
    where that cannot be told, `Appeared` where one look finds nothing and the next one something."""
    try:
        return fs.lstat(path)
    except FileNotFoundError:
        _look_again(path, fs)
        return None


def _look_again(path: str, fs: Filesystem) -> None:
    """After an operation that found nothing at `path`: `Appeared` where a look finds something."""
    try:
        fs.lstat(path)
    except FileNotFoundError:
        return
    raise Appeared(path, "io_error", "one operation found nothing there and the next one something")


def _not_missed() -> None:
    """Who reads what another process writes has nothing to do where it was not there yet."""


def _read_again(read: Callable[[], T], missed: Callable[[], None]) -> T:
    """`read()`, and that once more where what it reads `Appeared`: `missed` is told before."""
    try:
        return read()
    except Appeared:
        missed()
    return read()


def is_absent(path: str, fs: Filesystem = REAL) -> bool:
    """Whether nothing is at `path`; a link there that points nowhere is something. `OSError` where
    that cannot be told."""
    return status_of(path, fs) is None


def is_there(path: str, fs: Filesystem = REAL) -> bool:
    """Whether anything is at `path`, for a caller that acts on nothing being there. A look that fails
    says neither: `UnreadableRecord`, as for a read that fails."""
    try:
        return not is_absent(path, fs)
    except Appeared:
        raise
    except OSError as exc:
        raise UnreadableRecord(path, "io_error", str(exc)) from None


def is_temporary(name: str) -> bool:
    """Whether a directory entry is a temporary file a crashed replacement left behind."""
    return name.startswith(".") and name.endswith(_TEMP_SUFFIX)


def replace(path: str | os.PathLike[str], data: bytes, fs: Filesystem = REAL) -> None:
    """Replace the file at `path` with `data`, durably and atomically."""
    target = os.fspath(path)
    directory = os.path.dirname(target) or "."
    fd, temp = fs.create_temp(directory, os.path.basename(target))
    try:
        try:
            fs.write(fd, data)
            fs.fsync(fd)
        finally:
            fs.close(fd)
        fs.rename(temp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            fs.unlink(temp)
        raise
    fs.fsync_dir(directory)


def _check_nesting(record: Any) -> None:
    # level by level, never recursively
    level = [record]
    for _ in range(MAX_NESTING + 1):
        containers = [item for item in level if isinstance(item, (Mapping, list, tuple))]
        if not containers:
            return
        level = [
            child
            for item in containers
            for child in (item.values() if isinstance(item, Mapping) else item)
        ]
    raise codec.CodecError("nested_too_deep", f"a record nests at most {MAX_NESTING} deep")


def write_record(path: str | os.PathLike[str], record: Mapping[str, Any], fs: Filesystem = REAL) -> None:
    """Replace the record at `path`.

    A value the codec refuses, or one nested too deep for a record, raises `CodecError` before any
    file is touched.
    """
    data = codec.canonical_dumps(dict(record))
    _check_nesting(record)
    replace(path, data, fs)


def read_record(
    path: str | os.PathLike[str],
    fields: Mapping[str, codec.Field] | None = None,
    fs: Filesystem = REAL,
    missed: Callable[[], None] = _not_missed,
) -> dict[str, Any] | None:
    """The record at `path`, or ``None`` when there is none. `UnreadableRecord` otherwise. `missed` is
    `read_present`'s.

    With `fields` the record is also typed, and an unknown, missing or mistyped field makes it
    unreadable.
    """
    name = os.fspath(path)
    data = read_present(name, fs, missed)
    return None if data is None else _record_of(name, data, fields)


def read_present(
    path: str, fs: Filesystem = REAL, missed: Callable[[], None] = _not_missed
) -> bytes | None:
    """The bytes of the file at `path`, ``None`` when nothing is there; `UnreadableRecord` otherwise.
    Where the read finds nothing and a look then something, `missed` is told, which may raise, and the
    file is read once more."""

    def read() -> bytes | None:
        try:
            return fs.read(path)
        except OSError as exc:
            _raise_unless_absent(path, exc, fs)
            return None

    return _read_again(read, missed)


@contextlib.contextmanager
def ranges_of(path: str, fs: Filesystem = REAL) -> Iterator[Callable[[int, int], bytes] | None]:
    """The file at `path`, open for as long as the block reads ranges of it with what is given (from
    `start` up to `stop`, as `Filesystem.read_range`); ``None`` when nothing is there. Every other
    failure is `UnreadableRecord`."""
    try:
        fd, _ = fs.open_read(path)
    except OSError as exc:
        _raise_unless_absent(path, exc, fs)
        yield None
        return
    try:
        try:
            yield lambda start, stop: fs.read_range(fd, start, stop)
        finally:
            fs.close(fd)
    except OSError as exc:  # the file was opened: whatever this says, it is no absence
        raise UnreadableRecord(path, "io_error", str(exc)) from None


def read_record_in_turns(
    path: str | os.PathLike[str], limit: int, fs: Filesystem = REAL, missed: Callable[[], None] = _not_missed
) -> Generator[bytes, None, dict[str, Any] | None]:
    """`read_record` for a reader that may not read a whole record at once: at most `limit` bytes of it
    are read between two yields, each of an empty piece. The file is opened once, so what replaces it
    meanwhile does not mix in."""
    name = os.fspath(path)
    data = bytearray()

    def opened() -> int | None:
        try:
            return fs.open_read(name)[0]
        except OSError as exc:
            _raise_unless_absent(name, exc, fs)
            return None

    if (fd := _read_again(opened, missed)) is None:
        return None
    try:
        try:
            while piece := fs.read_range(fd, len(data), len(data) + limit):
                data += piece
                if len(piece) < limit:
                    break
                yield b""
        finally:
            fs.close(fd)
    except OSError as exc:  # the file was opened: whatever this says, it is no absence
        raise UnreadableRecord(name, "io_error", str(exc)) from None
    return _record_of(name, bytes(data), None)


def _raise_unless_absent(name: str, exc: OSError, fs: Filesystem) -> None:
    """`UnreadableRecord` for a read that failed, unless it found nothing and a look at `name` does too."""
    if isinstance(exc, FileNotFoundError):
        try:
            _look_again(name, fs)
            return
        except Appeared:
            raise
        except OSError:
            pass
    raise UnreadableRecord(name, "io_error", str(exc)) from None


def _record_of(name: str, data: bytes, fields: Mapping[str, codec.Field] | None) -> dict[str, Any]:
    try:
        record = codec.decode_canonical(data)
        if not isinstance(record, dict):
            raise codec.CodecError("not_object", type(record).__name__)
        _check_nesting(record)
        return codec.decode_object(record, fields) if fields is not None else record
    except codec.CodecError as exc:
        raise UnreadableRecord(name, exc.reason, exc.detail) from None
