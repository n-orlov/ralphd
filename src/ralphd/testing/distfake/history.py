"""The fake engine's history of a run, in 0.x's run-directory layout (PRD E.4), beside its a1 records.

* ``status.json``: the run's state, latest iteration and epoch;
* ``tasks.json``: its one task;
* ``notes.md``, ``review-findings.md``, ``composite-prd.md``, ``debt.md``: the state documents;
* ``iterations/NNNN/``: its log, under 0.x's name;
* ``iterations/NNNN/meta.json``: the iteration's number, epoch, times and recorded usage, and
  ``firstIteration``, the number of its engine's first one;
* ``artifacts/``: the run's artifacts.

A `Shape`, which the engine takes from its script, sets how many iterations an engine writes, how long
their logs and lines are, and which artifacts and documents there are, at what sizes. Without one there
is one iteration with one log line per event, the artifact ``summary.txt`` and the document
``notes.md``. What a shape writes depends only on the shape, its seed and the iteration's number.

An engine's first iteration is numbered one above the highest there, so numbers only grow across
resumes, and a finished iteration's files are not written again. Its events are shared out over its
iterations in order; an iteration ends at the first event of the next one, or at `finish`. A log is
appended as its events are emitted and is durable once its iteration ends, the last one before `finish`
returns, which the engine calls before its exit record.

Every file operation goes through the engine's `Filesystem`.
"""

from __future__ import annotations

import itertools
import json
import os
import random
import re
from collections.abc import Mapping
from typing import Any, NamedTuple

from ralphd.dist.protocol.clock import Clock
from ralphd.dist.protocol.durable import Filesystem, replace

# the layout's own names, as 0.x's one reader of it has them
from ralphd.log_merge import ITERATIONS_DIR, OUTPUT_FILENAME

ARTIFACTS_DIR = "artifacts"
STATUS_FILE = "status.json"
TASKS_FILE = "tasks.json"
NOTES_FILE = "notes.md"
META_FILE = "meta.json"
ARTIFACT_FILE = "summary.txt"
# the state documents 0.x keeps in a run directory. 0.x spells the composite PRD's name in one module alone,
# its engine's, which this package may not import: the name is built here, and a test holds all four to it.
_PRD = "prd.md"
_COMPOSITE_PRD = f"composite-{_PRD}"
DOCUMENTS = (NOTES_FILE, "review-findings.md", _COMPOSITE_PRD, "debt.md")

LINE_BYTES = 80  # a sized log's or document's lines, their newline counted, unless a shape says
_TEXT = bytes(b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 ."[n % 64] for n in range(256))

_NUMBERED = re.compile(r"[0-9]{4,}\Z")

# what the fake engine says one event cost
EVENT_INPUT_TOKENS = 10
EVENT_OUTPUT_TOKENS = 5


class Shape(NamedTuple):
    """What one engine's history holds beyond its events."""

    events: int = 0  # how many the engine will emit, to share them out over the iterations
    iterations: int = 1
    log_bytes: int | None = None  # each iteration's log; None: one line per event
    line_bytes: tuple[int, ...] = (LINE_BYTES,)  # a sized log's line lengths, in turn
    artifacts: Mapping[str, int] | None = None  # name under `artifacts/` to size
    documents: Mapping[str, int] | None = None  # one of `DOCUMENTS` to size
    seed: int = 0


def text(key: str, size: int, line_bytes: tuple[int, ...] = (LINE_BYTES,)) -> bytes:
    """`size` bytes of lines of those lengths in turn, drawn from `key`; a last line that is cut short
    has no newline."""
    rng = random.Random(key)
    out = bytearray()
    for length in itertools.cycle(line_bytes):
        if len(out) >= size:
            break
        out += rng.randbytes(length - 1).translate(_TEXT) + b"\n"
    return bytes(out[:size])


def log_of(shape: Shape, number: int) -> bytes:
    """The whole log of iteration `number` of a shape that sizes its logs."""
    assert shape.log_bytes is not None
    return text(f"{shape.seed}/log/{number}", shape.log_bytes, shape.line_bytes)


def artifact_of(shape: Shape, name: str) -> bytes:
    assert shape.artifacts is not None
    return random.Random(f"{shape.seed}/artifact/{name}").randbytes(shape.artifacts[name])


def document_of(shape: Shape, name: str) -> bytes:
    assert shape.documents is not None
    return text(f"{shape.seed}/document/{name}", shape.documents[name])


def iteration_dir(run_dir: str | os.PathLike[str], number: int) -> str:
    return os.path.join(os.fspath(run_dir), ITERATIONS_DIR, f"{number:04d}")


def _latest(run_dir: str) -> int:
    try:
        names = os.listdir(os.path.join(run_dir, ITERATIONS_DIR))
    except FileNotFoundError:
        return 0
    return max((int(name) for name in names if _NUMBERED.match(name)), default=0)


class History:
    """The history of one engine's iterations: `start`, `event` for each event, `finish`."""

    def __init__(
        self,
        run_dir: str | os.PathLike[str],
        *,
        assignment: str,
        epoch: int,
        clock: Clock,
        fs: Filesystem,
        shape: Shape | None = None,
    ) -> None:
        self.run_dir = os.fspath(run_dir)
        self.assignment = assignment
        self.epoch = epoch
        self.clock = clock
        self.fs = fs
        self.shape = shape or Shape()
        self.number = 0  # the open iteration's, or the last one's
        self.events = 0  # in all
        self._first = 0  # the number of the engine's first iteration
        self._index = 0  # the open iteration's place among the engine's
        self._here = 0  # events in the open iteration
        self._started = 0.0
        self._output: int | None = None
        self._log = b""  # a sized log, whole, and how much of it is written
        self._written = 0

    def start(self) -> None:
        self._first = _latest(self.run_dir) + 1
        artifacts = os.path.join(self.run_dir, ARTIFACTS_DIR)
        self.fs.make_dir(iteration_dir(self.run_dir, self._first))
        self.fs.make_dir(artifacts)
        self.fs.fsync_dir(os.path.join(self.run_dir, ITERATIONS_DIR))
        self.fs.fsync_dir(self.run_dir)
        self._open(0)
        self._status("running")
        self._tasks("in-progress")
        if self.shape.documents is None:
            self._replace(os.path.join(self.run_dir, NOTES_FILE), f"# Notes\n\nIteration {self.number}.\n".encode())
        else:
            for name in sorted(self.shape.documents):
                self._replace(os.path.join(self.run_dir, name), document_of(self.shape, name))
        for name in sorted(self.shape.artifacts or ()):
            self._artifact(name, artifact_of(self.shape, name))

    def event(self, seq: int) -> None:
        assert self._output is not None
        # event `seq` of `total` is iteration `(seq - 1) * count // total`'s
        total, count = max(self.shape.events, seq), self.shape.iterations
        self._advance((seq - 1) * count // total)
        self.events += 1
        self._here += 1
        if self.shape.log_bytes is None:
            line = {"type": "event", "iteration": self.number, "epoch": self.epoch, "n": seq}
            self.fs.write(self._output, json.dumps(line, sort_keys=True).encode("utf-8") + b"\n")
            return
        first, after = (-(-k * total // count) for k in (self._index, self._index + 1))
        self._write_to(len(self._log) * (seq - first) // (after - first))

    def finish(self, outcome: str) -> None:
        """The logs durable, then what the iterations and the run came to."""
        assert self._output is not None
        self._advance(self.shape.iterations - 1)
        self._end()
        if self.shape.artifacts is None:
            summary = f"iteration {self.number}: {self.events} events, {outcome}\n"
            self._artifact(ARTIFACT_FILE, summary.encode("utf-8"))
        self._tasks("completed" if outcome == "succeeded" else "failed")
        self._status(outcome)

    def close(self) -> None:
        """Drop the log's descriptor, as a kill would."""
        if self._output is not None:
            os.close(self._output)
            self._output = None

    def _open(self, index: int) -> None:
        self._index, self.number, self._here = index, self._first + index, 0
        self._started = self.clock.time()
        directory = iteration_dir(self.run_dir, self.number)
        if index:  # `start` made the first one's
            self.fs.make_dir(directory)
            self.fs.fsync_dir(os.path.dirname(directory))
        self._log = b"" if self.shape.log_bytes is None else log_of(self.shape, self.number)
        self._written = 0
        self._output = self.fs.create(os.path.join(directory, OUTPUT_FILENAME))
        self.fs.fsync(self._output)
        self._meta(None)  # its directory sync makes the log's name durable too

    def _write_to(self, length: int) -> None:
        assert self._output is not None
        if length > self._written:
            self.fs.write(self._output, self._log[self._written : length])
            self._written = length

    def _end(self) -> None:
        """The open iteration's log whole and durable, and its end recorded."""
        assert self._output is not None
        self._write_to(len(self._log))
        self.fs.fsync(self._output)
        self.fs.close(self._output)
        self._output = None
        self._meta(self.clock.time())

    def _advance(self, index: int) -> None:
        while self._index < index:
            self._end()
            self._open(self._index + 1)
            self._status("running")

    def _artifact(self, name: str, data: bytes) -> None:
        directory = os.path.join(self.run_dir, ARTIFACTS_DIR)
        for part in name.split("/")[:-1]:
            parent, directory = directory, os.path.join(directory, part)
            self.fs.make_dir(directory)
            self.fs.fsync_dir(parent)
        self._replace(os.path.join(self.run_dir, ARTIFACTS_DIR, name), data)

    def _replace(self, path: str, data: bytes) -> None:
        replace(path, data, self.fs)

    def _document(self, path: str, value: dict[str, Any]) -> None:
        self._replace(path, json.dumps(value, sort_keys=True).encode("utf-8") + b"\n")

    def _meta(self, ended: float | None) -> None:
        tokens = {"input": EVENT_INPUT_TOKENS * self._here, "output": EVENT_OUTPUT_TOKENS * self._here}
        self._document(os.path.join(iteration_dir(self.run_dir, self.number), META_FILE), {
            "number": self.number,
            "epoch": self.epoch,
            "firstIteration": self._first,
            "assignment": self.assignment,
            "startedAt": self._started,
            "endedAt": ended,
            "usage": {**tokens, "cost": {"total": (tokens["input"] + tokens["output"]) / 1_000_000}},
        })

    def _status(self, state: str) -> None:
        self._document(
            os.path.join(self.run_dir, STATUS_FILE),
            {"state": state, "iteration": self.number, "epoch": self.epoch},
        )

    def _tasks(self, status: str) -> None:
        self._document(
            os.path.join(self.run_dir, TASKS_FILE),
            {"tasks": [{"id": "001", "title": "emit the script's events", "status": status}]},
        )
