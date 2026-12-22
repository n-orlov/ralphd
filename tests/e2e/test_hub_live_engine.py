"""The hub over a real engine: `ralphctl ui` drives a real `ralphd-engine` process over the stub pi.

These nodes start a real engine with STUB_* settings (moved out of the hub's component modules, which drive a stub engine API and on-disk runs): the run-detail and log proxies, and the steer, rule and interrupt routes against a live run. Each holds the worker iteration open so the run is provably live when the hub acts.
"""

from __future__ import annotations

import os

import pytest

from ralphd.engine.state import STEERING_APPLIED, read_events, steering_entries
from tests.component.hub.test_cli_ui import ui  # noqa: F401 (fixture)
from tests.conftest import call_ralphctl_in_process, wait_hold_entered
from tests.event_wait import scaled, wait_for_event

__all__ = ["ui"]

# the gate runs these nodes, as it ran them below e2e
pytestmark = [pytest.mark.gate, pytest.mark.usefixtures("require_stub_pi")]


def _wait_for(fn, timeout=30, what="condition"):
    return wait_for_event(lambda: fn() or None, what=what, bound=scaled(timeout))


def test_run_detail_proxies_live_status_tasks_and_logs(tmp_path, live, ui):
    # task 010 (B.4): STUB_HOLD_FILE/STUB_HOLD_PHASE="worker" holds the
    # first worker iteration open instead of racing a real STUB_SLEEP
    # window to observe the run non-terminal ("live") through the hub.
    hold_file = tmp_path / "hold-hubtest"
    run = live(run_id="hubtest", job={"iterations": 12, "max_approaches": 3,
                                      "on_complete": "idle"},
               stub_env={"STUB_TASKS": "1", "STUB_HOLD_FILE": str(hold_file),
                        "STUB_HOLD_PHASE": "worker", "STUB_HOLD_TIMEOUT_S": "30"})
    run.wait_api()

    server = ui(run.registry)

    def live_detail():
        code, body = server.get(f"/api/runs/{run.run_id}")
        assert code == 200
        return body if body["live"] is True else None

    detail = wait_for_event(live_detail, what="the hub reporting the run live",
                            bound=scaled(30))
    assert detail["status"]["runId"] == run.run_id
    assert isinstance(detail["tasks"], dict)

    def live_logs():
        code, body = server.get(f"/api/runs/{run.run_id}/logs?tail=50")
        assert code == 200
        return body if body["live"] is True else None

    logs = wait_for_event(live_logs, what="the hub reporting the run's logs live",
                          bound=scaled(30))
    # task 014: server-rendered lines (through the same `log_render`
    # module `ralphctl logs` uses), not raw NDJSON text -- so app.js
    # doesn't need to reimplement event-to-text rendering.
    assert isinstance(logs["lines"], list)
    assert all(isinstance(line, str) for line in logs["lines"])

    hold_file.touch()
    run.wait_terminal()


def _in_process_ralphctl(run, capsys):
    """Task 004 (requirement F): swap `LiveRun`'s default (real-subprocess)
    `.ralphctl()` for the in-process helper -- the parity assertion below
    only needs `ralphctl logs`'s rendered text, and `call_ralphctl_in_process`
    captures that through `capsys` exactly as non-TTY as a real subprocess's
    piped stdout would."""
    def ralphctl(*argv: str):
        env = {**os.environ, "RALPHD_REGISTRY": str(run.registry)}
        return call_ralphctl_in_process(list(argv), env=env, capsys=capsys)
    run.ralphctl = ralphctl
    return run


def test_ui_log_endpoint_matches_cli_pretty_rendering(tmp_path, live, ui, capsys):
    """Task 014: the hub's `/api/runs/<id>/logs` endpoint must render
    through the EXACT SAME `log_render.render_to_lines` function
    `ralphctl logs` uses -- so this asserts the endpoint's `lines` list,
    joined with newlines, is byte-for-byte identical to what `ralphctl logs
    <id> --tail 0` prints, driven in-process (task 004, requirement F) so
    only the process BOUNDARY moved -- the rendering stays non-TTY exactly
    as a piped subprocess's stdout would be (this endpoint's own
    `tty=False` rendering), modulo the CLI's own trailing
    newline, which `logs` prints and a list-of-lines representation has
    no equivalent slot for."""
    run = _in_process_ralphctl(
        live(run_id="hubparity", job={"iterations": 12, "max_approaches": 3,
                                      "on_complete": "idle"},
             stub_env={"STUB_RICH_EVENTS": "1", "STUB_TASKS": "1", "STUB_SLEEP": "0"}),
        capsys)
    run.wait_api()
    run.wait_terminal()

    server = ui(run.registry)
    code, logs = server.get(f"/api/runs/{run.run_id}/logs?tail=0")
    assert code == 200
    assert logs["live"] is True

    cli = run.ralphctl("logs", run.run_id, "--tail", "0")
    assert cli.returncode == 0, (cli.stdout, cli.stderr)
    cli_lines = cli.stdout.split("\n")
    if cli_lines and cli_lines[-1] == "":
        cli_lines = cli_lines[:-1]  # `print()`'s trailing newline

    assert logs["lines"] == cli_lines
    # sanity: this fixture actually exercises the thinking-collapse path
    # this task fixes (each iteration collapses its own thinking-delta
    # burst to exactly one '[thinking…]' line, not one per delta), and
    # both renderings agree on how many such lines resulted.
    ui_thinking = sum(1 for line in logs["lines"] if "[thinking" in line)
    cli_thinking = sum(1 for line in cli_lines if "[thinking" in line)
    assert ui_thinking == cli_thinking >= 1


def test_steering_post_proxies_and_creates_steering_file(tmp_path, live, ui):
    # task 010 (B.4): STUB_HOLD_FILE/STUB_HOLD_PHASE="worker" holds the
    # first worker iteration open instead of racing a real STUB_SLEEP
    # window to POST the steering message while the run is still running.
    hold_file = tmp_path / "hold-hubsteer"
    run = live(run_id="hubsteer", job={"iterations": 12, "max_approaches": 3,
                                       "on_complete": "idle"},
               stub_env={"STUB_TASKS": "1", "STUB_HOLD_FILE": str(hold_file),
                        "STUB_HOLD_PHASE": "worker", "STUB_HOLD_TIMEOUT_S": "30"})
    run.wait_api()
    # The API answers from planning onward, so a POST right after wait_api() can land before the
    # worker iteration exists (component-14 of build 5 of t1-test-pyramid-2: the run then ended
    # `succeeded`). Post only once the held worker child has provably entered its hold.
    assert wait_hold_entered(hold_file) == "worker"

    server = ui(run.registry)
    code, resp = server.post(f"/api/runs/{run.run_id}/steer",
                              {"message": "hub steering message", "name": "hubtest"})
    assert code == 202, resp
    assert "file" in resp

    steering_files = list((run.run_dir / "steering").glob("*.md"))
    assert steering_files, "steering POST via the hub never wrote a file"
    assert any("hub steering message" in f.read_text() for f in steering_files)

    hold_file.touch()
    # v0.38 B.2 (#320): the steer hat settles the message without moving
    # HEAD or the task, so the deferred VERIFIED's review state key is
    # unchanged and the run parks `verified_unchanged` rather than ending.
    settled = run.wait_state(("awaiting_input", "succeeded", "failed",
                              "aborted"))
    assert settled["state"] == "awaiting_input", settled
    assert settled["pauseReason"] == "verified_unchanged", settled


def test_now_true_interrupts_a_real_running_iteration_and_is_consumed(
        tmp_path, live, ui):
    hold_file = tmp_path / "hold-hubnow"
    run = live(run_id="hubnow-pos",
              job={"iterations": 8, "max_approaches": 3, "on_complete": "idle"},
              stub_env={"STUB_TASKS": "4", "STUB_HOLD_FILE": str(hold_file),
                       "STUB_HOLD_PHASE": "worker", "STUB_HOLD_TIMEOUT_S": "30"})
    run.wait_api()
    wait_hold_entered(hold_file)

    server = ui(run.registry)
    code, resp = server.post(f"/api/runs/{run.run_id}/steer",
                             {"message": "stop and steer now", "name": "via-hub-now",
                              "now": True})
    # Task 001 (#277): the hub's response is the ENGINE's own `POST
    # /interrupt` body, passed through with no reshaping -- `target`
    # included, and the same 200 the engine itself would have answered.
    assert code == 200, resp
    assert resp.get("target") == "iteration", resp
    assert resp.get("interrupted") is True, resp

    def interrupted_iteration_end():
        events = read_events(run.run_dir, types=["iteration.end"])
        hits = [e for e in events if e.get("phase") == "worker" and e.get("interrupted")]
        return hits or None

    _wait_for(interrupted_iteration_end,
             what="the held worker iteration ending with interrupted: true")

    def applied():
        entries = steering_entries(run.run_dir)
        return entries if entries and entries[0]["state"] == STEERING_APPLIED else None

    settled = _wait_for(applied, what="the loop consuming the hub-enqueued steer")
    assert settled[0]["name"] == "via-hub-now", settled
    run.stop()


def test_rule_post_proxies_and_creates_ruling_file(tmp_path, live, ui):
    hold_file = tmp_path / "hold-hubrule"
    run = live(run_id="hubrule", job={"iterations": 12, "max_approaches": 3,
                                       "on_complete": "idle"},
               stub_env={"STUB_TASKS": "1", "STUB_HOLD_FILE": str(hold_file),
                        "STUB_HOLD_PHASE": "worker", "STUB_HOLD_TIMEOUT_S": "30"})
    run.wait_api()

    server = ui(run.registry)
    code, resp = server.post(f"/api/runs/{run.run_id}/rule",
                              {"text": "hub ruling text", "name": "hubtest"})
    assert code == 202, resp
    assert "file" in resp

    ruling_files = list((run.run_dir / "rulings").glob("*.md"))
    assert ruling_files, "ruling POST via the hub never wrote a file"
    assert any("hub ruling text" in f.read_text() for f in ruling_files)

    # Deliberately never lands in the steering record -- see A.2's own
    # "distinct command" requirement.
    steering_files = list((run.run_dir / "steering").glob("*.md")) \
        if (run.run_dir / "steering").exists() else []
    assert not any("hub ruling text" in f.read_text() for f in steering_files)

    hold_file.touch()
    run.wait_terminal()


