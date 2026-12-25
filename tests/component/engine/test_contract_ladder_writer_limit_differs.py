"""A.1.2 (cure-01-01-10, attempt 2): a readback at the writer limit that differs exhausts without a cure.

Split out of test_contract_ladder_writer_limit.py (same nodes, same bodies) so that no one module
takes a large part of a gate shard. The measured limit and the shared helpers are imported from there.
"""

from __future__ import annotations

import asyncio

import pytest

from tests.component.engine.test_contract_ladder import (
    _assert_unrepaired_exhaustion,
    _gate_reply,
    _replace_the_first_writes,
    _scope_sup,
    _without_cured_when,
)
from tests.component.engine.test_contract_ladder_writer_limit import (
    _limit_finding,
    _writer_limit_pairs,
)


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
