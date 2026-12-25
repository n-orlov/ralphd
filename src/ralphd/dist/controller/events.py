"""The controller's commit of engine events (PRD P.10).

The committed history of a (run, epoch) is its events 1 to the cursor, with no gap. An event equal to
the committed one at its position changes nothing. One with other content at a committed position, or
one past the next position, a gap [``seq_gap_is_contradiction``], contradicts the history: the run is
held ``history_conflict`` and nothing of the frame commits, as is one at the next position above the
final of the (run, epoch)'s pending or settled completion [``nothing_above_final``]. Any other event is
the next of the history.

The functions here only read a ledger transition's view; the writes are the caller's to commit.
"""

from __future__ import annotations

import hashlib
from typing import Any

from ralphd.dist.controller import completion
from ralphd.dist.controller.ledger import View, Write
from ralphd.dist.protocol import codec, equality, frames, seam


def committed_position(view: View, run: str, epoch: int) -> int:
    """The position of the last committed event of (run, epoch), 0 when it has none."""
    row = view.one("SELECT cursor FROM event_cursors WHERE run_id = ? AND epoch = ?", (run, epoch))
    return 0 if row is None else row[0]


def _committed(view: View, run: str, epoch: int, seq: int) -> str | None:
    row = view.one("SELECT content FROM events WHERE run_id = ? AND epoch = ? AND seq = ?", (run, epoch, seq))
    return None if row is None else row[0]


def contradiction(view: View, frame: frames.Frame) -> dict[str, Any] | None:
    """What shows that an `events` frame contradicts the committed history: its first event that does,
    judged in the frame's order. None when each one is committed already or is the next."""
    run, epoch = frame["run"], frame["epoch"]
    position = committed_position(view, run, epoch)
    final = completion.committed_final(view, run, epoch)
    fresh: dict[int, str] = {}  # the frame's own next events, by seq
    for event in frame["events"]:
        seq, content = event["seq"], codec.canonical_dumps(event["content"])
        known = fresh.get(seq) or _committed(view, run, epoch, seq)
        if known is None:
            # a gap is judged first: only the next position is judged against the final
            if seq > position + 1 and seam.enabled("seq_gap_is_contradiction"):
                check = "gap"
            elif seq == position + 1 and final is not None and seq > final and seam.enabled("nothing_above_final"):
                check = "above_final"
            else:
                position, fresh[seq] = max(position, seq), content.decode()
                continue
        elif equality.same_event(known, event["content"]):
            continue
        else:
            check = "other_content"
        return {"check": check, "seq": seq, "sha256": hashlib.sha256(content).hexdigest()}
    return None


def repeats(view: View, frame: frames.Frame) -> bool:
    """Whether every event of an `events` frame is committed already, as it says."""
    for event in frame["events"]:
        known = _committed(view, frame["run"], frame["epoch"], event["seq"])
        if known is None or not equality.same_event(known, event["content"]):
            return False
    return True


def commit_writes(view: View, frame: frames.Frame) -> list[Write]:
    """The writes that add an `events` frame's new events to the history and move its cursor, and of
    the verdict that falls due when it reaches the final of a pending completion."""
    run, epoch = frame["run"], frame["epoch"]
    position = committed_position(view, run, epoch)
    writes: list[Write] = []
    for event in frame["events"]:
        if event["seq"] <= position:
            continue
        position = event["seq"]
        writes.append(
            Write(
                "INSERT INTO events (run_id, epoch, seq, content) VALUES (?, ?, ?, ?)",
                (run, epoch, position, codec.canonical_dumps(event["content"]).decode()),
            )
        )
    if writes:
        writes.append(
            Write(
                "INSERT INTO event_cursors (run_id, epoch, cursor) VALUES (?, ?, ?)"
                " ON CONFLICT (run_id, epoch) DO UPDATE SET cursor = excluded.cursor",
                (run, epoch, position),
            )
        )
        writes += completion.reached_writes(view, run, epoch, position)
    return writes
