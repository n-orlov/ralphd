"""What the worker answers of a run's history, from its run directory (PRD E.4): ``status``, ``tasks``,
the state ``documents``, listed or one by its name, a page of its ``iterations`` and its ``cost``.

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
"""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Callable, Generator, Mapping
from typing import Any

from ralphd.dist.protocol import codec, cursors, engine_records, frames
from ralphd.dist.protocol.durable import REAL, Filesystem, UnreadableRecord
from ralphd.dist.worker import confine, reading
from ralphd.dist.worker.records import WorkerRecords

STATUS_FILE = "status.json"
TASKS_FILE = "tasks.json"
# the state documents 0.x keeps in a run directory, as ``ralphd.engine.state`` names them, which this
# package does not import; the composite PRD's name is that module's alone to spell
_PRD = "prd.md"
DOCUMENTS: tuple[str, ...] = ("notes.md", "review-findings.md", f"composite-{_PRD}", "debt.md")
ITERATIONS_DIR = "iterations"
META_FILE = "meta.json"
META_BYTES = 256 * 1024  # the most an iteration's record may hold to be read
_SOURCE = re.compile(r"([1-9][0-9]{0,17})\.jsonl\Z")
_NUMBERED = re.compile(r"[0-9]{4,9}\Z")

NOT_FOUND = "not_found"
NOT_RECORDED = "not_recorded"
HISTORY_INCOMPLETE = "history_incomplete"


# a body's pieces, in order
Pieces = Generator[bytes, None, None]


def _document(place: tuple[str, ...]) -> bool:
    return len(place) == 1 and place[0] in DOCUMENTS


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
        for name in self.assignments:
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
        try:
            again, now = self.run.open(self.name, self.own)
        except (confine.Outside, OSError, UnreadableRecord):
            raise reading.Refused(reading.CHANGED) from None
        self.run.fs.close(again)
        if (now.st_dev, now.st_ino) != (self.found.st_dev, self.found.st_ino):
            raise reading.Refused(reading.CHANGED)

    async def grown(self) -> None:
        raise AssertionError("a finite body does not grow")

    def close(self) -> None:
        self.recording.close()  # and the record it was in the middle of
        if self.fd is not None:
            self.run.fs.close(self.fd)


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
    try:
        names = confine.list_confined(run.run_root, run.run, ITERATIONS_DIR, run.fs)
    except FileNotFoundError:
        names = []
    except confine.Outside:
        raise reading.Refused(NOT_FOUND) from None
    numbers = (int(name) for name in names if _NUMBERED.match(name))
    latest = max((number for number in numbers if f"{number:04d}" in names), default=0)
    if not latest and not recording:
        raise reading.Refused(NOT_RECORDED)
    return latest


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


def operations(run_root: str, store: WorkerRecords, fs: Filesystem = REAL) -> dict[str, reading.Operation]:
    """The operations of a worker whose run root is `run_root`, by the names a call's `open` gives."""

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

    return {
        "status": one(STATUS_FILE), "tasks": one(TASKS_FILE), "documents": documents,
        "iterations": iterations, "cost": cost,
    }
