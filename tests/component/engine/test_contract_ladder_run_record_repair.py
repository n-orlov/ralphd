"""A.1.2: the run record after a repair at the writer limit, phase-gate cases.

The test is moved here whole from test_contract_ladder_run_record.py, where its shapes and helpers
are. This module runs its `scope="phase"` cases; test_contract_ladder_run_record_repair_final.py
runs the `scope="final"` ones, so that no one module holds them all.
"""

from __future__ import annotations

import asyncio

import pytest

from ralphd.engine import findings
from tests.component.engine.test_contract_ladder import (
    _REPAIRED,
    _gate_cures,
    _gate_reply,
    _replace_the_first_writes,
    _scope_sup,
    _typed_finding,
    _without_cured_when,
)
from tests.component.engine.test_contract_ladder_run_record import (
    _SHAPES,
    _run_record,
    _tail_from_depth,
)
from tests.component.engine.test_contract_ladder_writer_limit import _writer_limit_pairs
from tests.param_cases import cases_of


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


test_the_run_record_after_a_repair_at_the_writer_limit_carries_the_validated_list = cases_of(
    test_the_run_record_after_a_repair_at_the_writer_limit_carries_the_validated_list,
    scope="phase")
