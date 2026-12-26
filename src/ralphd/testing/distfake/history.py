"""The fake engine's history of a run, in 0.x's run-directory layout (PRD E.4), beside its a1 records.

* ``status.json``: the run's state, latest iteration and epoch;
* ``tasks.json``: its one task;
* ``notes.md``: a state document;
* ``iterations/NNNN/``: its log, under 0.x's name, one line per event;
* ``iterations/NNNN/meta.json``: the iteration's number, epoch, times and recorded usage;
* ``artifacts/``: the run's artifacts, one here.

An engine has one iteration. Its number is one above the highest there, so numbers only grow across
resumes, and a finished iteration's files are not written again. The log is appended line by line and
is durable before `finish` returns, which the engine calls before its exit record.

Every file operation goes through the engine's `Filesystem`.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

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

_NUMBERED = re.compile(r"[0-9]{4,}\Z")

# what the fake engine says one event cost
EVENT_INPUT_TOKENS = 10
EVENT_OUTPUT_TOKENS = 5


def iteration_dir(run_dir: str | os.PathLike[str], number: int) -> str:
    return os.path.join(os.fspath(run_dir), ITERATIONS_DIR, f"{number:04d}")


def _latest(run_dir: str) -> int:
    try:
        names = os.listdir(os.path.join(run_dir, ITERATIONS_DIR))
    except FileNotFoundError:
        return 0
    return max((int(name) for name in names if _NUMBERED.match(name)), default=0)


class History:
    """The history of one engine's iteration: `start`, `event` for each event, `finish`."""

    def __init__(
        self, run_dir: str | os.PathLike[str], *, assignment: str, epoch: int, clock: Clock, fs: Filesystem
    ) -> None:
        self.run_dir = os.fspath(run_dir)
        self.assignment = assignment
        self.epoch = epoch
        self.clock = clock
        self.fs = fs
        self.number = 0
        self.events = 0
        self._started = 0.0
        self._output: int | None = None

    def start(self) -> None:
        self.number = _latest(self.run_dir) + 1
        self._started = self.clock.time()
        directory = iteration_dir(self.run_dir, self.number)
        artifacts = os.path.join(self.run_dir, ARTIFACTS_DIR)
        for made in (directory, artifacts):
            self.fs.make_dir(made)
        self.fs.fsync_dir(os.path.dirname(directory))
        self.fs.fsync_dir(self.run_dir)
        self._output = self.fs.create(os.path.join(directory, OUTPUT_FILENAME))
        self.fs.fsync(self._output)
        self._meta(None)  # its directory sync makes the log's name durable too
        self._status("running")
        self._tasks("in-progress")
        self._replace(os.path.join(self.run_dir, NOTES_FILE), f"# Notes\n\nIteration {self.number}.\n".encode())

    def event(self, seq: int) -> None:
        assert self._output is not None
        line = {"type": "event", "iteration": self.number, "epoch": self.epoch, "n": seq}
        self.fs.write(self._output, json.dumps(line, sort_keys=True).encode("utf-8") + b"\n")
        self.events += 1

    def finish(self, outcome: str) -> None:
        """The log durable, then what the iteration and the run came to."""
        assert self._output is not None
        self.fs.fsync(self._output)
        self.fs.close(self._output)
        self._output = None
        summary = f"iteration {self.number}: {self.events} events, {outcome}\n"
        self._replace(os.path.join(self.run_dir, ARTIFACTS_DIR, ARTIFACT_FILE), summary.encode("utf-8"))
        self._meta(self.clock.time())
        self._tasks("completed" if outcome == "succeeded" else "failed")
        self._status(outcome)

    def close(self) -> None:
        """Drop the log's descriptor, as a kill would."""
        if self._output is not None:
            os.close(self._output)
            self._output = None

    def _replace(self, path: str, data: bytes) -> None:
        replace(path, data, self.fs)

    def _document(self, path: str, value: dict[str, Any]) -> None:
        self._replace(path, json.dumps(value, sort_keys=True).encode("utf-8") + b"\n")

    def _meta(self, ended: float | None) -> None:
        tokens = {"input": EVENT_INPUT_TOKENS * self.events, "output": EVENT_OUTPUT_TOKENS * self.events}
        self._document(os.path.join(iteration_dir(self.run_dir, self.number), META_FILE), {
            "number": self.number,
            "epoch": self.epoch,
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
