"""The compatibility table (PRD P.8): one case per row, the first matching row deciding."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from ralphd.dist.controller.compat import Judged, Standing, judge
from ralphd.dist.protocol import seam
from ralphd.dist.protocol.causes import HOLD_CAUSES

EPOCH = 2
NOTHING = Standing(later_epoch=False, verdict=False, completion_pending=False, completion=None, history=False)


def completion(outcome: str = "succeeded", evidence: str = "child", final: int = 3) -> dict[str, Any]:
    return {"assignment": "a-1", "epoch": EPOCH, "outcome": outcome, "evidence": evidence, "final": final}


def entry(record: str, launcher: str, lock: str = "free", *, holder_epoch: int = EPOCH, **more: Any) -> dict[str, Any]:
    """An assignment entry as `judge` reads it; an `exited` reading agrees with `completion()`."""
    exited = launcher == "exited"
    identified = lock in ("own", "other", "other_root")
    complete = {"finished": completion(), "never_started": completion("aborted", "cancelled", 0)}
    return {
        "epoch": EPOCH,
        "state": record,
        "completion": more.get("completion", complete.get(record)),
        "launcher": {
            "state": launcher,
            "outcome": more.get("outcome", "succeeded" if exited else None),
            "evidence": more.get("evidence", "child" if exited else None),
            "mark": more.get("mark", {"count": 3, "length": 30, "chain": "c"} if exited else None),
        },
        "lock": {
            "reading": lock,
            "holder": {"assignment": "a-2", "epoch": holder_epoch} if identified else None,
        },
    }


ROWS = {
    1: (entry("live", "ambiguous", "own"), NOTHING, "launch_ambiguous"),
    2: (entry("live", "live", "own"), replace(NOTHING, later_epoch=True, verdict=True), "stale_epoch_live"),
    3: (entry("live", "live", "own"), replace(NOTHING, verdict=True, completion_pending=True), "live_after_verdict"),
    4: (entry("live", "exited"), replace(NOTHING, completion_pending=True), "completion_conflict"),
    5: (entry("finished", "exited"), replace(NOTHING, completion=completion(final=4)), "completion_conflict"),
    6: (entry("pending", "none"), NOTHING, None),
    7: (entry("pending", "live", "own"), NOTHING, None),
    8: (entry("pending", "exited"), NOTHING, None),
    9: (entry("live", "live", "own"), NOTHING, None),
    10: (entry("live", "exited"), NOTHING, None),
    11: (entry("live", "cancelled"), NOTHING, "execution_mismatch"),
    12: (entry("finished", "exited"), replace(NOTHING, verdict=True, completion=completion()), None),
    13: (entry("never_started", "cancelled"), NOTHING, None),
    14: (entry("finished", "exited", "own"), NOTHING, "execution_mismatch"),
}


@pytest.mark.parametrize("row", sorted(ROWS))
def test_each_row_decides_its_own_case(row: int) -> None:
    one, standing, cause = ROWS[row]
    assert judge(one, standing) == Judged(row, cause)
    assert cause is None or cause in HOLD_CAUSES


def test_an_unreadable_launcher_state_is_ambiguous_before_anything_else() -> None:
    everything = Standing(True, True, True, completion(final=9), True)
    for record in ("pending", "live", "finished", "never_started"):
        assert judge(entry(record, "unreadable", "own"), everything) == Judged(1, "launch_ambiguous")


@pytest.mark.parametrize("record", ("finished", "never_started"))
def test_a_completed_record_with_its_own_engine_live_is_still_running(record: str) -> None:
    one = entry(record, "live", "own")
    assert judge(one, replace(NOTHING, later_epoch=True)) == Judged(2, "stale_epoch_live")
    assert judge(one, replace(NOTHING, verdict=True)) == Judged(3, "live_after_verdict")
    # not on another's engine, which does not make the record running
    assert judge(entry(record, "live", "unidentified"), replace(NOTHING, later_epoch=True)) == Judged(
        14, "execution_mismatch"
    )


def test_an_equal_committed_tuple_is_ordinary_and_every_field_counts() -> None:
    one = entry("finished", "exited")
    assert judge(one, replace(NOTHING, completion=completion())).cause is None
    for other in (completion("failed"), completion(evidence="record"), {**completion(), "epoch": 1}):
        assert judge(one, replace(NOTHING, completion=other)) == Judged(5, "completion_conflict")
    deep: Any = []
    for _ in range(5000):
        deep = [deep]
    nested = entry("finished", "exited", completion={**completion(), "evidence": deep})
    assert judge(nested, replace(NOTHING, completion=completion())) == Judged(5, "completion_conflict")


@pytest.mark.parametrize("record", ("pending", "live"))
@pytest.mark.parametrize("launcher", ("none", "starting", "live", "exited", "cancelled", "refused"))
@pytest.mark.parametrize("lock", ("free", "own", "other_root", "unidentified"))
def test_a_running_record_is_ordinary_in_the_listed_combinations_only(record: str, launcher: str, lock: str) -> None:
    listed = {
        "pending": {("none", "free"), ("none", "own"), ("starting", "free"), ("starting", "own"), ("live", "own"),
                    ("exited", "free"), ("cancelled", "free"), ("refused", "free")},
        "live": {("live", "own"), ("exited", "free")},
    }[record]
    judged = judge(entry(record, launcher, lock), NOTHING)
    assert (judged.cause is None) == ((launcher, lock) in listed)


@pytest.mark.parametrize(
    ("record", "launcher"),
    [("pending", "none"), ("pending", "exited"), ("live", "exited"), ("finished", "exited"), ("never_started", "refused")],
)
def test_a_later_epochs_engine_on_the_lock_reads_as_free(record: str, launcher: str) -> None:
    more = {"completion": completion("failed", "refused", 0)} if record == "never_started" else {}
    later = entry(record, launcher, "other", holder_epoch=EPOCH + 1, **more)
    assert judge(later, NOTHING) == judge(entry(record, launcher, "free", **more), NOTHING)
    assert judge(later, NOTHING).cause is None
    held = Judged(14, "execution_mismatch")
    for holder_epoch in (EPOCH - 1, EPOCH):
        assert judge(entry(record, launcher, "other", holder_epoch=holder_epoch, **more), NOTHING) == held
    assert judge(entry(record, launcher, "other_root", holder_epoch=EPOCH + 1, **more), NOTHING) == held
    with seam.disabled("lock_read_by_holder"):
        assert judge(later, NOTHING) == held


@pytest.mark.parametrize("launcher", ("none", "starting", "cancelled", "refused"))
def test_a_state_behind_committed_history_is_unlisted(launcher: str) -> None:
    one = entry("pending", launcher)
    assert judge(one, NOTHING).cause is None
    history = replace(NOTHING, history=True)
    assert judge(one, history) == Judged(14, "execution_mismatch")
    with seam.disabled("unlisted_pair_holds"):
        assert judge(one, history) == Judged(14)


def test_committed_history_does_not_put_an_engine_that_ran_behind() -> None:
    history = replace(NOTHING, history=True)
    for record, launcher, lock in (("pending", "live", "own"), ("pending", "exited", "free"), ("live", "exited", "free")):
        assert judge(entry(record, launcher, lock), history).cause is None


@pytest.mark.parametrize(
    "disagreement",
    [
        {"outcome": "failed"},
        {"evidence": "record"},
        {"evidence": None},
        {"outcome": ["succeeded"]},
        {"mark": {"count": 4, "length": 40, "chain": "c"}},
        {"mark": "3"},
        {"completion": completion("aborted", "cancelled", 0)},
    ],
)
def test_a_finished_tuple_that_disagrees_with_the_launcher_is_unproven(disagreement: dict[str, Any]) -> None:
    assert judge(entry("finished", "exited", **disagreement), NOTHING) == Judged(12, "completion_unproven")


def test_without_a_final_mark_the_final_is_not_compared() -> None:
    assert judge(entry("finished", "exited", mark=None), NOTHING) == Judged(12)


@pytest.mark.parametrize(
    ("launcher", "tuple_"),
    [
        ("cancelled", completion("failed", "refused", 0)),
        ("refused", completion("aborted", "cancelled", 0)),
        ("cancelled", completion("failed", "cancelled", 0)),
        ("refused", completion("failed", "refused", 1)),
    ],
)
def test_a_flipped_never_started_pair_is_unproven(launcher: str, tuple_: dict[str, Any]) -> None:
    one = entry("never_started", launcher, completion=tuple_)
    assert judge(one, NOTHING) == Judged(13, "completion_unproven")


@pytest.mark.parametrize(
    ("guard", "row", "then"),
    [
        ("live_vs_completion_pending", 4, Judged(10)),
        ("first_tuple_final", 5, Judged(12)),
        ("readopt_pending_live", 7, Judged(14, "execution_mismatch")),
        ("live_vs_never_started", 11, Judged(11)),
        ("unlisted_pair_holds", 14, Judged(14)),
    ],
)
def test_a_disabled_guard_changes_only_its_own_row(guard: str, row: int, then: Judged) -> None:
    one, standing, _ = ROWS[row]
    with seam.disabled(guard):
        assert judge(one, standing) == then
        for other, (entry_, standing_, cause) in ROWS.items():
            if other != row:
                assert judge(entry_, standing_) == Judged(other, cause)
