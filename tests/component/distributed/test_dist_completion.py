"""The controller's commit of a completion and its verdict (PRD P.9).

The real worker reports an engine that exited (``tests.component.distributed.test_dist_links.Wire``);
where a `finished` frame the worker never sends is needed, it is its own altered on the way.
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec
from ralphd.testing.distfake import manifests
from tests.component.distributed.test_dist_links import Wire, changed, decoded, wire
from tests.component.distributed.test_dist_refusal_matrix_holds import (
    HOLDS,
    PENDING,
    VERDICTS,
    admit,
    completed,
    redigested,
)

pytestmark = pytest.mark.component

SUCCEEDED = [("run-1", "succeeded", 3)]


async def test_the_verdict_waits_for_the_history_to_reach_the_final(wire) -> None:
    events, finished = await completed(wire)
    admit(wire, await wire.hello())  # the tuple arrives, none of its events has

    assert wire.rows(PENDING) == SUCCEEDED and wire.rows(VERDICTS) == []

    await wire.connect()
    wire.collect()
    for message in wire.take_down():
        await wire.give_down(message)
    seen = []
    for message in wire.take_up():
        assert wire.give_up(message)
        if decoded(message)["type"] == "events":
            seen.append((wire.committed(), wire.rows(VERDICTS)))

    assert seen == [([1], []), ([1, 2], []), ([1, 2, 3], SUCCEEDED)]
    [(outcome, tup, final, generation)] = wire.rows(
        "SELECT outcome, tuple_json, final_position, committed_generation FROM verdicts"
    )
    assert (outcome, codec.decode(tup), final) == ("succeeded", decoded(finished)["tuple"], 3)
    assert wire.rows(HOLDS) == []


async def test_the_tuple_that_finds_its_history_whole_settles_at_once_and_stays(wire) -> None:
    events, finished = await completed(wire)
    for frame in events:
        assert wire.give_up(frame)
    assert wire.rows(PENDING) == [] and wire.rows(VERDICTS) == []

    assert wire.give_up(finished)

    assert wire.rows(PENDING) == SUCCEEDED and wire.rows(VERDICTS) == SUCCEEDED
    verdict = wire.rows("SELECT * FROM verdicts")

    await wire.connect()  # reported again, in the hello and in a `finished` frame
    await wire.pump()

    assert wire.rows("SELECT * FROM verdicts") == verdict
    assert wire.rows(PENDING) == SUCCEEDED and wire.rows(HOLDS) == []


@pytest.mark.parametrize("barred", ["hold", "stop"])
async def test_no_verdict_commits_under_a_hold_or_the_stop(wire, barred: str) -> None:
    events, _ = await completed(wire)
    admit(wire, await wire.hello())
    await wire.connect()
    getattr(wire.controlling, barred)(*(["run-1"] if barred == "hold" else []))

    await wire.pump()

    assert wire.rows(PENDING) == SUCCEEDED
    assert wire.committed() == [] and wire.rows(VERDICTS) == []


def forged(finished: str, *, run: str = "run-1", **changes) -> str:
    return changed(finished, run=run, tuple={**decoded(finished)["tuple"], **changes})


# (the frame, the history committed before it) -> what it holds
UNPROVEN = {
    "null_evidence": (lambda finished: forged(finished, evidence=None), 0),
    "an_outcome_of_no_exit": (lambda finished: forged(finished, outcome="cancelled"), 0),
    "another_runs_name": (lambda finished: forged(finished, run="run-9"), 0),
    "never_started_beside_events": (
        lambda finished: forged(finished, evidence="refused", outcome="failed", final=0), 3
    ),
}


@pytest.mark.parametrize("name", UNPROVEN)
async def test_a_finished_frame_that_proves_nothing_commits_no_tuple(wire: Wire, name: str) -> None:
    make, history = UNPROVEN[name]
    events, finished = await completed(wire)
    if history:
        for frame in events:
            assert wire.give_up(frame)
        message = make(finished)
    else:
        message = changed(make(finished), number=decoded(events[0])["number"])

    assert wire.give_up(message)

    assert ("run-1", "completion_unproven") in wire.rows(HOLDS)
    assert wire.rows(PENDING) == [] and wire.rows(VERDICTS) == []


@pytest.mark.parametrize("tuples", ["equal", "conflicting"])
@pytest.mark.parametrize("delivery", ["finished_frame", "manifest_entry"])
@pytest.mark.parametrize("first", ["pending", "settled"])
async def test_tuple_launcher_disagreement_holds(wire, first: str, delivery: str, tuples: str) -> None:
    """A tuple delivered again, the committed one or another, against a launcher read that says
    something else: held before it is taken for a duplicate, and beside the conflict."""
    await completed(wire)
    admit(wire, await wire.hello())  # the first tuple, none of its events yet: pending
    await wire.connect()
    wire.collect()
    for message in wire.take_down():
        await wire.give_down(message)
    *events, finished = wire.take_up()
    if first == "settled":
        for message in events:
            assert wire.give_up(message)
    verdicts = SUCCEEDED if first == "settled" else []
    assert (wire.rows(PENDING), wire.rows(VERDICTS), wire.rows(HOLDS)) == (SUCCEEDED, verdicts, [])

    fields = decoded(finished)
    # a conflicting tuple against the true read, or the committed one against a read of another outcome
    tup = {"outcome": "failed"} if tuples == "conflicting" else {}
    read = manifests.launcher("exited", outcome="succeeded", evidence="record", mark=fields["launcher"]["mark"])
    if tuples == "equal":
        read["outcome"] = "failed"

    if delivery == "finished_frame":
        number = fields["number"] if first == "settled" else decoded(events[0])["number"]
        forged = changed(finished, tuple={**fields["tuple"], **tup}, launcher=read, number=number)
        assert wire.give_up(forged)
    else:

        def alter(entry: dict) -> None:
            entry["completion"].update(tup)
            entry["launcher"] = read

        admit(wire, redigested(await wire.hello(), alter))

    causes = ["completion_conflict"] if tuples == "conflicting" else []
    assert sorted(wire.rows(HOLDS)) == [("run-1", cause) for cause in [*causes, "completion_unproven"]]
    assert (wire.rows(PENDING), wire.rows(VERDICTS)) == (SUCCEEDED, verdicts)
