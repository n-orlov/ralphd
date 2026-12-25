"""A.1.2 (cure-01-01-10, attempt 2): a repair at the sidecar writer's limit that reads back unchanged.

Split out of test_contract_ladder_writer_limit.py (same nodes, same bodies) so that no one module
takes a large part of a gate shard. The measured limit and the shared helpers are imported from there.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from ralphd.engine import findings, state
from tests.component.engine.test_contract_ladder import (
    _REPAIRED,
    _faults,
    _gate_cures,
    _gate_reply,
    _scope_sup,
    _without_cured_when,
)
from tests.component.engine.test_contract_ladder_deep_repair import _nested
from tests.component.engine.test_contract_ladder_writer_limit import (
    _limit_finding,
    _writer_limit_pairs,
)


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
