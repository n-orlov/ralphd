"""J5 over the rows a delivery names says what it says over the whole catalogue (PRD F).

The watch over every distributed component test (`Judging` of this directory's conftest) reads, of the events
and the bindings, only the rows that judge the delivery at hand (`Causes.named`), so that its cost does not
grow with a run's history. Here each frame is judged both ways beside a controller that commits nothing for
it, so that every cause it requires is named.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec, frames
from ralphd.testing.distfake.manifests import hello
from ralphd.testing.distfake.observer import Durable, Named
from tests.component.distributed.test_dist_refusal_matrix_mixed import world  # noqa: F401  (fixture)
from tests.component.distributed.test_distfake_causes import (  # noqa: F401  (judged: fixture)
    CONTROLLER,
    FRAMES,
    Judged,
    events,
    finished,
    judged,
    result,
)

pytestmark = pytest.mark.component

LONG = events(*((seq, seq) for seq in range(1, 9)))
GAP = "J5: history_conflict of run run-1 was required and is not committed"

# name -> (the frames in order, each with the number its link gives it, what the last one alone requires)
LATER: dict[str, tuple[list[tuple[str, int, dict[str, Any]]], list[str]]] = {
    "other_content_far_back": ([("events", 1, LONG), ("events", 2, events((2, 9)))], [GAP]),
    "the_same_content_far_back": ([("events", 1, LONG), ("events", 2, events((2, 2), (3, 3)))], []),
    "a_gap_after_a_history": ([("events", 1, LONG), ("events", 2, events((10, 10)))], [GAP]),
    "the_next_of_a_history": ([("events", 1, LONG), ("events", 2, events((9, 9)))], []),
    "one_kept_that_contradicts_far_back": (
        [("events", 1, LONG), ("events", 3, events((3, 9))), ("live", 2, {"run": "run-1", "epoch": 1, "assignment": "a-1"})],
        [GAP],
    ),
    "one_kept_that_follows": (
        [("events", 1, LONG), ("events", 3, events((10, 10))), ("events", 2, events((9, 9)))], [],
    ),
    "another_answer_of_one_kept": (
        [("result", 1, result()), ("result", 3, result(value=2)), ("events", 2, events((1, 1)))],
        ["J5: command_conflict of run run-1 was required and is not committed"],
    ),
    "the_event_of_a_final_reached": (
        [("events", 1, LONG), ("finished", 2, finished(final=9)), ("events", 3, events((9, 9), (10, 10)))], [GAP],
    ),
}


def both(judged: Judged, frame: dict[str, Any]) -> list[str]:  # noqa: F811
    """What J5 finds of `frame`, delivered to a controller that commits nothing: the same both ways."""
    tap = [*judged.tap, {"event": "delivery", "actor": CONTROLLER, "frame": frame, "admission": judged.observer.admission()}]
    found = []
    for named in (None, judged.causes.named(frame)):
        one = copy.deepcopy(judged.causes)
        one.before = judged.observer.catalogue(named)
        found.append(one.observe(Durable(judged.observer.causes()), tap))
    whole, rows = found
    assert rows == whole
    return rows


def deliver(judged: Judged, kind: str, number: int | None, fields: dict[str, Any]) -> list[str]:  # noqa: F811
    numbered = {} if number is None else {"number": number}
    message = frames.encode_frame(kind, link=1, attempt=1, **numbered, **fields)
    found = both(judged, codec.decode(message))
    assert judged.frame(kind, number, **fields) == []
    return found


@pytest.mark.parametrize("case", sorted(FRAMES))
def test_each_frame_requires_the_same_of_the_rows_it_names(judged, case) -> None:  # noqa: F811
    sent, stop, holds = FRAMES[case]
    judged.link()
    found: list[str] = []
    numbers = 0
    for kind, fields in sent:
        number = None
        if frames.is_numbered(kind):
            number = numbers = numbers + 1
        found += deliver(judged, kind, number, fields)
    named = [f"J5: the stop's {cause}" for cause in stop] + [f"J5: {cause} of run {run}" for run, cause in holds]
    assert {one.removesuffix(" was required and is not committed") for one in found} == set(named)


@pytest.mark.parametrize("case", sorted(LATER))
def test_a_frame_after_a_history_requires_the_same_of_the_rows_it_names(judged, case) -> None:  # noqa: F811
    sent, required = LATER[case]
    judged.link()
    *earlier, last = sent
    for one in earlier:
        assert deliver(judged, *one) == []
    assert deliver(judged, *last) == required


def test_a_look_reads_the_rows_a_frame_names_and_the_last_event_alone(judged) -> None:  # noqa: F811
    judged.link()
    assert judged.frame("events", 1, **LONG) == []
    whole = judged.observer.catalogue()
    assert len(whole.events["run-1", 1]) == 8 and len(whole.bindings) > 1
    frame = {"type": "events", **events((2, 2))}
    rows = judged.observer.catalogue(judged.causes.named(frame))
    assert (rows.events, rows.bindings) == ({("run-1", 1): ((2, "2"), (8, "8"))}, {})
    of_result = judged.observer.catalogue(judged.causes.named({"type": "result", **result()}))
    assert (of_result.events, of_result.bindings) == ({}, {"c-1": whole.bindings["c-1"]})
    # everything else is whole
    for one in (rows, of_result):
        assert {**vars(one), "events": None, "bindings": None} == {**vars(whole), "events": None, "bindings": None}


def test_a_hello_is_judged_over_the_whole_catalogue(judged) -> None:  # noqa: F811
    assert judged.causes.named(codec.decode(hello([]))) is None


@pytest.mark.parametrize("fields", [
    {}, {"type": "events"}, {"type": "events", "run": "run-1", "epoch": 1, "events": 4},
    {"type": "events", "run": ["run-1"], "epoch": 1, "events": []},
    {"type": "events", "run": "run-1", "epoch": True, "events": [{"seq": 1}]},
    {"type": "events", "run": "run-1", "epoch": 1, "events": [{"seq": 2**70}]},
    {"type": "events", "run": "run-1", "epoch": 1, "events": ["1); --"]},
    {"type": "result", "command": {}}, {"type": ["result"]},
])
def test_a_frame_of_no_such_form_names_no_row(judged, fields) -> None:  # noqa: F811
    assert judged.causes.named(fields) == Named()
    assert not judged.observer.catalogue(Named()).events
