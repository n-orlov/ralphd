"""Frame classification (P.3): one order for every frame but a hello, the first match winning.

:func:`classify` judges one message against the live catalogue inside a ledger transition, in the
order of :data:`CLASSES`:

1. ``framing``: not text, or no decodable link id and attempt. The link ends.
2. ``stale``: a frame of a superseded link. Dropped, its contents unread.
3. ``stop``: the stop stands. Judged for evidence only (a further stop cause joins the stop, a
   per-run cause is recorded), then disposed [``stop_admission``].
4. ``codec``: the codec or the schema refuses it. The link ends.
5. ``stop_evidence``: it proves a stop cause. The stop commits, and nothing else.
6. ``contradiction``: it proves a hold cause. The holds commit.
7. ``duplicate``: an exact duplicate, acknowledged, nothing changes.
8. ``held``: its run is held. Disposed [``hold_admission``]; its evidence was still judged in 5
   and 6 [``held_evidence_still_judged``].
9. ``ordinary``: it applies.

The evidence behind classes 5-7 is judged by the :class:`Judges` the caller hands in.
:func:`receive` runs the classification as one transition, adds what an ordinary frame writes to it
and records the decision once it has committed.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from ralphd.dist.controller.ledger import Decision, Ledger, View, Write
from ralphd.dist.controller.stop_holds import HoldCause, StopCause, held_causes, hold_writes, stop_causes, stop_writes
from ralphd.dist.protocol import codec, frames, seam

CLASSES: tuple[str, ...] = (
    "framing",
    "stale",
    "stop",
    "codec",
    "stop_evidence",
    "contradiction",
    "duplicate",
    "held",
    "ordinary",
)
_ENDS_LINK = frozenset({"framing", "codec"})
_APPLIED = frozenset({"duplicate", "ordinary"})


@dataclass(frozen=True)
class Classified:
    """The decision on one message: its class, and what could be read of it before the class matched."""

    kind: str  # one of CLASSES
    link: int | None = None
    attempt: int | None = None
    frame: frames.Frame | None = None  # None when the class matched before the frame was decoded
    # of the commit that recorded the decision, set by `receive`
    generation: int = field(default=0, compare=False)

    @property
    def ends_link(self) -> bool:
        return self.kind in _ENDS_LINK

    @property
    def disposition(self) -> str | None:
        """What a link ack says of a numbered frame; None when the frame gets no ack at all."""
        if self.kind in _ENDS_LINK or self.kind == "stale":
            return None
        return "applied" if self.kind in _APPLIED else "refused"


@dataclass(frozen=True)
class Judges:
    """What judges a decoded frame's evidence against the catalogue; each only reads."""

    stop_evidence: Callable[[View, frames.Frame], Sequence[StopCause]]  # P.7 steps 2 and 4
    contradictions: Callable[[View, frames.Frame], Sequence[HoldCause]]  # P.4, P.8-P.12
    duplicate: Callable[[View, frames.Frame], bool]  # true only when nothing is left to do


def frame_runs(view: View, frame: frames.Frame) -> tuple[str, ...]:
    """The runs a frame is about: the one it names and the one its assignment belongs to."""
    fields = frame.fields
    runs = [fields["run"]] if "run" in fields else []
    assignment = fields["tuple"]["assignment"] if "tuple" in fields else fields.get("assignment")
    if assignment is not None:
        row = view.one("SELECT run_id FROM assignments WHERE assignment_id = ?", (assignment,))
        if row is not None:
            runs.append(row[0])
    return tuple(dict.fromkeys(runs))


def classify(
    view: View,
    message: str | bytes,
    *,
    is_current: Callable[[View, int, int], bool],
    judges: Judges,
) -> tuple[Classified, list[Write]]:
    """The class of one message and the stop and hold writes its evidence calls for.

    `message` is what the link delivered, bytes when it was not a text frame. `is_current` says
    whether (link id, attempt) is its node's link now.
    """
    if not isinstance(message, str):
        return Classified("framing"), []
    try:
        link, attempt = frames.peek_envelope(message)
    except codec.CodecError:
        return Classified("framing"), []

    def decided(kind: str, frame: frames.Frame | None = None) -> Classified:
        return Classified(kind, link, attempt, frame)

    if not is_current(view, link, attempt):
        return decided("stale"), []
    if stop_causes(view) and seam.enabled("stop_admission"):
        frame = _decode(message)
        if frame is None:
            return decided("stop"), []  # nothing in it can be judged
        writes = stop_writes(view, judges.stop_evidence(view, frame))
        holds, _ = hold_writes(view, judges.contradictions(view, frame), frame_runs(view, frame))
        return decided("stop", frame), writes + holds
    frame = _decode(message)
    if frame is None:
        return decided("codec"), []

    runs = frame_runs(view, frame)
    held = any(held_causes(view, run) for run in runs)
    judged = not held or seam.enabled("held_evidence_still_judged")
    causes: Sequence[HoldCause] = ()
    writes = []
    if judged:
        found = judges.stop_evidence(view, frame)
        if found:
            return decided("stop_evidence", frame), stop_writes(view, found)
        causes = judges.contradictions(view, frame)
        writes = stop_writes(view, ())
        holds, held_after = hold_writes(view, causes, runs)
        writes += holds
        held = any(run in held_after for run in runs)
    if causes:
        return decided("contradiction", frame), writes
    if judges.duplicate(view, frame):
        return decided("duplicate", frame), writes
    if held and seam.enabled("hold_admission"):
        return decided("held", frame), writes
    return decided("ordinary", frame), writes


def _decode(message: str) -> frames.Frame | None:
    """A worker's frame through the codec and its schema, or None when either refuses it."""
    try:
        return frames.decode_frame(message, sender=frames.WORKER)
    except (codec.CodecError, frames.FrameRefusal):
        return None


def receive(
    ledger: Ledger,
    message: str | bytes,
    *,
    is_current: Callable[[View, int, int], bool],
    judges: Judges,
    ordinary: Callable[[View, frames.Frame], Decision],
    record: Callable[[Classified], None],
) -> tuple[Classified, tuple[Any, ...]]:
    """Classify one message and commit, in one transition, all it calls for.

    `ordinary` is run for an ordinary frame only and its effects are returned once committed.
    `record` is told every decision, after its commit.
    """
    decisions: list[Classified] = []

    def decide(view: View) -> Decision:
        classified, writes = classify(view, message, is_current=is_current, judges=judges)
        decisions.append(classified)
        if classified.kind != "ordinary":
            return Decision(writes)
        applied = ordinary(view, classified.frame)
        return replace(applied, writes=[*writes, *applied.writes])  # its facts and second change too

    committed = ledger.transition(decide)
    classified = replace(decisions[0], generation=committed.generation)
    record(classified)
    return classified, committed.effects
