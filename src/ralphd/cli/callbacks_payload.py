"""The JSON of one call: what a callback's command reads on stdin.

One line:

    {"id": "call-…", "time": "…", "events": [...], "folded": [...]}

**Order:** each run's events stay in the order of its record, and the runs are
merged: next comes the run whose first remaining event has the earliest time,
then by state directory and run id.

**The id** is a SHA-256 over the ids of all the events the call covers, sorted
as text and before any folding, so a retry that covers the same events has the
same id.

**Size.** A backlog is never split over several calls. While the line is larger
than `CALL_BYTES`, events are folded: first those that are neither
`input_needed` nor `run_ended`, in the order above, then those two. A folded
group is one entry of `folded` per run and type. Groups are never dropped, so a
call that holds only groups may be larger than the limit.
"""

from __future__ import annotations

import hashlib
import heapq
import json
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from .callbacks_reader import Wakeup, event_object, state_dir_field
from .callbacks_store import Run

CALL_BYTES = 64 * 1024
_FOLDED_LAST = ("input_needed", "run_ended")


def call_id(event_ids: Iterable[str]) -> str:
    covered = "\n".join(sorted(event_ids)).encode()
    return f"call-{hashlib.sha256(covered).hexdigest()[:24]}"


def merged(runs: Mapping[Run, Sequence[Wakeup]]) -> list[tuple[Run, Wakeup]]:
    """The events of all runs in the order of a call."""
    def head(run: Run, at: int) -> tuple[str, str, str, int, Run]:
        # the times have one form, so they sort as text
        return runs[run][at].time, run.state_dir, run.run_id, at, run

    heads = [head(run, 0) for run, events in runs.items() if events]
    heapq.heapify(heads)
    ordered = []
    while heads:
        *_, at, run = heapq.heappop(heads)
        ordered.append((run, runs[run][at]))
        if at + 1 < len(runs[run]):
            heapq.heappush(heads, head(run, at + 1))
    return ordered


def build_call(runs: Mapping[Run, Sequence[Wakeup]], *, now: datetime,
               limit: int = CALL_BYTES) -> tuple[str, str]:
    """`(id, line)` of the call that covers these events."""
    ordered = merged(runs)
    head = {"id": call_id(wakeup.id for _, wakeup in ordered),
            "time": now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
    events = [event_object(run, wakeup) for run, wakeup in ordered]
    kept, folded = _fold(ordered, events, head, limit)
    document: dict[str, Any] = {**head, "events": kept}
    if folded:
        document["folded"] = folded
    return head["id"], json.dumps(document) + "\n"


def _fold(ordered: list[tuple[Run, Wakeup]], events: list[dict], head: dict,
          limit: int) -> tuple[list[dict], list[dict]]:
    """The events that stay and the groups of those folded. The size of the
    line is kept up to date piece by piece: serialising a long backlog again
    after every event would take far too long."""
    sizes = [len(json.dumps(event)) for event in events]  # ASCII: 1 per byte
    size = (len(json.dumps({**head, "events": []})) + len("\n") + sum(sizes)
            + len(", ") * max(len(sizes) - 1, 0))
    order = sorted(range(len(events)),
                   key=lambda i: ordered[i][1].type in _FOLDED_LAST)  # stable
    groups: dict[tuple[Run, str], dict[str, Any]] = {}
    gone: set[int] = set()
    for index in order:
        if size <= limit:
            break
        run, wakeup = ordered[index]
        size -= sizes[index] + (len(", ") if len(events) - len(gone) > 1 else 0)
        gone.add(index)
        group = groups.get((run, wakeup.type))
        if group is None:
            size += len(", ") if groups else len(', "folded": []')
            group = groups[run, wakeup.type] = {
                "run": run.run_id, "type": wakeup.type, "count": 0,
                "firstId": wakeup.id, "lastId": wakeup.id}
            state_dir = state_dir_field(run)
            if state_dir is not None:
                group["stateDir"] = state_dir
        else:
            size -= len(json.dumps(group))
        group["count"] += 1
        group["lastId"] = wakeup.id
        size += len(json.dumps(group))
    kept = [event for index, event in enumerate(events) if index not in gone]
    return kept, list(groups.values())
