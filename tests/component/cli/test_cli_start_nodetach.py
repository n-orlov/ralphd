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
from tests.docker_boundary import InProcessCtl, fake_docker_installed
from tests.endpoint_seed import seed_endpoint

from tests.event_wait import wait_for_event
from tests.held_port import held_port, kernel_range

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


def _shutdown_before_final_read(monkeypatch, run_dir: Path, *,
                                dying_api: bool = False,
                                drop_persisted_status: bool = False,
                                persisted_status: dict | None = None) -> None:
    """Sequence, on purpose, the API's death before the CLI's final read.

    The supervisor SIGKILLs the engine `--kill-grace` after the terminal state
    lands, so on its own the CLI's final `/status` read races that kill and the
    test passes or fails by who is faster. Here the follower returns, and the
    CLI then waits for the supervisor's done-marker -- the engine is dead and
    its API unbound -- before it reads the final status. No sleep, no race: the
    only way to the verdict is the persisted status.json.

    `dying_api` puts what a container's published port can still be at that
    moment on the API's address: a listener that accepts the read and answers
    half a response, then hangs up. `drop_persisted_status` removes
    status.json, so no verdict survives anywhere. `persisted_status` replaces
    status.json's content once the engine is gone (what a run that ended
    `failed` with the verdict `unverified` leaves behind)."""
    from ralphd.cli import main as cli

    follow = cli._follow_events
    servers: list = []

    def follow_then_wait_for_shutdown(*args, **kwargs):
        try:
            return follow(*args, **kwargs)
        finally:
            _wait_for_supervisor(run_dir)
            if drop_persisted_status:
                (run_dir / "status.json").unlink()
            if persisted_status is not None:
                (run_dir / "status.json").write_text(json.dumps(persisted_status))
            if dying_api:
                servers.append(_half_answering_api(
                    json.loads((run_dir / "host.json").read_text())["apiUrl"]))

    monkeypatch.setattr(cli, "_follow_events", follow_then_wait_for_shutdown)
    return servers


def _half_answering_api(api_url: str):
    """A listener on the dead engine's API address that answers a request with
    headers promising a body it never sends, and closes."""
    import socketserver
    import threading
    from urllib.parse import urlparse

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.recv(65536)
            self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                                 b"Content-Length: 4096\r\n\r\n{\"state\": \"succ")

    class Server(socketserver.TCPServer):
        allow_reuse_address = True

    u = urlparse(api_url)
    srv = Server((u.hostname, u.port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_no_detach_survives_api_dying_at_container_exit(ctl, monkeypatch):
    run_id = "nodetach-verified"
    run_dir = ctl.registry / "runs" / run_id
    servers = _shutdown_before_final_read(monkeypatch, run_dir, dying_api=True)
    try:
        res = ctl.run("start", "--prd", str(ctl.prd), "--run-id", run_id,
                      "--llm", "none", "--on-complete", "exit", "--no-detach",
                      "--iterations", "10",
                      env={**_live_env(), "STUB_TASKS": "1", "STUB_SLEEP": "0"})
    finally:
        for srv in servers:
            srv.shutdown()
            srv.server_close()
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


def test_no_detach_exits_nonzero_naming_the_run_dir_when_api_and_status_are_gone(ctl, monkeypatch):
    run_id = "nodetach-nothing-left"
    run_dir = ctl.registry / "runs" / run_id
    _shutdown_before_final_read(monkeypatch, run_dir, drop_persisted_status=True)
    res = ctl.run("start", "--prd", str(ctl.prd), "--run-id", run_id,
                  "--llm", "none", "--on-complete", "exit", "--no-detach",
                  "--iterations", "10",
                  env={**_live_env(), "STUB_TASKS": "1", "STUB_SLEEP": "0"})
    assert not (run_dir / "status.json").exists()
    assert res.returncode not in (0, None), (res.returncode, res.stdout, res.stderr)
    assert str(run_dir) in res.stderr, res.stderr
    assert "Traceback" not in res.stderr, res.stderr


def test_held_ports_are_free_distinct_and_outside_the_kernels_range():
    import socket

    ports = [held_port(), held_port()]
    assert len(set(ports)) == 2 and not set(ports) & set(kernel_range()), ports
    for port in ports:
        with socket.socket() as engine:
            engine.bind(("0.0.0.0", port))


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
    # budget exhausted: a held, resumable run (`exhausted`), no final verdict
    assert status["state"] == "exhausted" and not status.get("verdict"), status
    assert res.returncode == 1, (res.returncode, res.stdout, res.stderr)
    # Nobody else could have been given the engine's port before it was bound.
    api_url = json.loads((run_dir / "host.json").read_text())["apiUrl"]
    assert int(api_url.rpartition(":")[2]) not in kernel_range(), api_url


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
    monkeypatch.setenv("RALPHD_REGISTRY", str(tmp_path))
    seed_endpoint(tmp_path, "late-bind", port, container="c" * 64)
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


# The same bound, on cases the two nodes above do not reach: the long retry
# lasts only while the container runs, and never past the attempt budget.

_ATTEMPT_BUDGET = 30


def _follow_never_bound(monkeypatch, tmp_path, liveness_answers, *, container="c" * 64):
    """Drive the non-fatal follower against an API that never binds. Each
    liveness question gets the next of `liveness_answers` (the last repeats).
    Returns (sleeps, liveness questions asked, whether it raised SystemExit)."""
    import argparse
    import socket

    from ralphd.cli import main as cli

    with socket.socket() as s:  # a port nothing ever listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    meta = {"apiUrl": f"http://127.0.0.1:{port}"}
    monkeypatch.setenv("RALPHD_REGISTRY", str(tmp_path))
    if container:  # an endpoint record needs a job container
        meta["container"] = container
        seed_endpoint(tmp_path, "never-bound", port, container=container)
    monkeypatch.setattr(cli, "host_meta", lambda run_id: meta)
    monkeypatch.setattr(cli, "control_creds_dir", lambda run_id: tmp_path)
    slept = []
    monkeypatch.setattr(cli.time, "sleep", slept.append)
    asked = []

    def container_liveness(name):
        asked.append(name)
        return liveness_answers[min(len(asked), len(liveness_answers)) - 1]

    monkeypatch.setattr(cli, "_container_liveness", container_liveness)
    try:
        cli._follow_events(argparse.Namespace(json=True), "never-bound", fatal=False)
    except SystemExit:
        return slept, asked, True
    return slept, asked, False


def test_no_detach_follower_stops_at_the_attempt_budget_while_the_container_runs(
        monkeypatch, tmp_path, capsys):
    # a running container whose API never binds: retried on the growing
    # backoff, but only up to the attempt budget, then it falls through
    slept, asked, exited = _follow_never_bound(monkeypatch, tmp_path, ["running"])
    assert not exited  # non-fatal: the status read decides, the follower never dies
    assert capsys.readouterr().out == ""
    assert len(slept) == _ATTEMPT_BUDGET, slept
    assert slept[:_SHORT_TRIES - 1] == [0.3] * (_SHORT_TRIES - 1), slept
    long_waits = slept[_SHORT_TRIES - 1:]
    assert len(asked) == len(long_waits) == _ATTEMPT_BUDGET - _SHORT_TRIES + 1
    assert long_waits == sorted(long_waits) and long_waits[0] == 1, long_waits


def test_no_detach_follower_falls_through_once_the_container_stops_running(
        monkeypatch, tmp_path, capsys):
    # running for two long waits, then the job finished: no third long wait
    slept, asked, exited = _follow_never_bound(
        monkeypatch, tmp_path, ["running", "running", "exited"])
    assert not exited
    assert capsys.readouterr().out == ""
    assert len(asked) == 3, asked
    assert slept == [0.3] * (_SHORT_TRIES - 1) + [1, 1.5], slept


@pytest.mark.parametrize("liveness", ["absent", "unknown"])
def test_no_detach_follower_falls_through_when_the_container_is_not_known_to_run(
        monkeypatch, tmp_path, capsys, liveness):
    # only a running container extends the wait: absent or unreadable does not
    slept, asked, exited = _follow_never_bound(monkeypatch, tmp_path, [liveness])
    assert not exited
    assert len(asked) == 1, asked
    assert len(slept) == _SHORT_TRIES - 1, slept


def test_no_detach_follower_with_no_recorded_container_keeps_only_the_short_window(
        monkeypatch, tmp_path, capsys):
    slept, asked, exited = _follow_never_bound(monkeypatch, tmp_path, ["running"],
                                               container=None)
    assert not exited
    assert asked == [], asked  # nothing to ask about
    assert len(slept) == _SHORT_TRIES - 1, slept


@pytest.mark.parametrize("verdict", ["unverified", "unreviewed"])
def test_no_detach_exits_zero_on_a_final_verdict_that_is_not_verified(
        ctl, monkeypatch, verdict):
    """The supervisor ended the run `failed` with a final verdict that is not
    `verified`, and the API is gone at the final read: the exit is still 0 (the
    supervisor finished, its verdict was read from the persisted status)."""
    run_id = f"nodetach-final-{verdict}"
    run_dir = ctl.registry / "runs" / run_id
    servers = _shutdown_before_final_read(
        monkeypatch, run_dir, dying_api=True,
        persisted_status={"state": "failed", "verdict": verdict})
    try:
        res = ctl.run("start", "--prd", str(ctl.prd), "--run-id", run_id,
                      "--llm", "none", "--on-complete", "exit", "--no-detach",
                      "--iterations", "10",
                      env={**_live_env(), "STUB_TASKS": "1", "STUB_SLEEP": "0"})
    finally:
        for srv in servers:
            srv.shutdown()
            srv.server_close()
    assert json.loads((run_dir / "status.json").read_text())["verdict"] == verdict
    assert res.returncode == 0, (res.returncode, res.stdout, res.stderr)
    assert "Traceback" not in res.stderr, res.stderr


# -- the exit rule itself: any final verdict exits 0, no verdict exits 1 -----
#
# Driven in-process on `_no_detach_exit_code` with a scripted `api` and a real
# run directory: no engine, no clock, no retry. The two sources are the API's
# `/status` and the persisted `status.json`.

def _exit_code(monkeypatch, tmp_path, *, api_answer, persisted):
    """What `_no_detach_exit_code` returns (or the SystemExit code) for an API
    that answers `api_answer` (an exception instance is raised) and a run dir
    whose status.json holds `persisted` (None: no file, a str: raw text)."""
    from ralphd.cli import main as cli

    rdir = tmp_path / "run"
    rdir.mkdir()
    if isinstance(persisted, str):
        (rdir / "status.json").write_text(persisted)
    elif persisted is not None:
        (rdir / "status.json").write_text(json.dumps(persisted))

    def api(run_id, method, path, *a, **kw):
        if isinstance(api_answer, BaseException):
            raise api_answer
        return api_answer

    monkeypatch.setattr(cli, "api", api)
    monkeypatch.setattr(cli, "_report_dead_container_before_bind",
                        lambda container, rdir: None)
    try:
        return cli._no_detach_exit_code("rid", rdir, "c" * 64), None
    except SystemExit as e:
        return e.code, rdir


@pytest.mark.parametrize("verdict", ["verified", "unverified", "unreviewed"])
@pytest.mark.parametrize("api_answer", [
    ConnectionRefusedError("refused"), ValueError("unparseable"), {}])
def test_no_detach_exit_is_zero_for_any_final_verdict_in_the_persisted_status(
        monkeypatch, tmp_path, api_answer, verdict):
    code, _ = _exit_code(monkeypatch, tmp_path, api_answer=api_answer,
                         persisted={"state": "failed", "verdict": verdict})
    assert code == 0, (api_answer, verdict, code)


@pytest.mark.parametrize("verdict", ["verified", "unverified", "unreviewed"])
def test_no_detach_exit_is_zero_for_any_final_verdict_the_api_reports(
        monkeypatch, tmp_path, verdict):
    # the API answers and no status.json exists at all
    code, _ = _exit_code(monkeypatch, tmp_path,
                         api_answer={"state": "failed", "verdict": verdict},
                         persisted=None)
    assert code == 0, (verdict, code)


def test_no_detach_exit_reads_the_persisted_verdict_when_the_api_answers_without_one(
        monkeypatch, tmp_path):
    code, _ = _exit_code(monkeypatch, tmp_path,
                         api_answer={"state": "succeeded"},
                         persisted={"state": "failed", "verdict": "unverified"})
    assert code == 0, code


@pytest.mark.parametrize("persisted", [
    None, "{not json", "[]", {"state": "exhausted"},
    {"state": "failed", "verdict": ""}])
@pytest.mark.parametrize("api_answer", [
    ConnectionRefusedError("refused"), {"state": "exhausted"}])
def test_no_detach_exit_is_nonzero_naming_the_run_dir_when_no_source_has_a_verdict(
        monkeypatch, tmp_path, capsys, api_answer, persisted):
    code, rdir = _exit_code(monkeypatch, tmp_path, api_answer=api_answer,
                            persisted=persisted)
    assert code not in (0, None), (api_answer, persisted, code)
    assert str(rdir) in capsys.readouterr().err


# -- a source the CLI cannot read reports no verdict, it never raises -------
#
# The rule: with neither source reporting a verdict the exit is nonzero and
# names the run directory -- whatever shape the unreadable source has. The
# undecodable status.json is the case a real probe hit (UnicodeDecodeError
# escaped the final read); the others are the same rule on other shapes.

def _write_raw_status(rdir: Path, content) -> None:
    target = rdir / "status.json"
    if content == "<dir>":
        target.mkdir()
    elif isinstance(content, bytes):
        target.write_bytes(content)
    else:
        target.write_text(content)


_UNREADABLE_STATUS = [
    pytest.param(b'{"state": "failed", "verdict": "unverified"\xff\xfe}',
                 id="invalid-utf8"),
    pytest.param(b"\xff\xfe\x00{", id="binary-garbage"),
    pytest.param("<dir>", id="status-json-is-a-directory"),
    pytest.param("[" * 200000 + "]" * 200000, id="nesting-too-deep"),
    pytest.param(b"", id="empty-file"),
]


@pytest.mark.parametrize("content", _UNREADABLE_STATUS)
@pytest.mark.parametrize("api_answer", [
    SystemExit(1),  # what `api()` does on an HTTP 503: die(1, ...)
    ConnectionResetError("reset"),
    UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
    RecursionError("too deep"),
    {"state": "failed"}])
def test_no_detach_exit_is_nonzero_naming_the_run_dir_when_status_json_is_unreadable(
        monkeypatch, tmp_path, capsys, api_answer, content):
    from ralphd.cli import main as cli

    rdir = tmp_path / "run"
    rdir.mkdir()
    _write_raw_status(rdir, content)

    def api(run_id, method, path, *a, **kw):
        if isinstance(api_answer, BaseException):
            raise api_answer
        return api_answer

    monkeypatch.setattr(cli, "api", api)
    monkeypatch.setattr(cli, "_report_dead_container_before_bind",
                        lambda container, rdir: None)
    with pytest.raises(SystemExit) as exc:
        cli._no_detach_exit_code("rid", rdir, "c" * 64)
    assert exc.value.code not in (0, None), (api_answer, exc.value.code)
    assert str(rdir) in capsys.readouterr().err


@pytest.mark.parametrize("api_answer", [
    UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
    RecursionError("too deep"), KeyError("apiUrl")])
def test_no_detach_exit_is_zero_when_an_unreadable_api_answer_meets_a_persisted_verdict(
        monkeypatch, tmp_path, api_answer):
    code, _ = _exit_code(monkeypatch, tmp_path, api_answer=api_answer,
                         persisted={"state": "failed", "verdict": "unverified"})
    assert code == 0, (api_answer, code)


@pytest.mark.parametrize("content", _UNREADABLE_STATUS)
def test_no_detach_exit_is_zero_when_the_api_reports_a_verdict_beside_an_unreadable_file(
        monkeypatch, tmp_path, content):
    from ralphd.cli import main as cli

    rdir = tmp_path / "run"
    rdir.mkdir()
    _write_raw_status(rdir, content)
    monkeypatch.setattr(cli, "api", lambda *a, **kw: {"verdict": "unreviewed"})
    assert cli._no_detach_exit_code("rid", rdir, "c" * 64) == 0


def test_no_detach_names_the_run_dir_even_when_the_dead_container_report_fails(
        monkeypatch, tmp_path, capsys):
    from ralphd.cli import main as cli

    rdir = tmp_path / "run"
    rdir.mkdir()

    def boom(container, rdir):
        raise OSError("docker inspect broke")

    monkeypatch.setattr(cli, "api", lambda *a, **kw: {})
    monkeypatch.setattr(cli, "_report_dead_container_before_bind", boom)
    with pytest.raises(SystemExit) as exc:
        cli._no_detach_exit_code("rid", rdir, "c" * 64)
    assert exc.value.code not in (0, None)
    assert str(rdir) in capsys.readouterr().err


@pytest.mark.parametrize("persisted, expected", [
    ({"state": "failed", "verdict": "unverified"}, 0), (None, 1)])
def test_no_detach_a_broken_event_stream_still_reaches_the_status_read(
        monkeypatch, tmp_path, capsys, persisted, expected):
    """A follower that blows up on a line it cannot decode (the API dying
    mid-event) does not decide the exit: the final status read does."""
    from ralphd.cli import main as cli

    def follow(args, run_id, fatal=True):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr(cli, "_follow_events", follow)
    cli._follow_to_the_end(object(), "rid")  # returns: the stream just ended
    code, rdir = _exit_code(monkeypatch, tmp_path,
                            api_answer=ConnectionRefusedError("refused"),
                            persisted=persisted)
    assert code == expected, code
    if expected:
        assert str(rdir) in capsys.readouterr().err


def test_no_detach_exits_nonzero_naming_the_run_dir_when_status_json_is_undecodable(
        ctl, monkeypatch):
    """The black-box shape of the finding: the API is gone (half an answer)
    at the final read and the persisted status.json is not UTF-8."""
    run_id = "nodetach-undecodable"
    run_dir = ctl.registry / "runs" / run_id
    from ralphd.cli import main as cli

    servers = _shutdown_before_final_read(monkeypatch, run_dir, dying_api=True)
    inner = cli._follow_events

    def then_garble(*args, **kwargs):
        try:
            return inner(*args, **kwargs)
        finally:
            (run_dir / "status.json").write_bytes(
                b'{"state": "failed", "verdict": "unverified"\xff}')

    monkeypatch.setattr(cli, "_follow_events", then_garble)
    try:
        res = ctl.run("start", "--prd", str(ctl.prd), "--run-id", run_id,
                      "--llm", "none", "--on-complete", "exit", "--no-detach",
                      "--iterations", "10",
                      env={**_live_env(), "STUB_TASKS": "1", "STUB_SLEEP": "0"})
    finally:
        for srv in servers:
            srv.shutdown()
            srv.server_close()
    assert res.returncode not in (0, None), (res.returncode, res.stdout, res.stderr)
    assert str(run_dir) in res.stderr, res.stderr
    assert "Traceback" not in res.stderr, res.stderr


# -- no endpoint record, no following (PRD A.1) -------------------------------

def test_no_detach_after_a_failed_endpoint_write_cannot_follow_the_run(
        tmp_path, monkeypatch, capsys):
    """The run is left running and no verdict is reported: the one on disk may be
    an earlier launch's."""
    from ralphd.cli import main as cli

    run_id = "nodetach-no-endpoint"

    def refuse(cdir, run, container, bind, port):
        (tmp_path / "registry" / "runs" / run / "status.json").write_text(
            json.dumps({"state": "succeeded", "verdict": "verified"}))
        raise OSError("no space left")

    monkeypatch.setattr(cli, "write_endpoint", refuse)
    monkeypatch.setattr(cli, "_follow_to_the_end", lambda *a: pytest.fail("followed"))
    monkeypatch.setattr(cli, "api", lambda *a, **kw: pytest.fail("asked the API"))
    with fake_docker_installed(monkeypatch, tmp_path) as fake:
        runner = InProcessCtl(tmp_path, capsys, fake)
        runner.keep_containers = True
        res = runner.start(run_id, "--no-detach")

        assert res.returncode == 1, (res.returncode, res.stdout, res.stderr)
        assert "cannot follow the run" in res.stderr and "left running" in res.stderr
        assert fake.named(f"ralphd-{run_id}").state == "running"
        assert runner.of("rm") == [] and runner.of("stop") == []
