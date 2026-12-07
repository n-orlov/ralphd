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
