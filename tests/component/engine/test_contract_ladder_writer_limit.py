"""A.1.2 (cure-01-01-10, attempt 2): a repair at the sidecar writer's own nesting limit supplies the cure in both scopes.

Split out of test_contract_ladder.py (same nodes, same bodies) so that the
module, which `--dist loadfile` runs on one worker, no longer takes most of a
shard on its own. Helpers shared with that module are imported from it.
"""

from __future__ import annotations

import asyncio
import json
import threading

import pytest

from ralphd.engine import findings, state
from ralphd.engine.state import atomic_write_json
from tests.component.engine.test_contract_ladder import (
    _REPAIRED, _assert_unrepaired_exhaustion, _faults, _gate_cures, _gate_reply,
    _replace_the_first_writes, _scope_sup, _typed_finding, _without_cured_when,
)
from tests.component.engine.test_contract_ladder_deep_repair import _nested


# -- A.1.2 (cure-01-01-10, attempt 2): a repair at the sidecar writer's own
# limit supplies the cure in both scopes ---------------------------------------
# The verifier's probe: a repair nested as deep as the sidecar writer and
# reader accept was snapshotted and compared, but the engine's own records of
# the verdict (the phase review record, the final gate's approach metadata)
# nest it a few levels deeper and are written from a deeper call stack, where
# `json.dumps(indent=2)` gives up first -- so the RecursionError escaped before
# any cure. The limit is measured, never hard-coded: the deepest finding the
# writer and reader accept from a fresh thread (the shallowest stack any caller
# has).

def _writer_limit_pairs(tmp_path, build=None) -> int:
    path = tmp_path / "limit.json"
    build = build or (lambda pairs: _nested(pairs, "x", dict))

    def accepted(pairs: int) -> bool:
        box: list[bool] = []

        def probe():
            try:
                findings.write_findings_json(
                    path, [_typed_finding(invalidates=build(pairs))])
                findings.read_findings_json(path)
            except (RecursionError, ValueError):
                box.append(False)
            else:
                box.append(True)

        worker = threading.Thread(target=probe)
        worker.start()
        worker.join()
        return box[0]

    low, high = 1, 4000
    assert accepted(low) and not accepted(high)
    while high - low > 1:
        mid = (low + high) // 2
        low, high = (mid, high) if accepted(mid) else (low, mid)
    return low


def _limit_finding(pairs, leaf="x") -> dict:
    return _typed_finding(invalidates=_nested(pairs, leaf, dict))


def test_the_measured_writer_limit_is_past_what_a_record_written_by_the_plain_encoder_survives(
        tmp_path):
    pairs = _writer_limit_pairs(tmp_path)
    record = {"approaches": {"1": {"verdict_gate": {
        "blocking": [_limit_finding(pairs)]}}}}
    with pytest.raises(RecursionError):
        json.dumps(record, indent=2)
    assert findings.same_json_value(
        json.loads(state.dumps_json_any_depth(record)), record)


@pytest.mark.parametrize("scope", ["phase", "final"])
@pytest.mark.parametrize("below", [0, 3], ids=["at-the-limit", "just-under"])
def test_a_repair_at_the_sidecar_writer_limit_that_reads_back_unchanged_supplies_the_cure(
        tmp_path, scope, below):
    pairs = _writer_limit_pairs(tmp_path) - below
    sup, asked, execute = _scope_sup(
        tmp_path, scope, [_without_cured_when()],
        [_gate_reply([_limit_finding(pairs)])])

    asyncio.run(execute())

    assert _faults(sup.run.root) == []
    assert sup._gate_channel_unrepaired is False
    assert _gate_cures(sup) == [_REPAIRED]
    assert sup.run.read_status()["gateCurePasses"] == {"1": 1}
    if scope == "final":
        meta = state.read_approach_metadata(sup.run.root)
        blocking = meta["approaches"]["1"]["verdictGate"]["blocking"]
        assert findings.same_json_value(
            blocking[0]["invalidates"], _nested(pairs, "x", dict))
    else:
        (record,) = (sup.run.root / "artifacts" / "phase-reviews").glob(
            "*verdict_gate.json")
        assert findings.same_json_value(
            json.loads(record.read_text())["findings"][0]["invalidates"],
            _nested(pairs, "x", dict))


@pytest.mark.parametrize("scope", ["phase", "final"])
@pytest.mark.parametrize("leaf, other", [("x", "y"), (1, True)],
                         ids=["string", "number-to-boolean"])
def test_a_readback_at_the_writer_limit_that_differs_deep_inside_exhausts_without_a_cure(
        tmp_path, monkeypatch, scope, leaf, other):
    pairs = _writer_limit_pairs(tmp_path)
    sup, asked, execute = _scope_sup(
        tmp_path, scope, [_without_cured_when()],
        [_gate_reply([_limit_finding(pairs, leaf)])])
    writes = _replace_the_first_writes(
        monkeypatch, sup, [_limit_finding(pairs, other)], 99)

    outcome = asyncio.run(execute())

    assert len(writes) == sup.cfg.contract_retry_max
    _assert_unrepaired_exhaustion(sup, scope, outcome)


@pytest.mark.parametrize("scope", ["phase", "final"])
def test_a_later_matching_reply_at_the_writer_limit_repairs_a_channel_whose_first_readback_differed(
        tmp_path, monkeypatch, scope):
    pairs = _writer_limit_pairs(tmp_path)
    sup, asked, execute = _scope_sup(
        tmp_path, scope, [_without_cured_when()],
        [_gate_reply([_limit_finding(pairs)])])
    writes = _replace_the_first_writes(
        monkeypatch, sup, [_limit_finding(pairs, "y")], 1)

    asyncio.run(execute())

    assert len(writes) == 2
    assert _faults(sup.run.root) == []
    assert _gate_cures(sup) == [_REPAIRED]
    assert sup.run.read_status()["gateCurePasses"] == {"1": 1}


def _recursion_error(*_a, **_kw):
    raise RecursionError("forced")


@pytest.mark.parametrize("value", [
    1, -0.0, 1e300, float("nan"), float("inf"), float("-inf"), 10 ** 30,
    "sé \x00", None, True, False, [], {}, (1, (2,)),
    [1, [2, {"a": [None, False]}]], {"a": {"b": [1, 2]}, "c": [], "d": {}},
    {1: "int", 2.5: "float", True: "bool", None: "none"},
])
def test_the_any_depth_walk_writes_exactly_what_json_dumps_writes(
        monkeypatch, value):
    expected = json.dumps(value, indent=2)
    monkeypatch.setattr(state.json, "dumps", _recursion_error)
    assert state.dumps_json_any_depth(value) == expected


@pytest.mark.parametrize("value, error", [
    ({"a": object()}, TypeError), ({(1, 2): 1}, TypeError),
], ids=["unserializable-value", "unserializable-key"])
def test_the_any_depth_walk_refuses_what_json_dumps_refuses(
        monkeypatch, value, error):
    with pytest.raises(error):
        json.dumps(value, indent=2)
    monkeypatch.setattr(state.json, "dumps", _recursion_error)
    with pytest.raises(error):
        state.dumps_json_any_depth(value)


def test_the_any_depth_walk_refuses_a_circular_value(monkeypatch):
    loop_ = []
    loop_.append(loop_)
    monkeypatch.setattr(state.json, "dumps", _recursion_error)
    with pytest.raises(ValueError, match="Circular"):
        state.dumps_json_any_depth(loop_)


def test_an_any_depth_record_write_survives_a_nesting_the_plain_write_does_not(
        tmp_path):
    deep = _nested(3000, "x", dict)
    with pytest.raises(RecursionError):
        atomic_write_json(tmp_path / "plain.json", deep)
    atomic_write_json(tmp_path / "deep.json", deep, any_depth=True)
    assert findings.same_json_value(
        json.loads((tmp_path / "deep.json").read_text()), deep)
