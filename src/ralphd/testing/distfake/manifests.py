"""Manifests a test writes itself, and the catalogue rows they are judged against.

`hello` and `assignment_entry` build what a worker would send, each field a test's to change.
`seed_catalogue` puts nodes, jobs, runs, assignments and command bindings straight into a catalogue
file's connection, for a scenario that starts after work was handed out.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Sequence
from typing import Any

from ralphd.dist.protocol import codec, frames
from ralphd.dist.protocol.manifest import manifest_digest, record_digest

CATALOGUE = "cat-0001"
NODES = {"node-a": "inst-a", "node-b": "inst-b"}
PAYLOAD = b"{}"
SHA = hashlib.sha256(PAYLOAD).hexdigest()
# run n is assignment a-n of job-n at epoch 1 on node-a, accepted
RUNS = 3


def seed_catalogue(conn: sqlite3.Connection, *, bindings: Sequence[str] = (), delivery: str = "accepted") -> None:
    """Rows of a created catalogue named `CATALOGUE`, at generation 5; `conn` is in autocommit mode.

    Each id in `bindings` is a `note` bound to run-1's assignment, unanswered. Every assignment's
    delivery is `delivery`: a manifest that lacks an accepted one holds its run.
    """
    for name, identity in NODES.items():
        conn.execute(
            "INSERT INTO nodes (name, installation, registered_generation) VALUES (?, ?, 1)", (name, identity)
        )
    for n in range(1, RUNS + 1):
        conn.execute("INSERT INTO jobs VALUES (?, ?, ?, 'node-a', ?, 1)", (f"job-{n}", PAYLOAD, SHA, f"run-{n}"))
        conn.execute(
            "INSERT INTO runs (run_id, owner_job, node, installation, created_generation)"
            " VALUES (?, ?, 'node-a', 'inst-a', 1)",
            (f"run-{n}", f"job-{n}"),
        )
        conn.execute(
            "INSERT INTO assignments VALUES (?, ?, ?, 1, 'node-a', 'inst-a', ?, 2, ?, ?, ?)",
            (f"a-{n}", f"run-{n}", f"job-{n}", CATALOGUE, PAYLOAD, SHA, delivery),
        )
    version = conn.execute("SELECT schema_version FROM catalogue_meta WHERE id = 1").fetchone()[0]
    for command in bindings:
        if version == 1:  # a fixture of version 1 holds a1's row alone
            conn.execute(
                "INSERT INTO command_bindings VALUES (?, 'run-1', 1, 'a-1', 'note', '{}', 3, NULL)", (command,)
            )
        else:
            bind(conn, command, run="run-1", assignment="a-1", generation=3)
    conn.execute("UPDATE catalogue_meta SET generation = 5")


# who bound the seeded commands, as a binding, its frame and a worker's log hold it
PRINCIPAL: dict[str, str] = {"id": "local", "name": "local"}


def bound(
    command: str, *, run: str, assignment: str, generation: int, epoch: int = 1, kind: str = "note",
    arguments: str = "{}", answer: str | None = None,
) -> list[tuple[str, tuple[Any, ...]]]:
    """The statements of one bound command of `local`: its binding, its request binding and its audit
    row, numbered after the last there is."""
    digest = hashlib.sha256(arguments.encode("utf-8")).hexdigest()
    state = "pending" if answer is None else "final"
    return [
        (
            "INSERT INTO command_bindings VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'local', 'local', 0)",
            (command, run, epoch, assignment, kind, arguments, generation, answer),
        ),
        (
            "INSERT INTO request_bindings (request_id, principal, action, target, digest, state, outcome,"
            " bound_generation) VALUES (?, 'local', ?, ?, ?, ?, NULL, ?)",
            (command, kind, run, digest, state, generation),
        ),
        (
            "INSERT INTO audit_log (number, at, principal, name, role, interface, action, target, request_id,"
            " outcome, state, kind, arguments_sha256, arguments_length, count) VALUES ((SELECT"
            " COALESCE(MAX(number), 0) + 1 FROM audit_log), '1970-01-01T00:00:00+00:00', 'local', 'local',"
            " 'admin', 'socket', ?, ?, ?, 'accepted', ?, ?, ?, ?, 1)",
            (kind, run, command, state, kind, digest, len(arguments.encode("utf-8"))),
        ),
    ]


def bind(conn: sqlite3.Connection, command: str, **binding: Any) -> None:
    """`bound`, on a connection that writes."""
    for statement, parameters in bound(command, **binding):
        conn.execute(statement, parameters)


def assignment_frame(n: int = 1, *, epoch: int = 1, assignment: str | None = None) -> dict[str, Any]:
    """The `assignment` frame's fields that handed seeded assignment `n` to node-a."""
    return {
        "run": f"run-{n}",
        "assignment": assignment or f"a-{n}",
        "job": f"job-{n}",
        "epoch": epoch,
        "node": "node-a",
        "installation": "inst-a",
        "catalogue": CATALOGUE,
        "generation": 2,
        "payload": PAYLOAD.decode(),
        "sha256": SHA,
        "stop_timeout_seconds": 30,
    }


def completion(n: int = 1, *, outcome: str = "succeeded", evidence: Any = "child", final: int = 0) -> dict[str, Any]:
    return {"assignment": f"a-{n}", "epoch": 1, "outcome": outcome, "evidence": evidence, "final": final}


def launcher(state: str = "live", *, outcome: Any = None, evidence: Any = None, mark: Any = None) -> dict[str, Any]:
    return {"state": state, "outcome": outcome, "evidence": evidence, "mark": mark}


def assignment_entry(n: int = 1, *, payload: bytes = PAYLOAD, **changes: Any) -> dict[str, Any]:
    """The entry of seeded assignment `n` as its healthy worker reports it while its engine runs."""
    entry = {
        "entry": "assignment",
        "run": f"run-{n}",
        "assignment": f"a-{n}",
        "job": f"job-{n}",
        "epoch": 1,
        "node": "node-a",
        "installation": "inst-a",
        "catalogue": CATALOGUE,
        "generation": 2,
        "sha256": record_digest(payload, SHA),
        "state": "live",
        "completion": None,
        "launcher": launcher(),
        "lock": {"reading": "own", "holder": {"assignment": f"a-{n}", "epoch": 1}},
        "buffered": None,
        "commands": [],
    }
    return {**entry, **changes}


def finished_entry(n: int = 1, **changes: Any) -> dict[str, Any]:
    """The entry of seeded assignment `n` once it has exited and holds its tuple."""
    changes = {
        "state": "finished",
        "completion": completion(n),
        "launcher": launcher("exited", outcome="succeeded", evidence="child"),
        "lock": {"reading": "free", "holder": None},
        **changes,
    }
    return assignment_entry(n, **changes)


def command_entry(command: str = "c-1", *, result: Any = None, **changes: Any) -> dict[str, Any]:
    """A `done` command-log entry of the seeded binding `command`, or `begin` without a result."""
    entry = {
        "command": command,
        "state": "begin" if result is None else "done",
        "binding": {
            "run": "run-1", "epoch": 1, "assignment": "a-1", "kind": "note", "arguments": "{}",
            "principal": dict(PRINCIPAL),
        },
        "reply": None if result is None else {"answer": "ok", "result": result, "source": "engine"},
    }
    return {**entry, **changes}


def hello(
    entries: Sequence[dict[str, Any]] = (), *, attempt: int = 1, digest: str | None = None, **header: Any
) -> str:
    """node-a's `hello`, bound to `CATALOGUE` at generation 5, its digest computed unless given."""
    fields = {
        "version": frames.PROTOCOL_VERSION,
        "attempt": attempt,
        "name": "node-a",
        "identity": "inst-a",
        "catalogue": CATALOGUE,
        "generation": 5,
        "scan": "ok",
        "watermarks": [],
        "evidence": [],
        "entries": list(entries),
        **header,
    }
    fields["digest"] = manifest_digest(fields) if digest is None else digest
    return codec.canonical_dumps({"type": "hello", **fields}).decode()


def refusal(kind: str, *, run: str = "run-1", assignment: str = "a-1", epoch: int = 1) -> dict[str, Any]:
    """A refusal of one assignment as the authority directory keeps it (`authority_dir.REFUSAL`), with
    what a refusal of `kind` holds."""
    names = {"run": run, "epoch": epoch, "assignment": assignment}
    binding = {**names, "kind": frames.ABORT_KIND, "arguments": "{}", "principal": None}
    holds = {"verdict": {"owes": "stop"}, "abort": {"command": "c-1", "binding": binding}, "stop": {}}[kind]
    return {**names, "kind": kind, "reason": kind, **holds}
