"""What the worker answers of a run's history, from its run directory (PRD E.4): ``status``, ``tasks``,
the state ``documents``, listed or one by its name, a page of its ``iterations``, its ``cost``, a
window of its ``logs``, a page of its ``artifacts`` and one ``artifact``, whole or a range of it.

Each is a body of the run service (``ralphd.dist.worker.reading``), so its disk work runs in the
readers' pool under the call's budget. Its file is opened through ``ralphd.dist.worker.confine``. The
call's arguments name the run and the assignments whose history it asks for: a worker that lacks the
record of one of them answers ``history_incomplete``, never an empty history. A file that is not there
is ``not_found``, and ``not_recorded`` when none of those assignments' engines records history (C.8).
The last check of a file finds it at its place again, the same one and no shorter than announced.

``iterations`` and ``cost`` answer from the ``meta.json`` of each iteration, numbered from 1: a page
reads its own iterations' and no other. One whose record is not there while a later iteration exists is
``history_incomplete:<number>``; the latest one's may not be written yet, and it is then left out. The
records are read before the head, whose length they make.

**Whatever a head needs is read one data frame's worth in each turn of a thread**, the iterations' records
and the worker's own assignment records alike, which hold their jobs' payloads.

**An iteration of an epoch later than the assignments asked for is not listed**: numbers grow with the
epochs, so the first one ends the list. Its record says the epoch; for one that does not, as 0.x's own,
the engines' sources in ``events/`` say whether there can be a later epoch's.

``logs`` is one byte stream, the iterations' logs in the order of their numbers, or one iteration's. A
place in it is an iteration and an offset in its log (``ralphd.dist.protocol.cursors``). A window covers
the bytes there when it was opened: from a place, at most ``limit`` of them, or the last ``tail``, moved
forward to a line start, which the start of an iteration's log is one of. An iteration whose log or
record is not there while a later one exists is ``history_incomplete:<number>``; the latest one's log may
not be written yet, and is then empty. A place the stream has not is ``bad_cursor``.

``artifacts`` are the files under the run's ``artifacts/``, in the order of their names; a name that no
request could ask for, with a control character or not UTF-8, is not listed, and neither is a credential
file. An ``artifact`` has a strong entity tag, made of what the file system says of the file, and its last
check refuses one that was replaced or written since its head, not only one that was shortened.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import math
import os
import re
from collections import deque
from collections.abc import Callable, Generator, Mapping
from typing import Any, NamedTuple

from ralphd.dist.protocol import codec, cursors, engine_records, frames
from ralphd.dist.protocol.durable import REAL, Filesystem, UnreadableRecord
from ralphd.dist.worker import confine, reading
from ralphd.dist.worker.records import WorkerRecords
from ralphd.log_merge import OUTPUT_FILENAME

STATUS_FILE = "status.json"
TASKS_FILE = "tasks.json"
# the state documents 0.x keeps in a run directory, as ``ralphd.engine.state`` names them, which this
# package does not import; the composite PRD's name is that module's alone to spell
_PRD = "prd.md"
DOCUMENTS: tuple[str, ...] = ("notes.md", "review-findings.md", f"composite-{_PRD}", "debt.md")
ITERATIONS_DIR = "iterations"
ARTIFACTS_DIR = "artifacts"
META_FILE = "meta.json"
META_BYTES = 256 * 1024  # the most an iteration's record may hold to be read
_SOURCE = re.compile(r"([1-9][0-9]{0,17})\.jsonl\Z")
_NUMBERED = re.compile(r"[0-9]{4,9}\Z")

NOT_FOUND = "not_found"
NOT_RECORDED = "not_recorded"
HISTORY_INCOMPLETE = "history_incomplete"
BAD_CURSOR = "bad_cursor"
UNSATISFIABLE = "range_not_satisfiable"
# the credential files of 0.x, which no artifact is: by name, by ending, and by the directory they are in
_CREDENTIAL_NAMES = ("gitconfig", ".gitconfig", "git-credentials", ".git-credentials", "netrc", ".netrc")
_CREDENTIAL_ENDINGS = (".env", ".vars")
_CREDENTIALS_DIR = ".creds"
# how many artifacts of a page are looked at in one turn of a thread
_LOOKED_AT_IN_A_TURN = 16
# how many iterations are sized in one turn of a thread, each with its record and its log to open
_SIZED_IN_A_TURN = 16


# a body's pieces, in order
Pieces = Generator[bytes, None, None]


def _document(place: tuple[str, ...]) -> bool:
    return len(place) == 1 and place[0] in DOCUMENTS


def _nameable(name: str) -> bool:
    """Whether a request can ask for `name`: it is text, with no control character."""
    if any(ord(one) < 0x20 or 0x7F <= ord(one) < 0xA0 for one in name):
        return False
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _artifact(place: tuple[str, ...]) -> bool:
    """Whether the file at `place` is an artifact: under ``artifacts/``, and no credential file."""
    if len(place) < 2 or place[0] != ARTIFACTS_DIR or not all(map(_nameable, place)):
        return False
    name = place[-1].lower()
    if name in _CREDENTIAL_NAMES or name.endswith(_CREDENTIAL_ENDINGS):
        return False
    return _CREDENTIALS_DIR not in place


class Run:
    """The run one call asks about."""

    def __init__(
        self, run_root: str, store: WorkerRecords, arguments: Mapping[str, Any], fs: Filesystem
    ) -> None:
        self.run_root = run_root
        self.store = store
        self.run: str = arguments["run"]
        self.assignments: list[str] = arguments["assignments"]
        self.fs = fs
        self.records: list[Mapping[str, Any]] = []  # the assignments', once `recording` has read them

    def recording(self) -> Generator[bytes, None, bool]:
        """Whether an engine of the assignments asked for records history. Each has to have its record.
        One data frame's worth of them is read at a time, with an empty piece between two."""
        for name in self.assignments[len(self.records) :]:  # each record is read once
            if self.records:
                yield b""
            record = yield from self.store.assignment_in_turns(name, frames.MAX_DATA_BYTES)
            if record is None:
                raise reading.Refused(HISTORY_INCOMPLETE)
            self.records.append(record)
        if not self.records:
            raise reading.Refused(HISTORY_INCOMPLETE)
        if any(one["run"] != self.run for one in self.records):
            raise reading.Refused(HISTORY_INCOMPLETE)
        if not engine_records.is_run_id(self.run):
            raise reading.Refused(NOT_FOUND)
        return any(one["history"] for one in self.records)

    @property
    def epoch(self) -> int:
        """The latest epoch of the assignments asked for."""
        return max(one["epoch"] for one in self.records)

    def open(self, name: str, own: confine.Own) -> tuple[int, os.stat_result]:
        return confine.open_confined(self.run_root, self.run, name, own, self.fs)


class File:
    """The body that is one file of the run directory, its length the one it had when opened."""

    def __init__(self, run: Run, name: str, own: confine.Own) -> None:
        self.run = run
        self.name = name
        self.own = own
        self.fd: int | None = None
        self.found: os.stat_result | None = None
        self.offset = 0
        self.recording = run.recording()

    def head(self) -> tuple[int, dict[str, Any]] | None:
        try:
            next(self.recording)
            return None
        except StopIteration as done:
            recording = done.value
        try:
            self.fd, self.found = self.run.open(self.name, self.own)
        except FileNotFoundError:
            raise reading.Refused(NOT_FOUND if recording else NOT_RECORDED) from None
        except (confine.Outside, UnreadableRecord):
            raise reading.Refused(NOT_FOUND) from None
        return self.found.st_size, {}

    def read(self, limit: int) -> bytes:
        assert self.fd is not None and self.found is not None
        data = self.run.fs.read_range(self.fd, self.offset, min(self.offset + limit, self.found.st_size))
        self.offset += len(data)
        return data

    def check(self) -> None:
        assert self.fd is not None and self.found is not None
        if os.fstat(self.fd).st_size < self.found.st_size:
            raise reading.Refused(reading.CHANGED)
        again, now = _again(self.run, self.name, self.own)
        self.run.fs.close(again)
        if _identity(now) != _identity(self.found):
            raise reading.Refused(reading.CHANGED)

    async def grown(self) -> None:
        raise AssertionError("a finite body does not grow")

    def close(self) -> None:
        self.recording.close()  # and the record it was in the middle of
        if self.fd is not None:
            self.run.fs.close(self.fd)


class Artifact(File):
    """The body that is one artifact, or the one range of it that was asked for."""

    def __init__(self, run: Run, arguments: Mapping[str, Any]) -> None:
        super().__init__(run, f"{ARTIFACTS_DIR}/{arguments['name']}", _artifact)
        self.asked: list[int | None] | None = arguments.get("range")
        self.if_range: str | None = arguments.get("if_range")
        self.end = 0  # where the body ends in the file

    def head(self) -> tuple[int, dict[str, Any]] | None:
        if not _nameable(self.name):
            raise reading.Refused(NOT_FOUND)
        if (said := super().head()) is None:
            return None
        size = said[0]
        assert self.found is not None
        tag = _entity_tag(self.found)
        wanted = self.asked if self.if_range in (None, tag) else None
        start, self.end, partial = _range(wanted, size)
        self.offset = start
        return self.end - start, {"etag": tag, "size": size, "start": start, "partial": partial}

    def read(self, limit: int) -> bytes:
        assert self.fd is not None
        data = self.run.fs.read_range(self.fd, self.offset, min(self.offset + limit, self.end))
        self.offset += len(data)
        return data

    def check(self) -> None:
        assert self.fd is not None and self.found is not None
        if _stamp(os.fstat(self.fd)) != _stamp(self.found):
            raise reading.Refused(reading.CHANGED)
        again, now = _again(self.run, self.name, self.own)
        self.run.fs.close(again)
        if _stamp(now) != _stamp(self.found):
            raise reading.Refused(reading.CHANGED)


def _stamp(found: os.stat_result) -> tuple[int, ...]:
    """What changes when a file is replaced or written: its change time is the one no writer can set."""
    return found.st_dev, found.st_ino, found.st_size, found.st_mtime_ns, found.st_ctime_ns


def _entity_tag(found: os.stat_result) -> str:
    said = ":".join(map(str, _stamp(found))).encode("ascii")
    return f'"{hashlib.sha256(said).hexdigest()[:32]}"'


def _range(wanted: list[int | None] | None, size: int) -> tuple[int, int, bool]:
    """Where the body of a download of `size` bytes starts and ends, and whether it is a part of them.
    `wanted` is the one range asked for, its first and last byte, or ``None`` and a suffix's length. A
    suffix of an empty file is the whole of it, as no part of it can be named."""
    if wanted is None:
        return 0, size, False
    first, last = wanted
    if first is None:
        assert last is not None
        if last and not size:
            return 0, 0, False
        start, end = max(0, size - last), size
    else:
        start = first
        end = size if last is None else min(last + 1, size)
    if start >= end:
        raise reading.Refused(f"{UNSATISFIABLE}:{size}")
    return start, end, True


def _identity(found: os.stat_result) -> tuple[int, int]:
    return found.st_dev, found.st_ino


def _again(run: Run, name: str, own: confine.Own) -> tuple[int, os.stat_result]:
    """A file that was there, opened anew: whatever keeps it from that changed it."""
    try:
        return run.open(name, own)
    except (confine.Outside, OSError, UnreadableRecord):
        raise reading.Refused(reading.CHANGED) from None


class Made:
    """A body the worker makes from what it reads of the run directory, complete before its head, which
    announces its length. `make()` gives its pieces in order, each after at most one data frame's worth
    of reading; an empty piece says only that more is to be read."""

    def __init__(self, make: Callable[[], Pieces]) -> None:
        self.pieces = make()
        self.said = bytearray()
        self.offset = 0

    def head(self) -> tuple[int, dict[str, Any]] | None:
        if (piece := next(self.pieces, None)) is None:
            return len(self.said), {}
        self.said += piece
        return None

    def read(self, limit: int) -> bytes:
        data = bytes(self.said[self.offset : self.offset + limit])
        self.offset += len(data)
        return data

    def check(self) -> None:
        pass

    async def grown(self) -> None:
        raise AssertionError("a finite body does not grow")

    def close(self) -> None:
        self.pieces.close()  # and the file it was in the middle of


def _encoded(value: Any) -> bytes:
    """`value` as JSON. Not the codec's: an iteration's record holds times and costs, no integers."""
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")
    except (ValueError, RecursionError):
        raise reading.Refused(reading.UNREADABLE) from None


def _listing(run: Run) -> Pieces:
    """The state documents the run directory holds, each with its size."""
    recording = yield from run.recording()
    items = []
    for name in DOCUMENTS:
        try:
            fd, found = run.open(name, _document)
        except (confine.Outside, FileNotFoundError, UnreadableRecord):
            continue
        run.fs.close(fd)
        items.append({"name": name, "size": found.st_size})
    if not items and not recording:
        raise reading.Refused(NOT_RECORDED)
    yield _encoded({"items": items})


def _latest(run: Run) -> Generator[bytes, None, int]:
    """The number of the run's latest iteration, 0 when it has none."""
    recording = yield from run.recording()
    latest = _numbered(run)
    if not latest and not recording:
        raise reading.Refused(NOT_RECORDED)
    return latest


def _numbered(run: Run) -> int:
    """The highest number of the iteration directories there now, 0 without one."""
    try:
        names = confine.list_confined(run.run_root, run.run, ITERATIONS_DIR, run.fs)
    except FileNotFoundError:
        names = []
    except confine.Outside:
        raise reading.Refused(NOT_FOUND) from None
    numbers = (int(name) for name in names if _NUMBERED.match(name))
    return max((number for number in numbers if f"{number:04d}" in names), default=0)


def _finite(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(token)
    return value


def _content(run: Run, *place: str) -> Generator[bytes, None, dict[str, Any]]:
    """The JSON object in the file at `place`, read one data frame's worth at a time with an empty piece
    between two of them."""
    fd, _ = run.open("/".join(place), lambda found: found == place)
    try:
        data = b""
        while more := run.fs.read_range(fd, len(data), len(data) + frames.MAX_DATA_BYTES):
            data += more
            if len(data) > META_BYTES:
                raise reading.Refused(reading.UNREADABLE)
            if len(more) < frames.MAX_DATA_BYTES:
                break
            yield b""
    finally:
        run.fs.close(fd)
    try:
        said = json.loads(data, parse_float=_finite, parse_constant=_finite)
    except (ValueError, RecursionError):
        raise reading.Refused(reading.UNREADABLE) from None
    if not isinstance(said, dict):
        raise reading.Refused(reading.UNREADABLE)
    return said


def _record(run: Run, number: int, latest: int) -> Generator[bytes, None, dict[str, Any] | None]:
    """Iteration `number`'s record; None when it is of a later epoch than those asked for, or is the
    latest one's and not written yet, so that the list ends before it."""
    try:
        record = yield from _content(run, ITERATIONS_DIR, f"{number:04d}", META_FILE)
    except FileNotFoundError:
        if number < latest:
            raise reading.Refused(f"{HISTORY_INCOMPLETE}:{number}") from None
        return None
    except (confine.Outside, UnreadableRecord):
        raise reading.Refused(NOT_FOUND) from None
    epoch = record.get("epoch")
    if type(epoch) is not int:
        # looked at after the record is read: an engine creates its source before its first iteration
        if _last_epoch(run) > run.epoch:
            raise reading.Refused(reading.UNREADABLE)  # whose it is cannot be told
        return record
    return record if epoch <= run.epoch else None


def _last_epoch(run: Run) -> int:
    """The latest epoch whose engine created its source, 0 when none did."""
    try:
        names = confine.list_confined(run.run_root, run.run, engine_records.EVENTS_DIR, run.fs)
    except FileNotFoundError:
        return 0
    except confine.Outside:
        raise reading.Refused(reading.UNREADABLE) from None
    return max((int(found[1]) for name in names if (found := _SOURCE.match(name))), default=0)


def _page(run: Run, after: int, limit: int) -> Pieces:
    """The records of the iterations after `after`, at most `limit`, and the next page's cursor."""
    latest = yield from _latest(run)
    last = min(latest, after + limit)
    yield b'{"items":['
    for number in range(after + 1, last + 1):
        if (record := (yield from _record(run, number, latest))) is None:
            last = latest  # nothing is left to list
            break
        yield (b"," if number > after + 1 else b"") + _encoded({**record, "number": number})
    yield b'],"cursor":' + _encoded(cursors.after_iteration(run.run, last) if last < latest else None) + b"}"


def _summed(values: list[Mapping[str, Any]]) -> dict[str, Any]:
    """The sum of each number that the mappings of `values` hold, by its name, in mappings inside them
    too; what is no number is not summed."""
    found: dict[str, list[Any]] = {}
    for value in values:
        for name, one in value.items():
            if isinstance(one, (int, float, dict)) and not isinstance(one, bool):
                found.setdefault(name, []).append(one)
    total: dict[str, Any] = {}
    for name, held in found.items():
        numbers = [one for one in held if not isinstance(one, dict)]
        if not numbers:
            total[name] = _summed(held)
        elif any(isinstance(one, float) for one in numbers):
            total[name] = math.fsum(numbers)  # the same whatever order, or pages, it is added in
        else:
            total[name] = sum(numbers)
    return total


def _cost(run: Run) -> Pieces:
    """Each iteration's recorded usage, null where its record holds none, and their total."""
    latest = yield from _latest(run)
    usages = []
    yield b'{"items":['
    for number in range(1, latest + 1):
        if (record := (yield from _record(run, number, latest))) is None:
            break
        usage = record.get("usage")
        if isinstance(usage, dict):
            usages.append(usage)
        else:
            usage = None
        yield (b"," if number > 1 else b"") + _encoded({"number": number, "usage": usage})
    try:
        total = _summed(usages)
    except (OverflowError, RecursionError):
        raise reading.Refused(reading.UNREADABLE) from None
    yield b'],"total":' + _encoded(total) + b"}"


def _artifacts(run: Run, after: str | None, limit: int) -> Pieces:
    """The artifacts whose names follow `after`, at most `limit`, each with its size, and the next page's
    cursor."""
    recording = yield from run.recording()
    names = []
    try:
        for name in confine.tree_confined(run.run_root, run.run, ARTIFACTS_DIR, run.fs):
            if name is None:
                yield b""
            else:
                names.append(name)
    except FileNotFoundError:
        pass  # the run directory is gone
    except confine.Outside:
        raise reading.Refused(NOT_FOUND) from None
    names = [name for name in names if _artifact((ARTIFACTS_DIR, *name.split("/")))]
    if not names and not recording:
        raise reading.Refused(NOT_RECORDED)
    names.sort()
    left = names if after is None else names[bisect.bisect_right(names, after) :]
    yield b'{"items":['
    listed = looked = 0
    for name in left:
        if listed == limit:
            break
        looked += 1
        if not looked % _LOOKED_AT_IN_A_TURN:
            yield b""
        try:
            fd, found = run.open(f"{ARTIFACTS_DIR}/{name}", _artifact)
        except (confine.Outside, FileNotFoundError, UnreadableRecord):
            continue  # a link that leads to no artifact, or a file gone since
        run.fs.close(fd)
        yield (b"," if listed else b"") + _encoded({"name": name, "size": found.st_size})
        listed += 1
    more = looked < len(left)
    yield b'],"cursor":' + _encoded(cursors.after_artifact(run.run, left[looked - 1]) if more else None) + b"}"


class Log(NamedTuple):
    """One iteration's log as it was when the window was opened."""

    number: int
    base: int  # where it begins in the stream
    size: int
    identity: tuple[int, int] | None  # None for one that is not written yet

    @property
    def name(self) -> str:
        return f"{ITERATIONS_DIR}/{self.number:04d}/{OUTPUT_FILENAME}"

    def own(self, place: tuple[str, ...]) -> bool:
        return place == (ITERATIONS_DIR, f"{self.number:04d}", OUTPUT_FILENAME)


def _log_file(run: Run, log: Log) -> int:
    """`log` opened, when it is still the file that was sized."""
    fd, found = _again(run, log.name, log.own)
    if _identity(found) != log.identity:
        run.fs.close(fd)
        raise reading.Refused(reading.CHANGED)
    return fd


def _found(run: Run, name: str, own: confine.Own) -> os.stat_result | None:
    """The file `name` of an iteration as it is now, None when it is not there."""
    try:
        fd, found = run.open(name, own)
    except FileNotFoundError:
        return None
    except (confine.Outside, UnreadableRecord):
        raise reading.Refused(NOT_FOUND) from None
    run.fs.close(fd)
    return found


def _sized(run: Run, wanted: int | None, first: int = 1) -> Generator[bytes, None, list[Log]]:
    """The logs of the stream, in order: those of the iterations from `first` up to the latest of the
    accepted epochs, or of iteration `wanted` alone. Each below the latest has to have its record and its log."""
    latest = yield from _latest(run)
    yield b""
    last = latest
    while last >= first and (yield from _record(run, last, latest)) is None:
        last -= 1  # a later epoch's, or one whose record is not written yet
        yield b""
    if wanted is not None and wanted > last:
        raise reading.Refused(NOT_FOUND)
    logs: list[Log] = []
    base = 0
    for count, number in enumerate(range(first, last + 1) if wanted is None else (wanted,), 1):
        if not count % _SIZED_IN_A_TURN:
            yield b""
        log = Log(number, base, 0, None)
        record = (ITERATIONS_DIR, f"{number:04d}", META_FILE)
        recorded = _found(run, "/".join(record), lambda place, own=record: place == own)
        found = _found(run, log.name, log.own)
        if number < latest and (recorded is None or found is None):
            raise reading.Refused(f"{HISTORY_INCOMPLETE}:{number}")
        if found is not None:
            log = Log(number, base, found.st_size, _identity(found))
        logs.append(log)
        base += log.size
    return logs


def _line_start(run: Run, logs: list[Log], at: int) -> Generator[bytes, None, int]:
    """The first place of the stream, `at` or after it, where a line starts: the start of a log, or what
    follows a newline; the stream's end when there is none."""
    log = next((log for log in logs if log.base <= at < log.base + log.size), None)
    if log is None or at == log.base:
        return at
    fd = _log_file(run, log)
    try:
        offset = at - log.base - 1
        while offset < log.size:
            yield b""
            data = run.fs.read_range(fd, offset, min(offset + frames.MAX_DATA_BYTES, log.size))
            if not data:
                raise reading.Refused(reading.CHANGED)
            if (found := data.find(b"\n")) >= 0:
                return log.base + offset + found + 1
            offset += len(data)
    finally:
        run.fs.close(fd)
    return log.base + log.size


def _offset(logs: list[Log], place: tuple[int, int], whole: bool) -> int:
    """Where in the stream the iteration and offset of `place` are."""
    number, offset = place
    if whole and place == (0, 0):
        return 0
    for log in logs:
        if log.number == number and offset <= log.size:
            return log.base + offset
    raise reading.Refused(BAD_CURSOR)


def _after(logs: list[Log], at: int, wanted: int | None) -> tuple[int, int]:
    """The iteration and offset of the place after the stream's first `at` bytes."""
    if wanted is not None:
        return wanted, at
    for log in logs:
        if log.base < at <= log.base + log.size:
            return log.number, at - log.base
    return 0, 0


class Window:
    """The body of one window of the logs."""

    def __init__(self, run: Run, arguments: Mapping[str, Any]) -> None:
        self.run = run
        self.arguments = arguments
        self.opening = self._open()
        # what is left to read, each a log with the offsets to read from and to
        self.left: deque[tuple[Log, int, int]] = deque()
        self.fd: int | None = None  # of the first of them

    def _open(self) -> Generator[bytes, None, tuple[int, dict[str, Any]]]:
        wanted = self.arguments.get("iteration")
        logs = yield from _sized(self.run, wanted)
        size = logs[-1].base + logs[-1].size if logs else 0
        if (tail := self.arguments.get("tail")) is not None:
            start = yield from _line_start(self.run, logs, max(0, size - tail))
            end = size
        else:
            place = self.arguments.get("place")
            start = 0 if place is None else _offset(logs, (place[0], place[1]), wanted is None)
            end = min(size, start + self.arguments["limit"])
        for log in logs:
            if (first := max(start, log.base)) < (after := min(end, log.base + log.size)):
                self.left.append((log, first - log.base, after - log.base))
        after_it = cursors.in_log(self.run.run, *_after(logs, end, wanted))
        return end - start, {"size": size, "start": start, "next": after_it, "end": end == size}

    def head(self) -> tuple[int, dict[str, Any]] | None:
        try:
            next(self.opening)
            return None
        except StopIteration as done:
            return done.value

    def read(self, limit: int) -> bytes:
        log, offset, end = self.left[0]
        if self.fd is None:
            self.fd = _log_file(self.run, log)
        data = self.run.fs.read_range(self.fd, offset, min(offset + limit, end))
        if offset + len(data) < end:
            self.left[0] = log, offset + len(data), end
        elif len(self.left) > 1:  # the last one's check is the body's
            self.check()
            self.run.fs.close(self.fd)
            self.fd = None
            self.left.popleft()
        return data

    def check(self) -> None:
        if self.fd is None:
            return  # an empty window
        log = self.left[0][0]
        if os.fstat(self.fd).st_size < log.size:
            raise reading.Refused(reading.CHANGED)
        self.run.fs.close(_log_file(self.run, log))

    async def grown(self) -> None:
        raise AssertionError("a finite body does not grow")

    def close(self) -> None:
        self.opening.close()  # and the file it was in the middle of
        if self.fd is not None:
            self.run.fs.close(self.fd)


def operations(run_root: str, store: WorkerRecords, fs: Filesystem = REAL) -> dict[str, reading.Operation]:
    """The finite reads of a worker whose run root is `run_root`, by the names a call's `open` gives."""

    def one(name: str) -> reading.Operation:
        return lambda arguments: File(Run(run_root, store, arguments, fs), name, lambda place: place == (name,))

    def documents(arguments: Mapping[str, Any]) -> reading.Body:
        run = Run(run_root, store, arguments, fs)
        if (name := arguments.get("name")) is None:
            return Made(lambda: _listing(run))
        return File(run, name, _document)

    def iterations(arguments: Mapping[str, Any]) -> reading.Body:
        run = Run(run_root, store, arguments, fs)
        return Made(lambda: _page(run, arguments["after"], arguments["limit"]))

    def cost(arguments: Mapping[str, Any]) -> reading.Body:
        run = Run(run_root, store, arguments, fs)
        return Made(lambda: _cost(run))

    def logs(arguments: Mapping[str, Any]) -> reading.Body:
        return Window(Run(run_root, store, arguments, fs), arguments)

    def artifacts(arguments: Mapping[str, Any]) -> reading.Body:
        run = Run(run_root, store, arguments, fs)
        return Made(lambda: _artifacts(run, arguments.get("after"), arguments["limit"]))

    def artifact(arguments: Mapping[str, Any]) -> reading.Body:
        return Artifact(Run(run_root, store, arguments, fs), arguments)

    return {
        "status": one(STATUS_FILE), "tasks": one(TASKS_FILE), "documents": documents,
        "iterations": iterations, "cost": cost, "logs": logs, "artifacts": artifacts, "artifact": artifact,
    }
