"""The catalogue reads that the client interfaces answer (PRD D.1, D.2).

The admin socket's verbs and the API's routes call the same functions, so both answer the same over one
catalogue. Each takes the one snapshot it is answered from, in which the caller has judged the credential
again (``ralphd.dist.controller.authority``), and writes nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ralphd.dist.controller import assignments
from ralphd.dist.controller.controller import NodeLink
from ralphd.dist.controller.ledger import View
from ralphd.dist.protocol import codec
from ralphd.dist.store import listing

MAX_DISCONNECTS = 64
# the author of a command bound before the upgrade, which no record names
UNKNOWN_AUTHOR = "unknown"


def _command(row: Mapping[str, Any]) -> dict[str, Any]:
    """A command binding as ``commands`` shows it: never its arguments."""
    record = None if row["answer"] is None else codec.decode(row["answer"])
    who = UNKNOWN_AUTHOR if row["legacy"] else {"id": row["principal"], "name": row["principal_name"]}
    return {
        **{name: row[name] for name in ("command_id", "run_id", "epoch", "assignment_id", "kind")},
        "principal": who,
        "legacy": bool(row["legacy"]),
        "state": "pending" if record is None else "answered",
        "answer": None if record is None else record["answer"],
        "result": None if record is None else record["result"],
    }


def page(
    view: View, kind: str, *, limit: Any = None, cursor: Any = None, run: str | None = None,
    where: Mapping[str, str] | None = None, newest: bool = False,
) -> dict[str, Any]:
    """One page of the listing `kind` (``ralphd.dist.store.listing``)."""
    found = listing.list_page(view, kind, limit=limit, cursor=cursor, run_id=run, where=where, newest=newest)
    items = [_command(row) for row in found.items] if kind == "commands" else list(found.items)
    return {"items": items, "cursor": found.next_cursor}


def run(view: View, run_id: str) -> dict[str, Any]:
    """One run's row, as ``runs`` lists it; all but its id is ``null`` for a run that only a job names,
    which has no row until its first assignment. ``run_not_found`` for a run that nothing names."""
    assignments.require_run(view, run_id)
    columns = listing.LISTINGS["runs"].columns
    row = view.one(f"SELECT {', '.join(columns)} FROM runs WHERE run_id = ?", (run_id,))
    return dict.fromkeys(columns) | {"run_id": run_id} if row is None else dict(zip(columns, row, strict=True))


def nodes(view: View, links: Mapping[str, NodeLink]) -> dict[str, Any]:
    """Each registered node, by name, with what `links` says of it now."""
    registered = dict(view.rows("SELECT name, installation FROM nodes"))
    revoked = {name for (name,) in view.rows("SELECT name FROM nodes WHERE revoked_generation IS NOT NULL")}
    # an unregistered name is known only by its disconnect history
    names = set(registered).union(name for (name,) in view.rows("SELECT DISTINCT node FROM node_disconnects"))
    found = []
    for name in sorted(names):
        last = view.rows(
            "SELECT link, cause, at FROM node_disconnects WHERE node = ? ORDER BY id DESC LIMIT ?",
            (name, MAX_DISCONNECTS),
        )
        current = links.get(name)
        found.append({
            "node": name,
            "identity": registered.get(name),
            "revoked": name in revoked,
            "eligible": current is not None and current.eligible,
            "link": None if current is None else current.link,
            "disconnects": [{"link": link, "cause": cause, "at": at} for link, cause, at in reversed(last)],
        })
    return {"items": found}


def catalogue(view: View) -> dict[str, Any]:
    """The catalogue as one read."""
    stop = view.one("SELECT cause, evidence, generation FROM stop WHERE id = 1")
    return {
        "id": view.catalogue_id,
        "generation": view.generation,
        "stop": None if stop is None else {
            "causes": stop[0].split(","), "evidence": codec.decode(stop[1]), "generation": stop[2],
        },
        "holds": [
            {"run": run, "cause": cause, "installation": installation,
             "evidence": codec.decode(evidence), "generation": generation}
            for run, cause, installation, evidence, generation in view.rows(
                "SELECT run_id, cause, installation, evidence, generation FROM holds ORDER BY run_id, cause"
            )
        ],
        "assignments": [
            {"assignment": assignment, "run": run, "epoch": epoch, "node": node, "delivery": delivery}
            for assignment, run, epoch, node, delivery in view.rows(
                "SELECT assignment_id, run_id, epoch, node, delivery FROM assignments"
                " ORDER BY issue_generation, assignment_id"
            )
        ],
        "completion_pending": [
            {"assignment": assignment, "run": run, "epoch": epoch, "tuple": codec.decode(found)}
            for assignment, run, epoch, found in view.rows(
                "SELECT assignment_id, run_id, epoch, tuple_json FROM completion_pending"
                " ORDER BY run_id, epoch"
            )
        ],
    }
