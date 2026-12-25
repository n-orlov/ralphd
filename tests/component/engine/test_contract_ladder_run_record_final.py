"""A.1.2: the dispatcher's tail after a differing readback at the writer limit, final-gate cases.

The `scope="final"` cases of the test whose `scope="phase"` cases are in
test_contract_ladder_run_record.py: same name, same body. The shapes and helpers come from there.
"""

from __future__ import annotations

import asyncio

import pytest

from tests.component.engine.test_contract_ladder import (
    _assert_unrepaired_exhaustion,
    _gate_cures,
    _gate_reply,
    _replace_the_first_writes,
    _scope_sup,
    _typed_finding,
    _without_cured_when,
)
from tests.component.engine.test_contract_ladder_run_record import (
    _SHALLOW_TAIL,
    _SHAPES,
    _run_record,
    _tail_from_depth,
)
from tests.component.engine.test_contract_ladder_writer_limit import _writer_limit_pairs


@pytest.mark.parametrize("scope", ["final"])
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
