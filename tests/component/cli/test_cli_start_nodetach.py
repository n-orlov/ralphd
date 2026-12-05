"""Black-box test for `ralphctl start --no-detach` surviving the API dying
right at job completion (PRD req 28).

Uses the STUB_DOCKER_LIVE_ENGINE knob (tests/stub-docker/docker +
live_engine_supervisor.py): `docker run` actually launches a real
`ralphd-engine` wired to the mounted run/config dirs and mapped port, and a
supervisor SIGKILLs it the instant status.json reaches a terminal state —
deterministically reproducing "the connection resets right as the container
exits" instead of depending on a timing race.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from tests.component.cli.test_cli_docker import Ctl  # reuse the recording-stub-docker harness

from tests.event_wait import wait_for_event

REPO = Path(__file__).parent.parent.parent.parent
STUB_PI = REPO / "tests" / "stub-pi"


@pytest.fixture
def ctl(tmp_path, capsys):
    return Ctl(tmp_path, capsys)


_LIVE_CID = "f" * 64  # the id the stub's live `docker run` prints


def _live_env() -> dict:
    # The container reads as running for `docker inspect`, as a real one does while its engine
    # starts: a slow engine bind then keeps the follower retrying instead of falling through.
    return {
        "STUB_DOCKER_LIVE_ENGINE": "1",
        "STUB_DOCKER_CONTAINERS": _LIVE_CID,
        "STUB_DOCKER_RUNNING": _LIVE_CID,
        "PATH": f"{STUB_PI}:{os.environ['PATH']}",
    }


def _wait_for_supervisor(run_dir: Path, timeout: float | None = None) -> dict:
    """Wait for the stub supervisor's done-marker: returns when it lands, and
    only a hung supervisor costs the bound (tests/event_wait.py)."""
    marker = run_dir / ".stub-supervisor-done"

    def done() -> dict | None:
        if not marker.exists():
            return None
        try:
            return json.loads(marker.read_text())
        except json.JSONDecodeError:
            return None  # mid-write: the next poll reads the whole file

    return wait_for_event(
        done, bound=timeout,
        what=f"supervisor never finished (log: {run_dir / '.stub-live-engine.log'})")


def test_no_detach_survives_api_dying_at_container_exit(ctl):
    run_id = "nodetach-verified"
    res = ctl.run("start", "--prd", str(ctl.prd), "--run-id", run_id,
                  "--llm", "none", "--on-complete", "exit", "--no-detach",
                  "--iterations", "10",
                  env={**_live_env(), "STUB_TASKS": "1", "STUB_SLEEP": "0"})
    run_dir = ctl.registry / "runs" / run_id
    sup = _wait_for_supervisor(run_dir)
    # the point of this test: the supervisor really did SIGKILL the engine
    # right at terminal state (proving the fallback path, not a lucky race).
    assert sup["killed"] is True
    log_tail = (run_dir / ".stub-live-engine.log").read_text()[-4000:]
    assert "ConnectionResetError" not in res.stderr, res.stderr
    assert "Traceback" not in res.stderr, (res.stderr, log_tail)
    status = json.loads((run_dir / "status.json").read_text())
    assert status["verdict"] == "verified", status
    assert res.returncode == 0, (res.returncode, res.stdout, res.stderr)


def test_no_detach_exits_nonzero_when_stub_never_verifies(ctl):
    run_id = "nodetach-notverified"
    res = ctl.run("start", "--prd", str(ctl.prd), "--run-id", run_id,
                  "--llm", "none", "--on-complete", "exit", "--no-detach",
                  "--iterations", "2", "--max-approaches", "1",
                  "--no-operator-input-needed-pause",
                  # Task 014 (#224): with the pause gate on (the default)
                  # this run's own rejection would hold `paused` instead of
                  # reaching the `failed`/exit-1 terminal state this test's
                  # subject actually checks -- disabled so it still ends.
                  # STUB_REVIEW_FAILS is set alongside STUB_VERIFY_FAILS (task
                  # 002): budget exhausts exactly as the sole task completes,
                  # which since task 002 now grants a single off-budget grace
                  # review (Reviewer role) rather than going straight to a
                  # terminal unverified state -- this test's "stub never
                  # verifies" premise must hold across that pathway too, or
                  # the always-satisfied stub Reviewer would flip this run to
                  # verified despite the deliberately-failing Verifier.
                  env={**_live_env(), "STUB_TASKS": "1", "STUB_VERIFY_FAILS": "99",
                       "STUB_REVIEW_FAILS": "99", "STUB_SLEEP": "0"})
    run_dir = ctl.registry / "runs" / run_id
    _wait_for_supervisor(run_dir)
    status = json.loads((run_dir / "status.json").read_text())
    assert status["verdict"] != "verified", status
    assert res.returncode == 1, (res.returncode, res.stdout, res.stderr)


# -- a slow engine bind must not end the --no-detach wait (E.3) ---------------
#
# `_follow_events(fatal=False)` used to give a never-connected event stream a
# fixed 12 tries (~4 s) and then fall through to status.json. An engine slower
# than that to bind its API (seen on a slow CI agent) made `start
# --no-detach` exit 1 while its job was still running and later verified.
# These drive the follower in-process with no real clock: its sleeps are
# recorded, and the API binds only once the follower, past its short window,
# asks whether the container still runs -- so it connects only if it keeps
# retrying then. With the container gone it gives up after the short window.

_SHORT_TRIES = 12


def _events_server():
    """A bound-but-not-yet-listening `/events` server answering one request
    with a terminal `state` event, and a callable that starts it."""
    import http.server
    import socket
    import threading

    class Events(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            ev = {"id": 1, "ts": "t", "type": "state", "state": "succeeded"}
            body = f"data: {json.dumps(ev)}\n\n".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    with socket.socket() as s:  # a port nothing listens on until `start()`
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    started = []

    def start():
        if started:
            return
        srv = http.server.HTTPServer(("127.0.0.1", port), Events)
        t = threading.Thread(target=srv.handle_request, daemon=True)
        t.start()
        started.append((srv, t))

    return port, start, started


def _follow_late(monkeypatch, tmp_path, liveness: str):
    import argparse

    from ralphd.cli import main as cli

    port, start_api, started = _events_server()
    monkeypatch.setattr(cli, "host_meta", lambda run_id: {
        "apiUrl": f"http://127.0.0.1:{port}", "container": "c" * 64})
    monkeypatch.setattr(cli, "control_creds_dir", lambda run_id: tmp_path)
    monkeypatch.setattr(cli, "_terminal_event_ends_stream", lambda run_id, ev: True)
    slept = []
    monkeypatch.setattr(cli.time, "sleep", slept.append)
    asked = []

    def container_liveness(name):
        asked.append(name)
        if liveness == "running":
            start_api()  # the engine finally binds, after the short window
        return liveness

    monkeypatch.setattr(cli, "_container_liveness", container_liveness)
    try:
        cli._follow_events(argparse.Namespace(json=True), "late-bind", fatal=False)
    finally:
        for srv, t in started:
            t.join(timeout=10)
            srv.server_close()
    return slept, asked


def test_no_detach_follower_waits_out_a_slow_api_bind_while_the_container_runs(
        monkeypatch, tmp_path, capsys):
    slept, asked = _follow_late(monkeypatch, tmp_path, "running")
    printed = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]
    assert [e.get("state") for e in printed] == ["succeeded"], (printed, slept)
    assert asked == ["c" * 64], asked
    assert len(slept) == _SHORT_TRIES, slept  # 11 short waits, then one while it runs


def test_no_detach_follower_still_falls_through_when_the_container_is_gone(
        monkeypatch, tmp_path, capsys):
    slept, asked = _follow_late(monkeypatch, tmp_path, "exited")
    assert capsys.readouterr().out == ""
    assert asked == ["c" * 64], asked
    assert len(slept) == _SHORT_TRIES - 1, slept
