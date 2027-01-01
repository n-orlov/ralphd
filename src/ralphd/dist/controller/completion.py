"""Completion at the controller: a tuple's checks, and the commit of a completion and its verdict
(PRD P.9).

A tuple arrives in a manifest entry or a `finished` frame, and `tuple_causes` judges either one
against its own assignment. The first valid tuple of an assignment is committed as its
`completion_pending` and is fixed [``first_tuple_final``]. The **verdict** is committed by the
transition that leaves the committed history of the (run, epoch) at the tuple's final: the one that
commits the tuple, or the one that commits the last event. Neither is written under a hold or the
stop, which the callers see to by writing nothing ordinary of such a run.

`advertised` is the highest buffered seq any accepted manifest listed for a (run, epoch): a final
below it cannot be the whole history [``final_not_below_buffered``].

The functions here only read a ledger transition's view; the writes are the caller's to commit.
`completion_pending` and `verdicts` keep a row of every finished run, so each is looked up by a key
it has: by assignment or by (run, epoch), and for the other through the row of `assignments`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ralphd.dist.controller import facts
from ralphd.dist.controller.ledger import View, Write
from ralphd.dist.protocol import codec, equality, frames, seam

_CONFLICT = "completion_conflict"


def committed_tuple(view: View, assignment: str) -> Mapping[str, Any] | None:
    """The tuple the catalogue committed for an assignment, pending or settled."""
    row = view.one(
        "SELECT tuple_json FROM completion_pending WHERE assignment_id = ?"
        " UNION ALL SELECT v.tuple_json FROM assignments a CROSS JOIN verdicts v"
        " ON v.run_id = a.run_id AND v.epoch = a.epoch AND v.assignment_id = a.assignment_id"
        " WHERE a.assignment_id = ?",
        (assignment, assignment),
    )
    return None if row is None else codec.decode_canonical(row[0].encode("utf-8"))


def has_verdict(view: View, assignment: str) -> bool:
    """Whether the assignment has its verdict."""
    row = view.one(
        "SELECT 1 FROM assignments a CROSS JOIN verdicts v"
        " ON v.run_id = a.run_id AND v.epoch = a.epoch AND v.assignment_id = a.assignment_id"
        " WHERE a.assignment_id = ?",
        (assignment,),
    )
    return row is not None


def committed_final(view: View, run: str, epoch: int) -> int | None:
    """The final of the pending or settled completion of (run, epoch), None when it has none."""
    row = view.one(
        "SELECT p.final_position FROM assignments a CROSS JOIN completion_pending p"
        " ON p.assignment_id = a.assignment_id WHERE a.run_id = ? AND a.epoch = ?"
        " UNION ALL SELECT final_position FROM verdicts WHERE run_id = ? AND epoch = ?",
        (run, epoch, run, epoch),
    )
    return None if row is None else row[0]


def advertised(view: View, run: str, epoch: int) -> int:
    """The highest buffered seq of (run, epoch) an earlier manifest listed, 0 when none did."""
    row = view.one("SELECT seq FROM advertised_seqs WHERE run_id = ? AND epoch = ?", (run, epoch))
    return 0 if row is None else row[0]


def advertise_writes(view: View, run: str, epoch: int, seq: int) -> list[Write]:
    """The write that keeps `seq` as the highest buffered seq listed for (run, epoch), if it is."""
    if seq <= advertised(view, run, epoch):
        return []
    return [
        Write(
            "INSERT INTO advertised_seqs (run_id, epoch, seq) VALUES (?, ?, ?)"
            " ON CONFLICT (run_id, epoch) DO UPDATE SET seq = MAX(seq, excluded.seq)",
            (run, epoch, seq),
        )
    ]


def tuple_causes(
    view: View,
    completion: Mapping[str, Any],
    *,
    assignment: str,
    run: str,
    epoch: int,
    committed: int,
    buffered: int = 0,
) -> list[tuple[str, str]]:
    """The hold causes, each with the check that found it, of a tuple delivered for `assignment` of
    (run, epoch), whose history is committed up to `committed`. `buffered` is the highest buffered
    seq the delivery itself lists, if it lists any."""
    found: list[tuple[str, str]] = []
    # P.9's controller checks: ids and epoch, the form, and no events behind a never-started one
    unproven = (
        (completion["assignment"], completion["epoch"]) != (assignment, epoch)
        or frames.tuple_form_cause(completion) is not None
        or (completion["evidence"] in tuple(frames.NEVER_STARTED_OUTCOME) and committed > 0)
    )
    if unproven and seam.enabled("tuple_validated"):
        found.append((frames.COMPLETION_UNPROVEN, "tuple"))
    if completion["final"] < committed and seam.enabled("tuple_validated"):
        found.append((_CONFLICT, "final_below_committed"))
    highest = max(buffered, advertised(view, run, epoch))
    if completion["final"] < highest and seam.enabled("final_not_below_buffered"):
        found.append((_CONFLICT, "final_below_buffered"))
    first = committed_tuple(view, assignment)
    if first is not None and not equality.same_tuple(completion, first) and seam.enabled("first_tuple_final"):
        found.append((_CONFLICT, "second_tuple"))
    return found


def _verdict(view: View, run: str, epoch: int, assignment: str, completion: Mapping[str, Any]) -> Write:
    row = (
        run,
        epoch,
        assignment,
        completion["outcome"],
        codec.canonical_dumps(completion).decode(),
        completion["final"],
        view.next_generation,
    )
    outcome = completion["outcome"]
    if view.journalled:  # schema 3 keeps the reading of the clock, which the fact says too
        return Write(
            "INSERT OR IGNORE INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position,"
            " committed_generation, clock) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (*row, view.now),
            fact=facts.verdict(run, epoch, outcome, None, view.now, completion),
        )
    return Write(
        "INSERT OR IGNORE INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position,"
        " committed_generation) VALUES (?, ?, ?, ?, ?, ?, ?)",
        row,
        fact=facts.verdict(run, epoch, outcome, None, None, completion),
    )


def commit_writes(
    view: View, completion: Mapping[str, Any], *, assignment: str, run: str, epoch: int, position: int
) -> list[Write]:
    """The writes of a tuple that found no cause: its `completion_pending`, and with it the verdict
    when the history, committed up to `position`, is whole. An assignment that has a tuple keeps it."""
    if committed_tuple(view, assignment) is not None:
        return []
    evidence = completion["evidence"]
    writes = [
        Write(
            "INSERT OR IGNORE INTO completion_pending (assignment_id, run_id, epoch, outcome, evidence,"
            " final_position, tuple_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                assignment,
                run,
                epoch,
                completion["outcome"],
                evidence if isinstance(evidence, str) else None,
                completion["final"],
                codec.canonical_dumps(completion).decode(),
            ),
        )
    ]
    if position == completion["final"]:
        writes.append(_verdict(view, run, epoch, assignment, completion))
    return writes


def reached_writes(view: View, run: str, epoch: int, position: int) -> list[Write]:
    """The verdict that falls due as the committed history of (run, epoch) reaches `position`."""
    row = view.one(
        "SELECT p.assignment_id, p.tuple_json FROM assignments a CROSS JOIN completion_pending p"
        " ON p.assignment_id = a.assignment_id WHERE a.run_id = ? AND a.epoch = ? AND p.final_position = ?",
        (run, epoch, position),
    )
    if row is None:
        return []
    return [_verdict(view, run, epoch, row[0], codec.decode_canonical(row[1].encode("utf-8")))]
