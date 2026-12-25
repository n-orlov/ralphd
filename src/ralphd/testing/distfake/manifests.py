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
        conn.execute("INSERT INTO nodes VALUES (?, ?, 1)", (name, identity))
    for n in range(1, RUNS + 1):
        conn.execute("INSERT INTO jobs VALUES (?, ?, ?, 'node-a', ?, 1)", (f"job-{n}", PAYLOAD, SHA, f"run-{n}"))
        conn.execute("INSERT INTO runs VALUES (?, ?, 'node-a', 'inst-a', 1)", (f"run-{n}", f"job-{n}"))
        conn.execute(
            "INSERT INTO assignments VALUES (?, ?, ?, 1, 'node-a', 'inst-a', ?, 2, ?, ?, ?)",
            (f"a-{n}", f"run-{n}", f"job-{n}", CATALOGUE, PAYLOAD, SHA, delivery),
        )
    for command in bindings:
        conn.execute("INSERT INTO command_bindings VALUES (?, 'run-1', 1, 'a-1', 'note', '{}', 3, NULL)", (command,))
    conn.execute("UPDATE catalogue_meta SET generation = 5")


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
        "binding": {"run": "run-1", "epoch": 1, "assignment": "a-1", "kind": "note", "arguments": "{}"},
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
