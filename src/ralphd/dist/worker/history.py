"""What the worker answers of a run's history, from its run directory (PRD E.4): ``status``, ``tasks``
and the state ``documents``, listed or one by its name.

Each is a body of the run service (``ralphd.dist.worker.reading``), so its disk work runs in the
readers' pool under the call's budget. Its file is opened through ``ralphd.dist.worker.confine``. The
call's arguments name the run and the assignments whose history it asks for: a worker that lacks the
record of one of them answers ``history_incomplete``, never an empty history. A file that is not there
is ``not_found``, and ``not_recorded`` when none of those assignments' engines records history (C.8).
The last check finds the file at its place again, the same one and no shorter than announced.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from ralphd.dist.protocol import codec, engine_records
from ralphd.dist.protocol.durable import REAL, Filesystem, UnreadableRecord
from ralphd.dist.worker import confine, reading
from ralphd.dist.worker.records import WorkerRecords

STATUS_FILE = "status.json"
TASKS_FILE = "tasks.json"
# the state documents 0.x keeps in a run directory, as ``ralphd.engine.state`` names them, which this
# package does not import; the composite PRD's name is that module's alone to spell
_PRD = "prd.md"
DOCUMENTS: tuple[str, ...] = ("notes.md", "review-findings.md", f"composite-{_PRD}", "debt.md")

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


class Listing:
    """The body that lists the state documents the run directory holds, each with its size."""

    def __init__(self, run: Run) -> None:
        self.run = run
        self.said = b""
        self.offset = 0

    def head(self) -> tuple[int, dict[str, Any]]:
        recording = self.run.recording()
        items = []
        for name in DOCUMENTS:
            try:
                fd, found = self.run.open(name, _document)
            except (confine.Outside, FileNotFoundError, UnreadableRecord):
                continue
            self.run.fs.close(fd)
            items.append({"name": name, "size": found.st_size})
        if not items and not recording:
            raise reading.Refused(NOT_RECORDED)
        self.said = codec.canonical_dumps({"items": items})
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


def operations(run_root: str, store: WorkerRecords, fs: Filesystem = REAL) -> dict[str, reading.Operation]:
    """The operations of a worker whose run root is `run_root`, by the names a call's `open` gives."""

    def one(name: str) -> reading.Operation:
        return lambda arguments: File(Run(run_root, store, arguments, fs), name, lambda place: place == (name,))

    def documents(arguments: Mapping[str, Any]) -> reading.Body:
        run = Run(run_root, store, arguments, fs)
        if (name := arguments.get("name")) is None:
            return Listing(run)
        return File(run, name, _document)

    return {"status": one(STATUS_FILE), "tasks": one(TASKS_FILE), "documents": documents}
