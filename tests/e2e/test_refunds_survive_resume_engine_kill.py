"""A real engine earns an infra refund, is killed and resumed: the refund is still credited (moved out of the spend component module: it drives real engine processes with STUB_* settings)."""

from __future__ import annotations

import json
import os
import signal
import time
import pytest
from ralphd.log_merge import iteration_numbers
from tests.flowlib import wait_engine_exit
from tests.docker_run_report import assert_run_verified
from tests.event_wait import scaled

# the gate runs these nodes, as it ran them below e2e
pytestmark = pytest.mark.gate


# -- a real engine, killed after earning a refund, then resumed ------------
def _wait_for(predicate, timeout=40, interval=0.02):
    deadline = time.time() + scaled(timeout)
    while time.time() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(interval)
    raise TimeoutError("condition never became true")


def _metas(run_dir):
    return [json.loads((d / "meta.json").read_text())
            for d in sorted((run_dir / "iterations").iterdir())
            if (d / "meta.json").exists()]


def test_a_refund_earned_before_a_crash_is_still_credited_after_the_resume(
        engine_factory):
    """Black box, end to end: a real engine earns one infra refund (a hung
    invocation killed by the startup watchdog, retried), is SIGKILLed, and the
    resumed engine finishes the run. The refund must still be credited in the
    figure the operator reads -- `iterationsUsed` one below the raw slot
    count, not equal to it."""
    e1 = engine_factory(
        job={"on_complete": "idle", "iterations": 20, "max_approaches": 1},
        stub_env={
            "STUB_TASKS": "3",
            # traffic FIRST (the rich preamble is flushed immediately), then a
            # 3s sleep inside the tool call: a real window to kill the engine
            # in that the 1s startup watchdog below cannot mistake for a hang.
            "STUB_RICH_EVENTS": "1", "STUB_TOOL_SLEEP": "3",
            "STUB_INFRA_HANG_SKIP": "1",   # invocation 1 (planning) is healthy
            "STUB_INFRA_HANG_COUNT": "1",  # invocation 2 (1st worker) hangs
            "RALPHD_INFRA_STARTUP_TIMEOUT": "1",
        })
    e1.wait_api()

    # wait until the infra fault is recorded (that is the refund) and the
    # retry after it is under way, then kill this engine mid-iteration
    infra = _wait_for(lambda: [m for m in _metas(e1.run_dir)
                               if m.get("faultClass") == "infra"])
    assert len(infra) == 1 and infra[0]["phase"] == "worker"
    _wait_for(lambda: len(_metas(e1.run_dir)) > max(m["number"] for m in infra))
    os.kill(e1.proc.pid, signal.SIGKILL)  # this pid, never a pattern
    wait_engine_exit(e1, timeout=scaled(10))

    e2 = engine_factory(  # what `ralphctl resume` does: same run dir
        job={"on_complete": "exit", "iterations": 20, "max_approaches": 1},
        stub_env={"STUB_TASKS": "3", "STUB_SLEEP": "0"})
    assert e2.run_dir == e1.run_dir
    assert wait_engine_exit(e2, timeout=scaled(90)) == 0

    status = json.loads((e2.run_dir / "status.json").read_text())
    assert_run_verified(status, e2.run_dir)
    raw = max(iteration_numbers(e2.run_dir))
    # Task 014 (requirement J, #98) widened this to three `REFUND_KINDS`;
    # task 015 (requirement E.1, #169) renamed the third from "grace" to
    # "adjudication" -- 0 for both "steer" and "adjudication" since this
    # scenario has no operator steering or petition adjudication at all.
    assert status["iterationsRefunded"] == {"infra": 1, "steer": 0, "adjudication": 0}
    assert status["iterationsUsed"] == raw - 1, (
        "the refund earned before the crash was re-charged by the resume")
