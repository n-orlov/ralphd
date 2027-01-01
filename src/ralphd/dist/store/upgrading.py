"""Whether a version 1 catalogue may be migrated (PRD C.8, C.2), which every ordinary start asks.

A version 1 catalogue is migrated only when it is drained, and only when its id has the form every
later frame and token is sized for. `inspect_upgrade` judges a private copy, after the classification
and a1's consistency check, so a refusal leaves the catalogue's files as they were.

b1's catalogue, of version 2, is held to the same rule before it is upgraded (`b1_refusal` has the words
for it, and the start table refuses with them).

A drained catalogue has no stop, no hold, no run in the queue, no assignment without its verdict (the
row a1 leaves of a completion beside its verdict is no reason), no unanswered command, and no node
name or installation identity longer than A.3 allows.

`check_migrated` checks what the migration made of it, before that commits.
"""

from __future__ import annotations

import os
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ralphd.dist.protocol import seam, upgrade
from ralphd.dist.protocol.names import MAX_NAME_BYTES
from ralphd.dist.store import classify as cls
from ralphd.dist.store import consistency
from ralphd.dist.store.catalogue import CatalogueInconsistent

_CATALOGUE_ID = re.compile(r"[0-9a-fA-F]{32}\Z")
_SHOWN = 64  # characters of a name or a command id a refusal quotes


@dataclass(frozen=True)
class Cause:
    text: str
    permanent: bool  # no amount of running the old version drains it


def _short(text: str) -> str:
    return repr(text if len(text) <= _SHOWN else f"{text[:_SHOWN]}...")


def _over(text: str) -> int | None:
    size = len(text.encode("utf-8"))
    return size if size > MAX_NAME_BYTES else None


def undrained(conn: sqlite3.Connection) -> list[Cause]:
    """Every reason a consistent catalogue of version 1 or 2 is not drained, each such run named."""
    found: list[Cause] = []
    for (cause,) in conn.execute("SELECT cause FROM stop"):
        found.append(Cause(f"the catalogue is stopped ({cause})", True))
    for run, cause in conn.execute("SELECT run_id, cause FROM holds ORDER BY run_id, cause"):
        found.append(Cause(f"run {run} is held ({cause})", True))
    for (run,) in conn.execute(
        "SELECT j.run_id FROM queue q JOIN jobs j ON j.job_id = q.job_id ORDER BY q.position"
    ):
        found.append(Cause(f"run {run} is queued", False))
    for assignment, run in conn.execute(
        "SELECT a.assignment_id, a.run_id FROM assignments a WHERE NOT EXISTS"
        " (SELECT 1 FROM verdicts v WHERE v.assignment_id = a.assignment_id) ORDER BY a.run_id, a.epoch"
    ):
        found.append(Cause(f"assignment {assignment} of run {run} has no verdict", False))
    for command, run in conn.execute(
        "SELECT command_id, run_id FROM command_bindings WHERE answer IS NULL ORDER BY run_id, command_id"
    ):
        found.append(Cause(f"command {_short(command)} of run {run} is unanswered", False))
    for name, identity in conn.execute("SELECT name, installation FROM nodes ORDER BY name"):
        if size := _over(name):
            found.append(Cause(f"node name {_short(name)} is {size} bytes, over {MAX_NAME_BYTES}", True))
        if size := _over(identity):
            found.append(Cause(f"the identity of node {_short(name)} is {size} bytes, over {MAX_NAME_BYTES}", True))
    return found


def refused_causes(conn: sqlite3.Connection) -> list[Cause]:
    """What of `undrained` refuses the upgrade of the catalogue of `conn`, of version 1 or b1's."""
    causes = undrained(conn)
    return causes if causes and seam.enabled("upgrade_needs_drain") else []


def refusal(causes: list[Cause]) -> str:
    """The controller's words: every cause, then what to do about each sort of them."""
    text = f"this catalogue {upgrade.NOT_DRAINED}: {'; '.join(c.text for c in causes)}."
    if any(not c.permanent for c in causes):
        text += (
            f" {upgrade.UPGRADE_STEPS}. A node that never returns, or a run waiting on an event too large"
            " for a frame, would keep a run from ever being drained."
        )
    if any(c.permanent for c in causes):
        text += (
            " The stop, a hold, or a node name or identity too long can never be drained: such an"
            " installation stays on the old version, and a new one beside it starts with a new catalogue"
            " and new worker state directories."
        )
    return text


# B.5's order of the upgrade from b1, as the controller's refusal gives it
B1_ORDER = (
    "The order of the upgrade: submit nothing more and drain with b1 running, since only its processes can"
    " finish their work; then stop all of b1's processes, controller, workers and launchers, keep them from"
    " starting again, and see that none is left; upgrade the controller first, with every worker and launcher"
    " still stopped; upgrade no state directory or run root until the controller has passed its drain check"
    " and finished the upgrade, and until then run no new worker's `identity`, `join` or `join --rotate` over"
    " an existing state directory"
)


def b1_refusal(causes: list[Cause]) -> str:
    """The controller's words for b1's undrained catalogue: what is still to drain, apart from it what b1's
    drain check calls permanent, and the order of the upgrade."""
    text = "this catalogue is b1's and is not drained."
    if drainable := [c.text for c in causes if not c.permanent]:
        text += f" Still to drain, with b1 running: {'; '.join(drainable)}."
    if permanent := [c.text for c in causes if c.permanent]:
        text += (
            f" Can't be drained, on b1 either, so this catalogue stays on b1: {'; '.join(permanent)}."
        )
    return f"{text} Nothing has been upgraded, and b1 may run again. {B1_ORDER}"


def judge(conn: sqlite3.Connection, first: cls.Classification) -> cls.Classification:
    """`first`, of a catalogue that passed every other check, or the refusal to migrate it."""
    if first.schema_version != 1:
        return first
    if not _CATALOGUE_ID.match(first.catalogue_id or ""):
        reason = cls.UNSUPPORTED
        detail = f"the catalogue id {_short(first.catalogue_id or '')} is not 32 hexadecimal characters"
    elif causes := refused_causes(conn):
        reason, detail = upgrade.UNDRAINED, refusal(causes)
    else:
        return first
    return cls.Classification(reason, detail, first.catalogue_id, first.schema_version, first.generation)


Also = Callable[[sqlite3.Connection, cls.Classification], None]


def inspect_upgrade(path: str | os.PathLike[str], *, also: Also | None = None, **kwargs: Any) -> cls.Classification:
    """`consistency.classify_with_consistency`, with the refusals to migrate a version 1 catalogue.

    `also` reads the same private copy of a catalogue that passed all of them, and refuses by raising.
    """

    def then(conn: sqlite3.Connection, first: cls.Classification) -> cls.Classification:
        judged = judge(conn, first)
        if also is not None and judged.ok:
            also(conn, judged)
        return judged

    return consistency.inspect(path, then=then, **kwargs)[0]


def check_migrated(conn: sqlite3.Connection) -> None:
    """Refuse a migration's result that fails the consistency check of the version it now stores."""
    if findings := consistency.check_consistency(conn):
        raise CatalogueInconsistent(consistency.summarise(findings))
