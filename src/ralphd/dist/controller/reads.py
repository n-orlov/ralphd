"""The catalogue reads that the client interfaces answer (PRD D.1, D.2).

The admin socket's verbs and the API's routes call the same functions, so both answer the same over one
catalogue. Each takes the one snapshot it is answered from, in which the caller has judged the credential
again (``ralphd.dist.controller.authority``), and writes nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ralphd.dist.controller import assignments, opening
from ralphd.dist.controller.controller import Controller, NodeLink
from ralphd.dist.controller.delivery import contact_time
from ralphd.dist.controller.ledger import View
from ralphd.dist.controller.stop_holds import held_causes
from ralphd.dist.protocol import codec, frames, manifest, transport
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
    where: Mapping[str, str] | None = None, newest: bool = False, controller: Controller,
) -> dict[str, Any]:
    """One page of the listing `kind` (``ralphd.dist.store.listing``); `controller` knows which
    nodes are there, which says of a run whether it is stale."""
    found = listing.list_page(view, kind, limit=limit, cursor=cursor, run_id=run, where=where, newest=newest)
    items = [_command(row) for row in found.items] if kind == "commands" else list(found.items)
    if kind == "runs":
        items = _told_runs(view, items, controller)
    if kind in ("runs", "jobs"):
        items = _told_waiting(view, items, "run_id" if kind == "runs" else "job_id")
    return {"items": items, "cursor": found.next_cursor}


def run(view: View, run_id: str, controller: Controller) -> dict[str, Any]:
    """One run's row, as ``runs`` lists it; all but its id is ``null`` for a run that only a job names,
    which has no row until its first assignment. ``run_not_found`` for a run that nothing names."""
    assignments.require_run(view, run_id)
    columns = listing.LISTINGS["runs"].columns
    row = view.one(f"SELECT {', '.join(columns)} FROM runs WHERE run_id = ?", (run_id,))
    found = dict.fromkeys(columns) | {"run_id": run_id} if row is None else dict(zip(columns, row, strict=True))
    return _told_waiting(view, _told_runs(view, [found], controller), "run_id")[0]


def _told_runs(view: View, items: list[dict[str, Any]], controller: Controller) -> list[dict[str, Any]]:
    """`items`, the runs, with what `runs` says of each beside its row."""
    return _told_cause(view, _told_stale(view, _told_legacy(view, items), controller))


def stale(view: View, node: str | None, installation: str | None, controller: Controller) -> dict[str, Any]:
    """What is said of a run of `node`, on that `installation`, while the machine is not there (E.5): `stale` when the node has no
    welcomed link, with the time of the last contact with it, ``null`` when none is known. That is the
    catalogue's, or a later one of which only this controller knows. A run that no node has yet is not stale."""
    link = None if node is None else controller.link_to(installation)
    if node is None or link is not None and link.eligible:
        return {"stale": False, "last_contact": None}
    found = view.one("SELECT contact_at FROM nodes WHERE installation = ?", (installation,))
    known = [] if found is None or found[0] is None else [found[0]]
    if installation in controller.heard:
        known.append(contact_time(controller.heard[installation]))
    return {"stale": True, "last_contact": max(known, default=None)}


def _told_stale(view: View, items: list[dict[str, Any]], controller: Controller) -> list[dict[str, Any]]:
    told = []
    for item in items:
        of = view.one("SELECT installation FROM runs WHERE run_id = ?", (item["run_id"],))
        told.append({**item, **stale(view, item["node"], None if of is None else of[0], controller)})
    return told


def _told_cause(view: View, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`items`, the runs, each under a hold naming its causes in `held`, and all under the stop naming
    the stop's causes in `stopped` (E.5)."""
    row = view.one("SELECT cause FROM stop WHERE id = 1")
    under = {} if row is None else {"stopped": row[0].split(",")}
    told = []
    for item in items:
        causes = list(held_causes(view, item["run_id"]))
        told.append({**item, **under, **({"held": causes} if causes else {})})
    return told


def refusal_of(view: View, installation: str | None) -> str | None:
    """The refusal `installation` stands under, ``None`` when it stands under none: revoked, or else its
    manifest over the limit (C.3)."""
    found = view.one(
        "SELECT revoked_generation, manifest_refused FROM nodes WHERE installation = ?", (installation,)
    )
    if found is None:
        return None
    if found[0] is not None:
        return opening.NODE_REVOKED
    return None if found[1] is None else frames.MANIFEST_TOO_LARGE


def _told_legacy(view: View, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`items`, the runs, each saying in `legacy` whether it was made before the upgrade (C.8): no
    later than the generation the catalogue was migrated at. ``null`` for a run that has no row."""
    [upgraded] = view.one("SELECT upgraded_generation FROM catalogue_meta")
    return [
        {**item, "legacy": None if (made := item["created_generation"]) is None
         else upgraded is not None and made <= upgraded}
        for item in items
    ]


def _told_waiting(view: View, items: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    """`items`, each that waits for a node refused ``manifest_too_large`` saying so, in `waiting_on`
    (C.3): a job queued for that node, and an assignment to it that has no verdict."""
    rows = view.rows(
        "SELECT w.run_id, w.job_id, n.name FROM ("
        # a queued job is pinned to a name, which means the current registration
        "SELECT j.run_id, j.job_id, c.installation FROM queue q JOIN jobs j ON j.job_id = q.job_id"
        " JOIN nodes c ON c.name = q.node AND c.removed_generation IS NULL"
        " UNION ALL SELECT a.run_id, a.job_id, a.installation FROM assignments a"
        " WHERE a.epoch = (SELECT MAX(epoch) FROM assignments WHERE run_id = a.run_id)"
        " AND NOT EXISTS (SELECT 1 FROM verdicts v WHERE v.run_id = a.run_id AND v.epoch = a.epoch)"
        ") w JOIN nodes n ON n.installation = w.installation"
        " WHERE n.manifest_refused IS NOT NULL AND n.revoked_generation IS NULL"
    )
    column = ("run_id", "job_id").index(key)
    waiting = {row[column]: {"node": row[2], "refused": frames.MANIFEST_TOO_LARGE} for row in rows}
    return [{**item, "waiting_on": waiting[item[key]]} if item[key] in waiting else item for item in items]


def nodes(view: View, links: Mapping[str, NodeLink]) -> dict[str, Any]:
    """Each registered node, by name, with what `links`, which is by installation, says of it now."""
    # a name means the current registration here: what a removed installation left is not its (B.3)
    registered = dict(view.rows("SELECT name, installation FROM nodes WHERE removed_generation IS NULL"))
    sizes = {
        name: found
        for name, *found in view.rows(
            "SELECT name, manifest_bytes, manifest_limit, manifest_refused FROM nodes WHERE removed_generation IS NULL"
        )
    }
    revoked = {name for (name,) in view.rows(
        "SELECT name FROM nodes WHERE revoked_generation IS NOT NULL AND removed_generation IS NULL"
    )}
    # an unregistered name is known only by its disconnect history
    names = set(registered).union(name for (name,) in view.rows("SELECT DISTINCT node FROM node_disconnects"))
    found = []
    for name in sorted(names):
        last = view.rows(
            "SELECT link, cause, at FROM node_disconnects WHERE node = ? AND (installation IS NULL OR installation = ?)"
            " ORDER BY id DESC LIMIT ?",
            (name, registered.get(name), MAX_DISCONNECTS),
        )
        current = None if name not in registered else links.get(registered[name])
        size, limit, refused = sizes.get(name, (None, None, None))
        limit = transport.MAX_FRAME_BYTES if limit is None else limit
        found.append({
            "node": name,
            "identity": registered.get(name),
            "revoked": name in revoked,
            "eligible": current is not None and current.eligible,
            "link": None if current is None else current.link,
            "manifest_bytes": size,
            "manifest_limit": limit,
            "manifest_warning": size is not None and manifest.warns(size, limit),
            "refused": None if refused is None else frames.MANIFEST_TOO_LARGE,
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
