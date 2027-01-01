"""The stop and hold rows (P.13): the catalogue's record of what was proved doubtful.

The **stop** is one row naming every cause found, with each cause's first evidence; it stands for the
catalogue's life [``stop_terminal``]. A **hold** is one row per run and cause, with its first
evidence, and is never cleared [``holds_never_lift``]. Both only ever grow: judging further evidence
adds causes to what is committed and takes none away. Either row keeps the generation of the commit
that first wrote it, so what came after it can be told from what came before.

The functions here only read a ledger transition's view and return the writes to make.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from ralphd.dist.controller import facts
from ralphd.dist.controller.ledger import View, Write
from ralphd.dist.protocol import codec, seam
from ralphd.dist.protocol.causes import HOLD_CAUSES, STOP_CAUSES


@dataclass(frozen=True)
class StopCause:
    """One piece of evidence for one stop cause."""

    cause: str
    evidence: Any

    def __post_init__(self) -> None:
        if self.cause not in STOP_CAUSES:
            raise ValueError(f"not a stop cause: {self.cause!r}")


@dataclass(frozen=True)
class HoldCause:
    """One piece of evidence for one hold cause of `run`, reported by `installation` if any."""

    run: str
    cause: str
    evidence: Any
    installation: str | None = None

    def __post_init__(self) -> None:
        if self.cause not in HOLD_CAUSES:
            raise ValueError(f"not a hold cause: {self.cause!r}")


def stop_causes(view: View) -> tuple[str, ...]:
    """The causes of the committed stop; empty when there is none."""
    row = view.one("SELECT cause FROM stop WHERE id = 1")
    return () if row is None else tuple(row[0].split(","))


def held_causes(view: View, run: str) -> tuple[str, ...]:
    return tuple(cause for (cause,) in view.rows("SELECT cause FROM holds WHERE run_id = ? ORDER BY cause", (run,)))


def stop_writes(view: View, found: Sequence[StopCause]) -> list[Write]:
    """The writes that record the evidence `found` in the one stop row, committed or new."""
    first: dict[str, Any] = {}
    for one in found:
        first.setdefault(one.cause, one.evidence)
    row = view.one("SELECT cause, evidence FROM stop WHERE id = 1")
    if row is None:
        if not first:
            return []
        cause, evidence = _stop_row(first)
        return [
            Write(
                "INSERT INTO stop (id, cause, evidence, generation) VALUES (1, ?, ?, ?)",
                (cause, evidence, view.next_generation),
            )
        ]
    standing = row[0].split(",")
    recorded = codec.decode(row[1])
    if seam.enabled("stop_terminal"):
        merged = {**first, **{cause: recorded.get(cause) for cause in standing}}
    else:
        merged = first  # disabled, the latest judgement replaces what stood
    if set(merged) == set(standing):
        return []
    if not merged:
        return [Write("DELETE FROM stop WHERE id = 1")]
    return [Write("UPDATE stop SET cause = ?, evidence = ? WHERE id = 1", _stop_row(merged))]


def _stop_row(evidence: dict[str, Any]) -> tuple[str, str]:
    causes = [cause for cause in STOP_CAUSES if cause in evidence]
    return ",".join(causes), codec.canonical_dumps({cause: evidence[cause] for cause in causes}).decode()


def hold_writes(view: View, found: Sequence[HoldCause], judged: Sequence[str] = ()) -> tuple[list[Write], frozenset[str]]:
    """The writes that record the holds `found`, and the runs held once they are committed.

    `judged` are the runs whose evidence this judgement covered, whether or not it found anything.
    """
    runs = dict.fromkeys([*judged, *(one.run for one in found)])
    standing = {(run, cause) for run in runs for cause in held_causes(view, run)}
    writes: list[Write] = []
    added: set[tuple[str, str]] = set()
    for one in found:
        key = (one.run, one.cause)
        if key in standing or key in added:
            continue
        added.add(key)
        # a hold of a run the catalogue has never seen names it first, with no owner and no node
        writes.append(
            Write("INSERT OR IGNORE INTO runs (run_id, created_generation) VALUES (?, ?)", (one.run, view.next_generation))
        )
        evidence = codec.canonical_dumps(one.evidence).decode()
        epochs = [epoch for (epoch,) in view.rows(
            "SELECT epoch FROM assignments WHERE run_id = ? ORDER BY epoch", (one.run,)
        )]
        writes.append(
            Write(
                "INSERT INTO holds (run_id, cause, installation, evidence, generation) VALUES (?, ?, ?, ?, ?)",
                (one.run, one.cause, one.installation, evidence, view.next_generation),
                fact=facts.hold(one.run, one.cause, one.installation, evidence, epochs),
            )
        )
    if standing and not seam.enabled("holds_never_lift"):
        # disabled, a judged run keeps only the causes this judgement found again
        again = {(one.run, one.cause) for one in found}
        lifted = {key for key in standing if key[0] in judged and key not in again}
        writes.extend(
            Write("DELETE FROM holds WHERE run_id = ? AND cause = ?", key, fact=facts.hold_end(*key))
            for key in sorted(lifted)
        )
        standing -= lifted
    return writes, frozenset(run for run, _ in standing | added)
