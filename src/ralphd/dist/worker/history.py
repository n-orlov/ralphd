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
``history_incomplete:<number>``; the latest one's may not be written yet, and it is then left out.
"""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Callable, Mapping
from typing import Any

from ralphd.dist.protocol import codec, cursors, engine_records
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
_NUMBERED = re.compile(r"[0-9]{4,9}\Z")

NOT_FOUND = "not_found"
NOT_RECORDED = "not_recorded"
HISTORY_INCOMPLETE = "history_incomplete"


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

    def recording(self) -> bool:
        """Whether an engine of the assignments asked for records history. Each has to have its record."""
        records = [self.store.assignment(one) for one in self.assignments]
        if not records or any(one is None or one["run"] != self.run for one in records):
            raise reading.Refused(HISTORY_INCOMPLETE)
        if not engine_records.is_run_id(self.run):
            raise reading.Refused(NOT_FOUND)
        return any(one["history"] for one in records if one is not None)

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

    def head(self) -> tuple[int, dict[str, Any]]:
        recording = self.run.recording()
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
        if self.fd is not None:
            self.run.fs.close(self.fd)


class Made:
    """A body the worker makes from what it reads of the run directory, whole, as its head is asked."""

    def __init__(self, make: Callable[[], Any]) -> None:
        self.make = make
        self.said = b""
        self.offset = 0

    def head(self) -> tuple[int, dict[str, Any]]:
        value = self.make()
        try:
            # not the codec's: an iteration's record holds times and costs, which are no integers
            self.said = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")
        except (ValueError, RecursionError):
            raise reading.Refused(reading.UNREADABLE) from None
        return len(self.said), {}

    def read(self, limit: int) -> bytes:
        data = self.said[self.offset : self.offset + limit]
        self.offset += len(data)
        return data

    def check(self) -> None:
        pass

    async def grown(self) -> None:
        raise AssertionError("a finite body does not grow")

    def close(self) -> None:
        pass


def _listing(run: Run) -> dict[str, Any]:
    """The state documents the run directory holds, each with its size."""
    recording = run.recording()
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
    return {"items": items}


def _latest(run: Run) -> int:
    """The number of the run's latest iteration, 0 when it has none."""
    recording = run.recording()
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


def _record(run: Run, number: int, latest: int) -> dict[str, Any] | None:
    """Iteration `number`'s record, None when it is the latest one's and not written yet."""
    place = (ITERATIONS_DIR, f"{number:04d}", META_FILE)
    try:
        fd, _ = run.open("/".join(place), lambda found: found == place)
    except FileNotFoundError:
        if number < latest:
            raise reading.Refused(f"{HISTORY_INCOMPLETE}:{number}") from None
        return None
    except (confine.Outside, UnreadableRecord):
        raise reading.Refused(NOT_FOUND) from None
    try:
        data = run.fs.read_range(fd, 0, META_BYTES + 1)
    finally:
        run.fs.close(fd)
    if len(data) > META_BYTES:
        raise reading.Refused(reading.UNREADABLE)
    try:
        record = json.loads(data, parse_float=_finite, parse_constant=_finite)
    except (ValueError, RecursionError):
        raise reading.Refused(reading.UNREADABLE) from None
    if not isinstance(record, dict):
        raise reading.Refused(reading.UNREADABLE)
    return record


def _page(run: Run, after: int, limit: int) -> dict[str, Any]:
    """The records of the iterations after `after`, at most `limit`, and the next page's cursor."""
    latest = _latest(run)
    last = min(latest, after + limit)
    items = []
    for number in range(after + 1, last + 1):
        if (record := _record(run, number, latest)) is not None:
            items.append({**record, "number": number})
    return {"items": items, "cursor": cursors.after_iteration(run.run, last) if last < latest else None}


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


def _cost(run: Run) -> dict[str, Any]:
    """Each iteration's recorded usage, null where its record holds none, and their total."""
    latest = _latest(run)
    items = []
    for number in range(1, latest + 1):
        if (record := _record(run, number, latest)) is not None:
            usage = record.get("usage")
            items.append({"number": number, "usage": usage if isinstance(usage, dict) else None})
    try:
        total = _summed([one["usage"] for one in items if one["usage"] is not None])
    except (OverflowError, RecursionError):
        raise reading.Refused(reading.UNREADABLE) from None
    return {"items": items, "total": total}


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
