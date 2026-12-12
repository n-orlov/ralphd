"""A claude-code iteration over the stub claude CLI records subscription cost (moved out of the spend component module: it runs the stub CLI as a real process with STUB_* settings)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import pytest
from ralphd.engine import state
from ralphd.engine.runner import ClaudeCodeRunner
from tests.component.spend.test_subscription_cost import STUB

# the gate runs these nodes, as it ran them below e2e
pytestmark = pytest.mark.gate


def _run_stub(mp, tmp_path: Path, **stub):
    mp.setenv("RALPHD_CLAUDE_CLI_PATH", str(STUB))
    mp.setenv("STUB_CLAUDE_OBSERVE", str(tmp_path / "observed.json"))
    for k in [k for k in os.environ if k.startswith("STUB_CLAUDE_")
              and k != "STUB_CLAUDE_OBSERVE"]:
        mp.delenv(k)
    for k, v in stub.items():
        mp.setenv(k, v)
    ws = tmp_path / "ws"
    ws.mkdir()
    it = tmp_path / "it"
    it.mkdir()
    return asyncio.run(ClaudeCodeRunner(ws).run(
        "the prompt", it / "output.jsonl", model="anthropic/claude-sonnet-5-5",
        timeout_s=60))


def test_a_stub_iteration_records_subscription_cost(tmp_path, monkeypatch):
    result = _run_stub(monkeypatch, tmp_path, STUB_CLAUDE_COST="0.4")
    usage = result.usage
    assert usage["costUSD"] == 0
    assert isinstance(usage["costUSD"], float)
    assert usage["costFree"] is True
    assert usage["costBasis"] == "subscription"
    assert usage["listEquivalentUSD"] == pytest.approx(0.4)
    assert "costZeroQuoted" not in usage
    assert "costDerived" not in usage
    assert "costDerivedUSD" not in usage
    assert state.cost_source(usage) == state.COST_SOURCE_SUBSCRIPTION
    assert not state.is_zero_quote(usage)
