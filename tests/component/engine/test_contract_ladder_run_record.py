"""A.1.2 (cure-01-01-10, attempt 3): the dispatcher's own tail writes run-record.json for a repair at the writer limit.

Split out of test_contract_ladder.py (same nodes, same bodies) so that the
module, which `--dist loadfile` runs on one worker, no longer takes most of a
shard on its own. Helpers shared with that module are imported from it.

The cases that take time are cut in four by test and `scope`, so that no one module holds them all:
the phase-gate cases of the dispatcher's tail run here (with the shallow control, both scopes), its
final-gate cases in _final, and the repaired record's cases in _repair and _repair_final. Each test is
written once, with both scopes; `cases_of` picks the ones a module runs.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from tests.component.engine.test_contract_ladder import (
    _assert_unrepaired_exhaustion, _gate_cures, _gate_reply,
    _replace_the_first_writes, _scope_sup, _typed_finding, _without_cured_when,
)
from tests.component.engine.test_contract_ladder_deep_repair import _nested
from tests.component.engine.test_contract_ladder_writer_limit import _limit_finding, _writer_limit_pairs
from tests.param_cases import cases_of


# The dispatcher's own tail (`_finish_tail_unverified`, what `run()` calls
# once a step returns `("tail",)`) writes run-record.json, which holds the
# gate's findings nested further inside the approach history, so the plain
# encoder gave up there even after the gate itself had handled the list. A
# deep repair must end the run exactly as a shallow one does: phase
# exhaustion `failed`, final exhaustion `exhausted`, with the record written.
# The limit is measured for two shapes: objects in lists, and the
# list/list/object nesting where each layer also carries a sibling list.

def _lists_of_lists(pairs, leaf="x"):
    value = [leaf, {"unit": 3.25, "labels": ["alpha", None]}]
    for index in range(pairs):
        value = [[{"path": value, "end": index}, []]]
    return value


_SHAPES = pytest.mark.parametrize(
    "shape", [lambda pairs, leaf="x": _nested(pairs, leaf, dict), _lists_of_lists],
    ids=["objects-in-lists", "lists-of-lists"])

_SHALLOW_TAIL = {"phase": "failed", "final": "exhausted"}


def _run_record(sup) -> dict:
    return json.loads((sup.run.artifacts_dir / "run-record.json").read_text())


def _tail_from_depth(sup, frames):
    # the engine reaches the tail from inside its own dispatch loop, deeper
    # than a test body; `frames` extra Python frames stand in for that
    def down(left):
        return sup._finish_tail_unverified() if left == 0 else down(left - 1)
    return down(frames)


@pytest.mark.parametrize("scope", ["phase", "final"])
def test_the_dispatcher_tail_after_a_shallow_differing_readback_is_the_control(
        tmp_path, monkeypatch, scope):
    sup, asked, execute = _scope_sup(
        tmp_path, scope, [_without_cured_when()],
        [_gate_reply([_limit_finding(3)])])
    _replace_the_first_writes(monkeypatch, sup, [_limit_finding(3, "y")], 99)

    _assert_unrepaired_exhaustion(sup, scope, asyncio.run(execute()))

    assert sup._finish_tail_unverified() == _SHALLOW_TAIL[scope]
    assert _run_record(sup)["state"] == _SHALLOW_TAIL[scope]


@pytest.mark.parametrize("scope", ["phase", "final"])
@pytest.mark.parametrize("frames", [0, 150], ids=["test-stack", "deeper-stack"])
@_SHAPES
def test_the_dispatcher_tail_after_a_differing_readback_at_the_writer_limit_ends_as_a_shallow_one(
        tmp_path, monkeypatch, scope, frames, shape):
    pairs = _writer_limit_pairs(tmp_path, shape)
    sup, asked, execute = _scope_sup(
        tmp_path, scope, [_without_cured_when()],
        [_gate_reply([_typed_finding(invalidates=shape(pairs))])])
    writes = _replace_the_first_writes(
        monkeypatch, sup, [_typed_finding(invalidates=shape(pairs, "y"))], 99)

    outcome = asyncio.run(execute())

    assert len(writes) == sup.cfg.contract_retry_max
    _assert_unrepaired_exhaustion(sup, scope, outcome)
    assert _tail_from_depth(sup, frames) == _SHALLOW_TAIL[scope]
    assert sup.run.read_status()["state"] == _SHALLOW_TAIL[scope]
    record = _run_record(sup)
    assert record["state"] == _SHALLOW_TAIL[scope]
    assert _gate_cures(sup) == []


test_the_dispatcher_tail_after_a_differing_readback_at_the_writer_limit_ends_as_a_shallow_one = cases_of(
    test_the_dispatcher_tail_after_a_differing_readback_at_the_writer_limit_ends_as_a_shallow_one,
    scope="phase")
