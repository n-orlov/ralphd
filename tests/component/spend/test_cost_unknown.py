"""Unknown (unpriced) iteration cost instead of a silent $0 (task 049, #10).

Unit tests drive `PiRunner._scan_line` over the exact NDJSON shapes pi emits;
the black-box test runs the real engine with the stub `pi` reporting tokens
and no `cost` block (STUB_UNPRICED_COUNT) and reads only run-dir files.
"""

from __future__ import annotations

import json


from ralphd.engine.runner import IterationResult, PiRunner
from tests.covers import covers

pytestmark = covers("SPEC §8.6")

__all__ = ["engine_factory"]


def _line(usage: dict | None, *, text: str = "hi", stop: str | None = None) -> bytes:
    msg: dict = {"role": "assistant", "content": [{"type": "text", "text": text}]}
    if stop:
        msg["stopReason"] = stop
        msg["errorMessage"] = "Connection error."
    if usage is not None:
        msg["usage"] = usage
    return json.dumps({"type": "message_end", "message": msg}).encode()


def _scan(*lines: bytes) -> dict:
    r = IterationResult()
    for line in lines:
        PiRunner._scan_line(line, r)
    return r.usage


# --- priced ---------------------------------------------------------------

def test_priced_iteration_records_cost_and_marks_it_priced():
    usage = _scan(_line({"input": 100, "output": 10, "totalTokens": 110,
                         "cost": {"total": 0.01}}))
    assert usage["costUSD"] == 0.01
    assert usage["costPriced"] is True
    assert usage["totalTokens"] == 110


def test_provider_reported_zero_price_with_billed_tokens_is_not_priced():
    """Task 049 (v0.6, steering 001) corrects this case: a zero quote for
    billable tokens is a missing price, not a free route. Only a route the
    operator DECLARES free keeps `$0.00` -- see tests/test_cost_zero_quote.py.
    """
    usage = _scan(_line({"input": 100, "output": 10, "totalTokens": 110,
                         "cost": {"total": 0.0}}))
    assert "costUSD" not in usage
    assert usage["costPriced"] is False
    assert usage["costZeroQuoted"] is True


# --- unpriced with tokens -------------------------------------------------

def test_unpriced_iteration_with_tokens_has_no_cost_and_is_marked_unpriced():
    usage = _scan(_line({"input": 100, "output": 10, "totalTokens": 110}))
    assert "costUSD" not in usage, "a missing price must not be recorded as $0"
    assert usage["costPriced"] is False
    assert usage["totalTokens"] == 110


def test_empty_cost_block_with_tokens_is_unpriced():
    usage = _scan(_line({"input": 5, "output": 1, "totalTokens": 6, "cost": {}}))
    assert "costUSD" not in usage
    assert usage["costPriced"] is False


def test_mixed_messages_keep_the_priced_subtotal_flagged_as_partial():
    usage = _scan(
        _line({"input": 100, "output": 10, "totalTokens": 110, "cost": {"total": 0.02}}),
        _line({"input": 100, "output": 10, "totalTokens": 110}),
    )
    assert usage["costUSD"] == 0.02
    assert usage["costPriced"] is False, "a partial total must not read as priced"
    assert usage["totalTokens"] == 220


def test_unpriced_first_then_priced_still_partial():
    usage = _scan(
        _line({"input": 100, "output": 10, "totalTokens": 110}),
        _line({"input": 100, "output": 10, "totalTokens": 110, "cost": {"total": 0.02}}),
    )
    assert usage["costUSD"] == 0.02
    assert usage["costPriced"] is False


# --- no traffic: byte-for-byte unchanged ---------------------------------

def test_no_traffic_at_all_records_no_usage():
    r = IterationResult()
    assert PiRunner._scan_line(b"not json", r) is False
    assert r.usage == {}


def test_zero_token_inband_error_keeps_the_historical_zero_cost():
    """pi zero-fills `usage` on an in-band error: nothing was billed, so $0
    is the truth and the recorded value stays exactly what it always was
    (int 0, no unpriced marker)."""
    usage = _scan(_line({"input": 0, "output": 0, "totalTokens": 0},
                        text="", stop="error"))
    assert usage == {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0,
                     "totalTokens": 0, "costUSD": 0}
    assert json.dumps(usage["costUSD"]) == "0"


def test_message_without_a_usage_block_keeps_zero_cost():
    usage = _scan(_line(None))
    assert usage["costUSD"] == 0
    assert "costPriced" not in usage


# --- black box: the real engine over the real runner ---------------------



