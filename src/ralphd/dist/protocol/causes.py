"""The hold and stop causes (P.13, D.3): the names a catalogue may record, and nothing else.

A **stop** is one committed catalogue-wide row recording every applicable cause; a **hold** is one
committed row per run and cause. A row whose cause is not named here is not a cause: the start
consistency check (``ralphd.dist.store.consistency``) refuses such a catalogue.
"""

from __future__ import annotations

STOP_CAUSES: tuple[str, ...] = (
    "gen_ahead",
    "unknown_assignment",
    "watermark_ahead",
    "unknown_binding",
    "catalogue_mismatch",
)

HOLD_CAUSES: tuple[str, ...] = (
    "unknown_run",
    "conflicting_copy",
    "unexplained_lock",
    "execution_mismatch",
    "holder_record_missing",
    "history_conflict",
    "completion_conflict",
    "completion_unproven",
    "live_after_verdict",
    "stale_epoch_live",
    "launch_ambiguous",
    "history_unavailable",
    "command_unproven",
    "command_conflict",
)
