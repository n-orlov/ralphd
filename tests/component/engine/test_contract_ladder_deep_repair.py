"""A.1.2 (cure-01-01-10): a gate repair nested past what deepcopy and a recursive compare survive is snapshotted and compared like any other.

Split out of test_contract_ladder.py (same nodes, same bodies) so that the
module, which `--dist loadfile` runs on one worker, no longer takes most of a
shard on its own. Helpers shared with that module are imported from it.
"""

from __future__ import annotations

import asyncio
import copy

import pytest

from ralphd.engine import findings
from tests.component.engine.test_contract_ladder import (
    _REPAIRED, _assert_unrepaired_exhaustion, _faults, _gate_cures, _gate_reply,
    _replace_the_first_writes, _scope_sup, _typed_finding, _without_cured_when,
)


# -- A.1.2 (cure-01-01-10): snapshotting and comparing a repair imposes no
# lower nesting limit than the sidecar reader and writer ----------------------
# `copy.deepcopy` and a recursive comparison give up well before the JSON
# reader and writer do, so a schema-valid repair whose `invalidates` array is
# nested past that point used to escape the ladder as a RecursionError. Within
# the reader's own limit it is an ordinary list: matching read-back supplies
# the cure, a different one takes the existing re-ask and exhaustion outcomes.

_DEEP = 700  # past what deepcopy / a recursive compare survive, within the reader


def _nested(depth, leaf=None, wrap=list):
    value = [leaf] if leaf is not None else []
    for _ in range(depth):
        value = [value] if wrap is list else [{"k": value}]
    return value


def _deep_finding(depth=_DEEP, leaf=None, wrap=list, **over) -> dict:
    if wrap is dict:
        depth //= 2  # each level here nests twice (a list holding an object)
    return _typed_finding(invalidates=_nested(depth, leaf, wrap), **over)


def test_the_deep_fixture_is_within_the_sidecar_reader_and_writer_limits(tmp_path):
    path = tmp_path / "findings.json"
    findings.write_findings_json(path, [_deep_finding()])
    assert findings.same_json_value(
        findings.read_findings_json(path), [_deep_finding()])
    with pytest.raises(RecursionError):
        copy.deepcopy([_deep_finding()])


@pytest.mark.parametrize("scope", ["phase", "final"])
@pytest.mark.parametrize("wrap", [list, dict], ids=["lists", "dicts-in-lists"])
def test_a_deeply_nested_complete_repair_that_reads_back_unchanged_supplies_the_cure(
        tmp_path, scope, wrap):
    sent = [_deep_finding(leaf="x", wrap=wrap)]
    sup, asked, execute = _scope_sup(
        tmp_path, scope, [_without_cured_when()], [_gate_reply(sent)])

    asyncio.run(execute())

    assert _faults(sup.run.root) == []
    assert sup._gate_channel_unrepaired is False
    assert _gate_cures(sup) == [_REPAIRED]
    assert sup.run.read_status()["gateCurePasses"] == {"1": 1}


@pytest.mark.parametrize("scope", ["phase", "final"])
@pytest.mark.parametrize("leaf, other", [("x", "y"), (1, True), (None, 0)],
                         ids=["string", "number-to-boolean", "empty-to-zero"])
def test_a_deeply_nested_readback_that_differs_deep_inside_exhausts_without_a_cure(
        tmp_path, monkeypatch, scope, leaf, other):
    sent = [_deep_finding(leaf=leaf)]
    substituted = [_deep_finding(leaf=other)]
    sup, asked, execute = _scope_sup(
        tmp_path, scope, [_without_cured_when()], [_gate_reply(sent)])
    writes = _replace_the_first_writes(monkeypatch, sup, substituted, 99)

    outcome = asyncio.run(execute())

    assert len(writes) == sup.cfg.contract_retry_max
    _assert_unrepaired_exhaustion(sup, scope, outcome)


@pytest.mark.parametrize("scope", ["phase", "final"])
def test_a_later_matching_deep_reply_repairs_a_channel_whose_first_deep_readback_differed(
        tmp_path, monkeypatch, scope):
    sent = [_deep_finding(leaf="x")]
    sup, asked, execute = _scope_sup(
        tmp_path, scope, [_without_cured_when()], [_gate_reply(sent)])
    writes = _replace_the_first_writes(
        monkeypatch, sup, [_deep_finding(leaf="y")], 1)

    asyncio.run(execute())

    assert len(writes) == 2
    assert _faults(sup.run.root) == []
    assert _gate_cures(sup) == [_REPAIRED]
    assert sup.run.read_status()["gateCurePasses"] == {"1": 1}


@pytest.mark.parametrize("depth", [3, 50, 400, 700])
def test_same_json_value_walks_any_depth_the_json_reader_accepts(depth):
    assert findings.same_json_value(_nested(depth, "x"), _nested(depth, "x"))
    assert not findings.same_json_value(_nested(depth, "x"), _nested(depth, "y"))
    assert not findings.same_json_value(_nested(depth, 1), _nested(depth, True))
    assert not findings.same_json_value(_nested(depth, "x"), _nested(depth + 1, "x"))


@pytest.mark.parametrize("value", [
    1, "s", None, True, [], {}, [1, [2, {"a": [None, False]}]],
    {"a": {"b": [1, 2]}, "c": []},
])
def test_copy_json_value_is_an_equal_value_that_shares_no_container(value):
    clone = findings.copy_json_value(value)
    assert findings.same_json_value(clone, value)
    if isinstance(value, (list, dict)):
        assert clone is not value
        inner = [v for v in (value.values() if isinstance(value, dict) else value)
                 if isinstance(v, (list, dict))]
        cloned = [v for v in (clone.values() if isinstance(clone, dict) else clone)
                  if isinstance(v, (list, dict))]
        assert all(a is not b for a, b in zip(cloned, inner))


def test_copy_json_value_of_a_deep_value_is_independent_of_the_original():
    original = _nested(_DEEP, "x")
    clone = findings.copy_json_value(original)
    assert findings.same_json_value(clone, original)
    node = original
    while node and isinstance(node[0], list):
        node = node[0]
    node[0] = "changed"
    assert not findings.same_json_value(clone, original)
