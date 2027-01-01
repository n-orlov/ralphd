"""The durable records the oracles read (PRD F), and the read-only catalogue connection.

`Observer` holds the catalogue's read-only connection, which the tap reopens after each controller
death (`ralphd.testing.distfake.tap`). `read_durable` gathers one look at everything durable: the
catalogue through that connection, and under each run root the fake engines' oracle files, sources and
marks and the launcher's state and effect records. Nothing here reads a worker's records, its buffer or
anything in memory.

An assignment has one installation. What another installation's run root holds of it (a copy a test
injected there) is kept among `Durable.engines` alone, so it never stands for the assignment's own.

`counted` has a controller's catalogue count its committed transactions, in each one as it commits: a
transaction that wrote nothing, which leaves the generation as it was, is told from one that never ran.
"""

from __future__ import annotations

import os
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ralphd.dist.protocol import codec, engine_records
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
    # command id -> run, epoch, assignment, kind, arguments, answer (the answer record, or None),
    # generation (of the binding commit)
    bindings: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    # (run, epoch) -> (seq, content as committed), in seq order
    events: Mapping[tuple[str, int], tuple[tuple[int, str], ...]] = field(default_factory=dict)
    cursors: Mapping[tuple[str, int], int] = field(default_factory=dict)
    # (run, epoch) -> assignment, outcome, final, tuple, generation
    verdicts: Mapping[tuple[str, int], Mapping[str, Any]] = field(default_factory=dict)
    holds: Mapping[str, tuple[str, ...]] = field(default_factory=dict)  # run -> causes
    stop: tuple[str, ...] = ()
    catalogue_id: str = ""
    generation: int = 0
    nodes: Mapping[str, str] = field(default_factory=dict)  # name -> registered installation
    attempts: Mapping[str, int] = field(default_factory=dict)  # installation -> last counted attempt
    runs: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)  # run -> owner, node, installation
    delivery: Mapping[str, str] = field(default_factory=dict)  # assignment id -> sent or accepted
    issued: Mapping[str, int] = field(default_factory=dict)  # assignment id -> issue generation
    pending: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)  # assignment id -> pending tuple
    advertised: Mapping[tuple[str, int], int] = field(default_factory=dict)  # (run, epoch) -> buffered seq
    held_since: Mapping[str, int] = field(default_factory=dict)  # run -> its first hold's generation
    stopped_since: int | None = None  # the stop's generation
    jobs: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)  # job id -> run, node asked for


@dataclass(frozen=True)
class Named:
    """The rows of the two tables that grow with a run which a look is asked for, by their keys."""

    events: Mapping[tuple[str, int], frozenset[int]] = field(default_factory=dict)  # (run, epoch) -> seqs
    commands: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Durable:
    catalogue: Catalogue
    # (run root, run) -> the run's oracle records, oldest first
    engines: Mapping[tuple[str, str], tuple[Mapping[str, Any], ...]] = field(default_factory=dict)
    installations: Mapping[str, str] = field(default_factory=dict)  # run root -> its marker's identity
    # (run, epoch) -> the engine's mark: device, inode, length and count of the durable part, chain
    marks: Mapping[tuple[str, int], Mapping[str, Any]] = field(default_factory=dict)
    # (run, epoch) -> the source as it is: device, inode, length
    sources: Mapping[tuple[str, int], Mapping[str, Any]] = field(default_factory=dict)
    # (assignment, command id) -> the launcher's effect record
    effects: Mapping[tuple[str, str], Mapping[str, Any]] = field(default_factory=dict)
    # assignment -> the launcher's state record; an unconfirmed one is no state
    launched: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)


def counted(conn: Any, *, counting: Callable[[], bool] = lambda: True) -> Any:
    """The catalogue connection to make a ledger of, each transaction the ledger commits counted by the
    commit itself (in the file's ``user_version``, which the package neither reads nor writes), while
    `counting` says so. A connection counted already is returned as it is, so a commit counts once,
    as the first to ask says."""
    return conn if isinstance(conn, _Counted) else _Counted(conn, counting)


class _Counted:
    def __init__(self, conn: Any, counting: Callable[[], bool]) -> None:
        self._inner = conn
        self._counting = counting

    def execute(self, sql: str, *parameters: Any) -> Any:
        if sql == "COMMIT" and self._counting():
            [(count,)] = self._inner.execute("PRAGMA user_version").fetchall()
            self._inner.execute(f"PRAGMA user_version = {count + 1}")
        return self._inner.execute(sql, *parameters)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class Observer:
    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self.opens = 0
        self._conn: sqlite3.Connection | None = None
        self._admitted: tuple[int, dict[str, Any]] | None = None  # the last `admission`, its data version
        self.reopen()

    def reopen(self) -> None:
        self.close()
        uri = f"{self.path.absolute().as_uri()}?mode=ro"
        self._conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=30.0)
        self.opens += 1

    def close(self) -> None:
        conn, self._conn, self._admitted = self._conn, None, None
        if conn is not None:
            conn.close()

    def _rows(self, sql: str, values: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        assert self._conn is not None, "the observer is closed"
        return self._conn.execute(sql, values).fetchall()

    def admission(self) -> dict[str, Any]:
        """The stop's causes, each held run's, the assignments an abort is bound to, the generation and
        the number of transactions (0 when the catalogue is not `counted`), as committed now."""
        # SQLite moves a connection's data version with each commit of another one
        [(version,)] = self._rows("PRAGMA data_version")
        if self._admitted is None or self._admitted[0] != version:
            self._admitted = version, self._admission()
        found = self._admitted[1]
        return {**found, "holds": dict(found["holds"])}

    def _admission(self) -> dict[str, Any]:
        with _Reading(self):
            aborts = self._rows("SELECT assignment_id FROM command_bindings WHERE kind = 'abort' ORDER BY 1")
            [(generation,)] = self._rows("SELECT generation FROM catalogue_meta")
            [(commits,)] = self._rows("PRAGMA user_version")
            return {
                "stop": self._stop(), "holds": self._holds(), "aborts": tuple(one for (one,) in aborts),
                "generation": generation, "commits": commits,
            }

    def _stop(self) -> tuple[str, ...]:
        return tuple(cause for (causes,) in self._rows("SELECT cause FROM stop") for cause in causes.split(","))

    def _holds(self) -> dict[str, tuple[str, ...]]:
        found: dict[str, tuple[str, ...]] = {}
        for run, cause in self._rows("SELECT run_id, cause FROM holds ORDER BY run_id, cause"):
            found[run] = (*found.get(run, ()), cause)
        return found

    def causes(self) -> Catalogue:
        """The causes of the stop and of the holds alone, which are all that J5 reads of what a delivery left."""
        with _Reading(self):
            return Catalogue(holds=self._holds(), stop=self._stop())

    def _events(self, named: Named | None) -> list[tuple[Any, ...]]:
        columns = "SELECT run_id, epoch, seq, content FROM events"
        if named is None:
            return self._rows(f"{columns} ORDER BY run_id, epoch, seq")
        found = []
        for (run, epoch), seqs in sorted(named.events.items()):
            found += self._rows(
                f"{columns} WHERE run_id = ?1 AND epoch = ?2 AND (seq IN ({', '.join(map(str, sorted(seqs)))})"
                " OR seq = (SELECT MAX(seq) FROM events WHERE run_id = ?1 AND epoch = ?2)) ORDER BY seq",
                (run, epoch),
            )
        return found

    def _bindings(self, named: Named | None) -> list[tuple[Any, ...]]:
        columns = (
            "SELECT command_id, run_id, epoch, assignment_id, kind, arguments, answer, bound_generation,"
            " principal, principal_name FROM command_bindings"
        )
        if named is None:
            return self._rows(columns)
        return [
            row for one in sorted(named.commands) for row in self._rows(f"{columns} WHERE command_id = ?1", (one,))
        ]

    def catalogue(self, named: Named | None = None) -> Catalogue:
        """The whole catalogue; given `named`, of its events and its bindings only those named, with the last
        event of each epoch named, and everything else whole."""
        with _Reading(self):
            issued = self._rows(
                "SELECT assignment_id, delivery, issue_generation, run_id, job_id, epoch, node, installation,"
                " catalogue_id, payload, payload_sha256 FROM assignments"
            )
            runs = self._rows("SELECT run_id, owner_job, node, installation FROM runs")
            assignments = {
                row[0]: dict(zip(
                    ("run", "job", "epoch", "node", "installation", "catalogue", "payload", "sha256"),
                    row[3:], strict=True,
                ))
                for row in issued
            }
            bindings = {
                row[0]: {
                    **dict(zip(
                        ("run", "epoch", "assignment", "kind", "arguments", "answer", "generation"), row[1:8],
                        strict=True,
                    )),
                    "principal": None if row[8] is None else {"id": row[8], "name": row[9]},
                }
                for row in self._bindings(named)
            }
            events: defaultdict[tuple[str, int], list[tuple[int, str]]] = defaultdict(list)
            for run, epoch, seq, content in self._events(named):
                events[run, epoch].append((seq, content))
            verdicts = {
                (run, epoch): {
                    "assignment": assignment, "outcome": outcome, "final": final, "tuple": _decoded(tup),
                    "generation": generation,
                }
                for run, epoch, assignment, outcome, final, tup, generation in self._rows(
                    "SELECT run_id, epoch, assignment_id, outcome, final_position, tuple_json,"
                    " committed_generation FROM verdicts"
                )
            }
            [(catalogue_id, generation)] = self._rows("SELECT catalogue_id, generation FROM catalogue_meta")
            stopped = self._rows("SELECT generation FROM stop")
            return Catalogue(
                assignments=assignments,
                owners={row[0]: row[1] for row in runs},
                bindings=bindings,
                events={key: tuple(found) for key, found in events.items()},
                cursors={(run, epoch): at for run, epoch, at in self._rows(
                    "SELECT run_id, epoch, cursor FROM event_cursors"
                )},
                verdicts=verdicts,
                holds=self._holds(),
                stop=self._stop(),
                catalogue_id=catalogue_id,
                generation=generation,
                nodes=dict(self._rows("SELECT name, installation FROM nodes WHERE removed_generation IS NULL")),
                attempts=dict(self._rows("SELECT installation, attempt FROM connection_attempts")),
                runs={
                    run: {"owner": owner, "node": node, "installation": installation}
                    for run, owner, node, installation in runs
                },
                delivery={row[0]: row[1] for row in issued},
                issued={row[0]: row[2] for row in issued},
                pending={
                    assignment: _decoded(tup)
                    for assignment, tup in self._rows("SELECT assignment_id, tuple_json FROM completion_pending")
                },
                advertised={(run, epoch): seq for run, epoch, seq in self._rows(
                    "SELECT run_id, epoch, seq FROM advertised_seqs"
                )},
                held_since=dict(self._rows("SELECT run_id, MIN(generation) FROM holds GROUP BY run_id")),
                stopped_since=stopped[0][0] if stopped else None,
                jobs={
                    job: {"run": run, "node": node}
                    for job, run, node in self._rows("SELECT job_id, run_id, node FROM jobs")
                },
            )


class _Reading:
    """One read transaction, so what is gathered is of one generation."""

    def __init__(self, observer: Observer) -> None:
        self.observer = observer

    def __enter__(self) -> None:
        self.observer._rows("BEGIN")

    def __exit__(self, *exc: object) -> None:
        self.observer._rows("COMMIT")


def _decoded(tup: str) -> dict[str, Any]:
    return codec.decode_canonical(tup.encode("utf-8"))


def _entries(directory: str) -> list[str]:
    try:
        return sorted(name for name in os.listdir(directory) if not is_temporary(name))
    except (FileNotFoundError, NotADirectoryError):
        return []


def _record(path: str, fields: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """A record that cannot be read, or lacks the form `fields` gives, says nothing."""
    try:
        return read_record(path, fields)
    except UnreadableRecord:
        return None


def _source(path: str) -> dict[str, Any] | None:
    try:
        found = os.stat(path)
    except FileNotFoundError:
        return None
    return {"device": str(found.st_dev), "inode": str(found.st_ino), "length": found.st_size}


def read_durable(observer: Observer, run_roots: Iterable[str | os.PathLike[str]]) -> Durable:
    catalogue = observer.catalogue()
    of_epoch = {(row["run"], row["epoch"]): row["installation"] for row in catalogue.assignments.values()}
    found = Durable(catalogue, engines={}, installations={}, marks={}, sources={}, effects={}, launched={})
    for root in map(os.fspath, run_roots):
        marker = _record(engine_records.run_root_marker_path(root))
        identity = None if marker is None else marker.get("identity")
        if identity is not None:
            found.installations[root] = identity

        def own(installation: str | None, identity: str | None = identity) -> bool:
            return installation is None or installation == identity  # none: the catalogue has no such one

        for run in _entries(root):
            run_dir = os.path.join(root, run)
            if run.startswith(".") or not os.path.isdir(run_dir):
                continue
            records = tuple(read_oracle(run_dir))
            if records:
                found.engines[root, run] = records
            for epoch in {one["epoch"] for one in records}:
                if not own(of_epoch.get((run, epoch))):
                    continue
                for held, one in (
                    (found.marks, _record(engine_records.mark_path(run_dir, epoch), engine_records.MARK_FIELDS)),
                    (found.sources, _source(engine_records.source_path(run_dir, epoch))),
                ):
                    if one is not None:
                        held[run, epoch] = one
        states = os.path.join(root, LAUNCHER_STATE_DIR)
        acted = os.path.join(root, LAUNCHER_EFFECTS_DIR)
        kept = [(states, name) for name in _entries(states)]
        kept += [(os.path.join(acted, one), name) for one in _entries(acted) for name in _entries(os.path.join(acted, one))]
        for directory, name in kept:
            record = _record(os.path.join(directory, name))
            if record is None:
                continue
            assignment = record["assignment"]
            if not own(catalogue.assignments.get(assignment, {}).get("installation")):
                continue
            if directory != states:
                found.effects[assignment, record["command"]] = record
            elif record["confirmed"]:
                found.launched[assignment] = record
    return found
