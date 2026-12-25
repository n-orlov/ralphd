"""The one step that builds an assignment's completion tuple (PRD P.9).

`construct` takes an assignment record, the launcher's reading of that assignment and what the worker
ingested of its engine, and returns the tuple the record is to hold, or nothing while a precondition
is missing. It has two forms that never meet:

* ``finished`` (the tuple's ``exited`` form), for an engine the launcher read ``exited``
  [``completion_built_from_evidence``]: the outcome and evidence kind are the launcher's, and `final`
  is the count of the ingested history. That history is the whole of the final mark: ingestion read
  the exited engine's source to it (``ralphd.dist.worker.ingest.read_history``), and what it could not
  read that far it reported as unavailable instead of coming here.
* ``never_started``, for a ``pending`` record the launcher read ``cancelled`` or ``refused``
  [``never_started_tuple``], with no source, mark, buffered event or engine of its own on the lock:
  the outcome follows from the launcher state, and `final` is 0.

The caller writes the tuple into the record before anyone is told of it, and it never changes.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from typing import Any

from ralphd.dist.protocol import engine_records, frames, seam


def _absent(path: str) -> bool:
    """Whether there is nothing at `path`; what cannot be looked at is taken to be there."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def construct(
    record: Mapping[str, Any],
    reply: Mapping[str, Any],
    *,
    run_dir: str,
    buffered: Sequence[Mapping[str, Any]],
    source: tuple[str, str] | None,
) -> tuple[str, dict[str, Any]] | None:
    """The state the record moves to and the tuple it then holds, or ``None``.

    `reply` is the launcher's reply to the `query` for this assignment, `buffered` the run and epoch's
    buffered events after the look that followed it, and `source` the source that was read, when one
    was.
    """
    assignment, epoch = record["assignment"], record["epoch"]
    state = reply["state"]
    if state in frames.NEVER_STARTED_OUTCOME:
        holder = reply["holder"]
        own = holder is not None and (holder["assignment"], holder["epoch"]) == (assignment, epoch)
        if (
            record["state"] != "pending"
            or own
            or buffered
            or source is not None
            or not _absent(engine_records.source_path(run_dir, epoch))
            or not _absent(engine_records.mark_path(run_dir, epoch))
            or not seam.enabled("never_started_tuple")
        ):
            return None
        outcome = frames.NEVER_STARTED_OUTCOME[state]
        return "never_started", _tuple(assignment, epoch, outcome, state, 0)

    outcome, evidence = reply["outcome"], reply["evidence"]
    if state != "exited" or outcome not in frames.EXIT_OUTCOMES or evidence not in frames.EXIT_EVIDENCE:
        if seam.enabled("completion_built_from_evidence"):
            return None
        # disabled: an engine with no evidence of its end is taken for one that died and recorded none
        outcome, evidence = "failed", "child"
    final = buffered[-1]["seq"] if buffered else 0  # the last record is never trimmed
    return "finished", _tuple(assignment, epoch, outcome, evidence, final)


def _tuple(assignment: str, epoch: int, outcome: str, evidence: str, final: int) -> dict[str, Any]:
    return {"assignment": assignment, "epoch": epoch, "outcome": outcome, "evidence": evidence, "final": final}
