"""The compatibility table (PRD P.8): one assignment entry against its launcher, lock and catalogue.

`judge` is pure: it takes a decoded assignment entry of a manifest (``ralphd.dist.protocol.manifest``)
and what the catalogue and the rest of that manifest hold about it, and returns the row of the table
that decides and the hold it calls for, if any. Rows are tried in order and the first match decides.
It reads the entry's record state, tuple, launcher reading and lock, and nothing else of it; whose
the entry is, and every check of its tuple against the catalogue, are other steps of the transition
(P.7).

A record is *running* when it is `pending` or `live`, or its launcher reads `live` with the worker's
own engine on the lock. A lock reads *free* when nothing holds it, and also when an identified engine
of a later epoch of the same run does [``lock_read_by_holder``].

A state behind one the catalogue already committed is in no row and falls to row 14: a `pending`
record whose launcher says no engine ran (`none`, `starting`, `cancelled`, `refused`) for an
assignment whose events the catalogue holds.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ralphd.dist.protocol import codec, frames, seam

# the launcher states under which no engine of the assignment has run as far as the launcher knows
_NO_ENGINE: tuple[str, ...] = ("none", "starting", "cancelled", "refused")
_NEVER_STARTED = tuple(frames.NEVER_STARTED_OUTCOME)


@dataclass(frozen=True)
class Standing:
    """What stands beside one assignment entry."""

    later_epoch: bool  # the manifest or the catalogue holds a later epoch of the run
    verdict: bool  # the assignment has one
    completion_pending: bool  # the catalogue holds its `completion_pending`
    completion: Mapping[str, Any] | None  # the tuple the catalogue committed for it
    history: bool  # the catalogue committed events of it


@dataclass(frozen=True)
class Judged:
    """The deciding row of P.8's table and the hold cause it raises; no cause is an ordinary entry."""

    row: int
    cause: str | None = None


def tuple_agrees(completion: Mapping[str, Any], launcher: Mapping[str, Any]) -> bool:
    """Whether a tuple says what the launcher read beside it says (P.9)."""
    state, evidence, outcome = launcher["state"], completion["evidence"], completion["outcome"]
    if state in _NEVER_STARTED:
        return evidence == state and outcome == frames.NEVER_STARTED_OUTCOME[state] and completion["final"] == 0
    if state != "exited" or evidence not in frames.EXIT_EVIDENCE:
        return False
    # the launcher's readings are judged fields, of any type: only strings and counts are compared
    if not isinstance(launcher["evidence"], str) or not isinstance(launcher["outcome"], str):
        return False
    if evidence != launcher["evidence"] or outcome != launcher["outcome"]:
        return False
    mark = launcher["mark"]
    if mark is None:
        return True
    return isinstance(mark, Mapping) and type(mark.get("count")) is int and mark["count"] == completion["final"]


def _same_tuple(one: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    # canonical bytes: a tuple's evidence may nest too deeply for `==`
    return codec.canonical_dumps(dict(one)) == codec.canonical_dumps(dict(other))


def _is_free(lock: Mapping[str, Any], epoch: int) -> bool:
    if lock["reading"] == "free":
        return True
    # an `other` holder is an identified engine of this run on this run root
    return lock["reading"] == "other" and lock["holder"]["epoch"] > epoch and seam.enabled("lock_read_by_holder")


def judge(entry: Mapping[str, Any], standing: Standing) -> Judged:
    """The row of the table that decides `entry`."""
    record, completion, launcher = entry["state"], entry["completion"], entry["launcher"]
    state, own = launcher["state"], entry["lock"]["reading"] == "own"

    if state in ("ambiguous", "unreadable"):
        return Judged(1, "launch_ambiguous")
    running = record in ("pending", "live") or (state == "live" and own)
    if running and standing.later_epoch:
        return Judged(2, "stale_epoch_live")
    if running and standing.verdict:
        return Judged(3, "live_after_verdict")
    if record in ("pending", "live") and standing.completion_pending and seam.enabled("live_vs_completion_pending"):
        return Judged(4, "completion_conflict")
    if (
        completion is not None
        and standing.completion is not None
        and not _same_tuple(completion, standing.completion)
        and seam.enabled("first_tuple_final")
    ):
        return Judged(5, "completion_conflict")

    free = _is_free(entry["lock"], entry["epoch"])
    behind = record == "pending" and standing.history and state in _NO_ENGINE
    if not behind:
        if record == "pending":
            if state in ("none", "starting") and (free or own):
                return Judged(6)
            if state == "live" and own and seam.enabled("readopt_pending_live"):
                return Judged(7)
            if state in ("exited", *_NEVER_STARTED) and free:
                return Judged(8)
        elif record == "live":
            if state == "live" and own:
                return Judged(9)
            if state == "exited" and free:
                return Judged(10)
            if state in _NEVER_STARTED and free:
                return Judged(11, "execution_mismatch" if seam.enabled("live_vs_never_started") else None)
        elif record == "finished" and state == "exited" and free:
            return Judged(12, None if tuple_agrees(completion, launcher) else frames.COMPLETION_UNPROVEN)
        elif record == "never_started" and state in _NEVER_STARTED and free:
            return Judged(13, None if tuple_agrees(completion, launcher) else frames.COMPLETION_UNPROVEN)
    return Judged(14, "execution_mismatch" if seam.enabled("unlisted_pair_holds") else None)
