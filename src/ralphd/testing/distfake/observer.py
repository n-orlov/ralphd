"""The durable records the oracles read (PRD F), and the read-only catalogue connection.

`Observer` holds the catalogue's read-only connection, which the tap reopens after each controller
death (`ralphd.testing.distfake.tap`). `read_durable` gathers one look at everything durable: the
catalogue through that connection, and under each run root the fake engines' oracle files and marks
and the launcher's state and effect records. Nothing here reads a worker's records, its buffer or
anything in memory.
"""

from __future__ import annotations

import os
import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ralphd.dist.protocol import engine_records
from ralphd.dist.protocol.durable import UnreadableRecord, is_temporary, read_record
from ralphd.testing.distfake.engine import read_oracle

# where a launcher keeps its records under its run root
LAUNCHER_STATE_DIR = os.path.join(".launcher", "state")
LAUNCHER_EFFECTS_DIR = os.path.join(".launcher", "effects")


@dataclass(frozen=True)
class Catalogue:
    """The catalogue as one read transaction saw it. A run is keyed by its id, an epoch of it by
    ``(run, epoch)``."""

    # assignment id -> run, job, epoch, node, installation, catalogue, payload, sha256
    assignments: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    owners: Mapping[str, str | None] = field(default_factory=dict)  # run -> owner job
    # command id -> run, epoch, assignment, kind, arguments, answer (the answer record, or None)
    bindings: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    # (run, epoch) -> (seq, content as committed), in seq order
    events: Mapping[tuple[str, int], tuple[tuple[int, str], ...]] = field(default_factory=dict)
    cursors: Mapping[tuple[str, int], int] = field(default_factory=dict)
    # (run, epoch) -> assignment, outcome, final
    verdicts: Mapping[tuple[str, int], Mapping[str, Any]] = field(default_factory=dict)
    holds: Mapping[str, tuple[str, ...]] = field(default_factory=dict)  # run -> causes
    stop: tuple[str, ...] = ()


@dataclass(frozen=True)
class Durable:
    catalogue: Catalogue
    # (run root, run) -> the run's oracle records, oldest first
    engines: Mapping[tuple[str, str], tuple[Mapping[str, Any], ...]] = field(default_factory=dict)
    marks: Mapping[tuple[str, int], int] = field(default_factory=dict)  # (run, epoch) -> durable events
    # (assignment, command id) -> the launcher's effect record
    effects: Mapping[tuple[str, str], Mapping[str, Any]] = field(default_factory=dict)
    launched: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)  # assignment -> state record


class Observer:
    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self.opens = 0
        self._conn: sqlite3.Connection | None = None
        self.reopen()

    def reopen(self) -> None:
        self.close()
        uri = f"{self.path.absolute().as_uri()}?mode=ro"
        self._conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=30.0)
        self.opens += 1

    def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            conn.close()

    def _rows(self, sql: str) -> list[tuple[Any, ...]]:
        assert self._conn is not None, "the observer is closed"
        return self._conn.execute(sql).fetchall()

    def admission(self) -> dict[str, Any]:
        """The stop's causes and each held run's, as committed now."""
        with _Reading(self):
            return {"stop": self._stop(), "holds": self._holds()}

    def _stop(self) -> tuple[str, ...]:
        return tuple(cause for (causes,) in self._rows("SELECT cause FROM stop") for cause in causes.split(","))

    def _holds(self) -> dict[str, tuple[str, ...]]:
        found: dict[str, tuple[str, ...]] = {}
        for run, cause in self._rows("SELECT run_id, cause FROM holds ORDER BY run_id, cause"):
            found[run] = (*found.get(run, ()), cause)
        return found

    def catalogue(self) -> Catalogue:
        with _Reading(self):
            assignments = {
                row[0]: dict(zip(
                    ("run", "job", "epoch", "node", "installation", "catalogue", "payload", "sha256"),
                    row[1:], strict=True,
                ))
                for row in self._rows(
                    "SELECT assignment_id, run_id, job_id, epoch, node, installation, catalogue_id, payload,"
                    " payload_sha256 FROM assignments"
                )
            }
            bindings = {
                row[0]: dict(zip(("run", "epoch", "assignment", "kind", "arguments", "answer"), row[1:], strict=True))
                for row in self._rows(
                    "SELECT command_id, run_id, epoch, assignment_id, kind, arguments, answer FROM command_bindings"
                )
            }
            events: defaultdict[tuple[str, int], list[tuple[int, str]]] = defaultdict(list)
            for run, epoch, seq, content in self._rows(
                "SELECT run_id, epoch, seq, content FROM events ORDER BY run_id, epoch, seq"
            ):
                events[run, epoch].append((seq, content))
            verdicts = {
                (run, epoch): {"assignment": assignment, "outcome": outcome, "final": final}
                for run, epoch, assignment, outcome, final in self._rows(
                    "SELECT run_id, epoch, assignment_id, outcome, final_position FROM verdicts"
                )
            }
            return Catalogue(
                assignments=assignments,
                owners=dict(self._rows("SELECT run_id, owner_job FROM runs")),
                bindings=bindings,
                events={key: tuple(found) for key, found in events.items()},
                cursors={(run, epoch): at for run, epoch, at in self._rows(
                    "SELECT run_id, epoch, cursor FROM event_cursors"
                )},
                verdicts=verdicts,
                holds=self._holds(),
                stop=self._stop(),
            )


class _Reading:
    """One read transaction, so what is gathered is of one generation."""

    def __init__(self, observer: Observer) -> None:
        self.observer = observer

    def __enter__(self) -> None:
        self.observer._rows("BEGIN")

    def __exit__(self, *exc: object) -> None:
        self.observer._rows("COMMIT")


def _entries(directory: str) -> list[str]:
    try:
        return sorted(name for name in os.listdir(directory) if not is_temporary(name))
    except (FileNotFoundError, NotADirectoryError):
        return []


def _record(path: str) -> dict[str, Any] | None:
    """A record that cannot be read says nothing."""
    try:
        return read_record(path)
    except UnreadableRecord:
        return None


def read_durable(observer: Observer, run_roots: Iterable[str | os.PathLike[str]]) -> Durable:
    catalogue = observer.catalogue()
    engines: dict[tuple[str, str], tuple[Mapping[str, Any], ...]] = {}
    marks: dict[tuple[str, int], int] = {}
    effects: dict[tuple[str, str], Mapping[str, Any]] = {}
    launched: dict[str, Mapping[str, Any]] = {}
    for root in map(os.fspath, run_roots):
        for run in _entries(root):
            run_dir = os.path.join(root, run)
            if run.startswith(".") or not os.path.isdir(run_dir):
                continue
            records = tuple(read_oracle(run_dir))
            if records:
                engines[root, run] = records
            for epoch in {one["epoch"] for one in records}:
                mark = _record(engine_records.mark_path(run_dir, epoch))
                if mark is not None:
                    marks[run, epoch] = mark["count"]
        states = os.path.join(root, LAUNCHER_STATE_DIR)
        for name in _entries(states):
            state = _record(os.path.join(states, name))
            if state is not None:
                launched[state["assignment"]] = state
        acted = os.path.join(root, LAUNCHER_EFFECTS_DIR)
        for assignment_dir in _entries(acted):
            for name in _entries(os.path.join(acted, assignment_dir)):
                effect = _record(os.path.join(acted, assignment_dir, name))
                if effect is not None:
                    effects[effect["assignment"], effect["command"]] = effect
    return Durable(catalogue, engines, marks, effects, launched)
