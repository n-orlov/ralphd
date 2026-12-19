"""A.1.2 (cure-01-01-10, attempt 3): the dispatcher's own tail writes run-record.json for a repair at the writer limit.

Split out of test_contract_ladder.py (same nodes, same bodies) so that the
module, which `--dist loadfile` runs on one worker, no longer takes most of a
shard on its own. Helpers shared with that module are imported from it.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from ralphd.engine import findings
from tests.component.engine.test_contract_ladder import (
    _REPAIRED, _assert_unrepaired_exhaustion, _gate_cures, _gate_reply,
    _replace_the_first_writes, _scope_sup, _typed_finding, _without_cured_when,
)
from tests.component.engine.test_contract_ladder_deep_repair import _nested
from tests.component.engine.test_contract_ladder_writer_limit import _limit_finding, _writer_limit_pairs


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


@pytest.mark.parametrize("scope", ["phase", "final"])
@pytest.mark.parametrize("decision", ["matching", "later-matching"])
@_SHAPES
def test_the_run_record_after_a_repair_at_the_writer_limit_carries_the_validated_list(
        tmp_path, monkeypatch, scope, decision, shape):
    pairs = _writer_limit_pairs(tmp_path, shape)
    sent = _typed_finding(invalidates=shape(pairs))
    sup, asked, execute = _scope_sup(
        tmp_path, scope, [_without_cured_when()], [_gate_reply([sent])])
    if decision == "later-matching":
        _replace_the_first_writes(
            monkeypatch, sup, [_typed_finding(invalidates=shape(pairs, "y"))], 1)

    asyncio.run(execute())

    assert _gate_cures(sup) == [_REPAIRED]
    assert sup.run.read_status()["gateCurePasses"] == {"1": 1}
    ending = _tail_from_depth(sup, 150)
    record = _run_record(sup)
    assert record["state"] == ending == sup.run.read_status()["state"]
    if scope == "final":
        (gate,) = [a["verdictGate"] for a in record["approaches"]
                   if a["approach"] == 1]
        assert findings.same_json_value(gate["blocking"][0]["invalidates"],
                                        sent["invalidates"])
