"""Task 040 (#6): `ralphctl logs` on a run whose API is unreachable.

The transcript an operator most wants is the one belonging to the run that
just died -- and every byte of it is already on disk in
`iterations/NNNN/output.jsonl`. Before this task, all three log modes went
straight through the container API and so failed with exit 4
("API unreachable") the moment the container was gone (or hung, for
`--follow`). Now every mode falls back to the SHARED on-disk merge
(`ralphd.log_merge.merged_lines`, task 038 -- byte-identical to what the
engine's `GET /logs` serves from the inside), exits 0, and says on STDERR
(never stdout, so `--raw` keeps its 1:1 wire contract) that what was shown
is a snapshot.

Black-box: a hand-written run dir (no engine process at all) whose
`host.json` points at a closed port, driven through `ralphctl`'s own
`cli.main.main()` in this process (task 037, requirement F.2) -- including
the one live-engine node, converted at task 001 (requirement F) so this
module spawns no `ralphctl` process at all.

The other side of that fallback: the slow or lost API of a run that goes on
must not look like the end of the run, so those follows are driven here too,
against a small local HTTP server.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.conftest import call_ralphctl_in_process
from tests.endpoint_seed import seed_endpoint

SNAPSHOT_NOTICE = "on-disk snapshot"


def _closed_port() -> int:
    """A port nothing listens on -- bind it, read it, close it."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return port


def _write_iteration(run_dir: Path, n: int, *, phase: str, texts: list[str]) -> None:
    d = run_dir / "iterations" / f"{n:04d}"
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps(
        {"number": n, "phase": phase, "model": "stub-model", "approach": 1,
         "startedAt": f"2026-01-01T00:0{n}:00Z", "exitCode": 0, "error": None,
         "endedAt": f"2026-01-01T00:0{n}:30Z", "usage": {"totalTokens": 10 * n}}))
    (d / "output.jsonl").write_text("".join(
        json.dumps({"type": "message_end",
                    "message": {"content": [{"type": "text", "text": t}]}}) + "\n"
        for t in texts))


def _dead_run(tmp_path: Path, run_id: str = "deadlogs") -> tuple[Path, Path]:
    """(registry, run_dir) for a run recorded `running` whose API is down."""
    registry = tmp_path / "registry"
    run_dir = registry / "runs" / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "status.json").write_text(json.dumps(
        {"runId": run_id, "state": "running", "verdict": None,
         "phase": "worker", "approach": 1, "iterationsUsed": 2,
         "iterationsBudget": 25, "startedAt": "2026-01-01T00:00:00Z"}))
    port = _closed_port()
    (run_dir / "host.json").write_text(json.dumps(
        {"runId": run_id, "container": "d" * 12, "port": port,
         "apiUrl": f"http://127.0.0.1:{port}", "image": "n/a"}))
    seed_endpoint(registry, run_id, port)
    _write_iteration(run_dir, 1, phase="planning", texts=["dead planning line"])
    _write_iteration(run_dir, 2, phase="worker", texts=["dead worker line"])
    return registry, run_dir


def _ctl(registry: Path, *argv: str, timeout: int = 30):
    env = {**os.environ, "RALPHD_REGISTRY": str(registry)}
    return call_ralphctl_in_process(list(argv), env=env, capsys=_CAPSYS)


@pytest.fixture(autouse=True)
def _capture_cli_output(capsys):
    """Task 037 (F.2): drive `ralphctl` in-process (task 036's helper) --
    module-global capsys, never concurrent."""
    global _CAPSYS
    _CAPSYS = capsys
    yield
    _CAPSYS = None


_CAPSYS = None


# ------------------------------------------------------------------ pretty
def test_logs_pretty_on_dead_run_prints_on_disk_merge_and_exits_0(tmp_path):
    registry, _ = _dead_run(tmp_path)

    res = _ctl(registry, "logs", "deadlogs")

    assert res.returncode == 0, (res.stdout, res.stderr)
    assert "Traceback" not in res.stderr
    assert "API unreachable" not in res.stderr
    assert "dead planning line" in res.stdout
    assert "dead worker line" in res.stdout
    # the merge's synthesized iteration boundaries are rendered too
    assert "iteration 1" in res.stdout and "iteration 2" in res.stdout
    # the notice is on stderr, so stdout stays a clean transcript
    assert SNAPSHOT_NOTICE in res.stderr
    assert SNAPSHOT_NOTICE not in res.stdout


def test_logs_pretty_tail_on_dead_run_trims_rendered_lines(tmp_path):
    """The tail contract (task 057: N RENDERED lines) is the same on the
    on-disk path -- the trim happens after rendering, not over raw events."""
    registry, _ = _dead_run(tmp_path)

    res = _ctl(registry, "logs", "deadlogs", "--tail", "1")

    assert res.returncode == 0, (res.stdout, res.stderr)
    assert len([line for line in res.stdout.splitlines() if line.strip()]) == 1
    assert SNAPSHOT_NOTICE in res.stderr


# ------------------------------------------------------------------ follow
def test_logs_follow_on_dead_run_prints_snapshot_and_exits_cleanly(tmp_path):
    """`-f` must neither hang waiting for a container that will never
    answer nor die on connection-refused: it prints what is on disk and
    returns, saying there is nothing to follow."""
    registry, _ = _dead_run(tmp_path)

    res = _ctl(registry, "logs", "deadlogs", "--follow", timeout=30)

    assert res.returncode == 0, (res.stdout, res.stderr)
    assert "Traceback" not in res.stderr
    assert "dead planning line" in res.stdout
    assert "dead worker line" in res.stdout
    assert SNAPSHOT_NOTICE in res.stderr
    assert "nothing to follow" in res.stderr


def test_logsf_alias_on_dead_run_behaves_like_follow(tmp_path):
    registry, _ = _dead_run(tmp_path)

    res = _ctl(registry, "logsf", "deadlogs", timeout=30)

    assert res.returncode == 0, (res.stdout, res.stderr)
    assert "dead worker line" in res.stdout
    assert SNAPSHOT_NOTICE in res.stderr


def test_logs_raw_follow_on_dead_run_prints_raw_snapshot(tmp_path):
    registry, _ = _dead_run(tmp_path)

    res = _ctl(registry, "logs", "deadlogs", "--raw", "--follow", timeout=30)

    assert res.returncode == 0, (res.stdout, res.stderr)
    lines = [line for line in res.stdout.splitlines() if line.strip()]
    assert lines and all(json.loads(line) for line in lines)
    assert SNAPSHOT_NOTICE in res.stderr


# --------------------------------------------------------------------- raw
def test_logs_raw_on_dead_run_is_the_shared_merge_verbatim(tmp_path):
    """`--raw` stays 1:1 with the wire format: stdout is exactly the shared
    merge for that run dir, nothing added (the notice is on stderr)."""
    from ralphd.log_merge import merged_lines

    registry, run_dir = _dead_run(tmp_path)

    res = _ctl(registry, "logs", "deadlogs", "--raw", "--tail", "0")

    assert res.returncode == 0, (res.stdout, res.stderr)
    assert res.stdout == "".join(merged_lines(run_dir))
    assert SNAPSHOT_NOTICE in res.stderr


def test_logs_raw_tail_on_dead_run_matches_engine_tail_semantics(tmp_path):
    """Engine-side `?tail=N` keeps the last N non-boundary lines; the
    on-disk fallback applies the same `log_merge.apply_tail`."""
    from ralphd.log_merge import merged_lines

    registry, run_dir = _dead_run(tmp_path)

    res = _ctl(registry, "logs", "deadlogs", "--raw", "--tail", "1")

    assert res.returncode == 0, (res.stdout, res.stderr)
    assert res.stdout == "".join(merged_lines(run_dir, tail=1))


# ----------------------------------------------------------------- corners
def test_logs_single_iteration_on_dead_run_reads_that_transcript(tmp_path):
    registry, _ = _dead_run(tmp_path)

    res = _ctl(registry, "logs", "deadlogs", "--iteration", "2", "--raw",
              "--tail", "0")

    assert res.returncode == 0, (res.stdout, res.stderr)
    assert "dead worker line" in res.stdout
    assert "dead planning line" not in res.stdout
    assert SNAPSHOT_NOTICE in res.stderr


def test_logs_unknown_run_still_fails_with_run_not_found(tmp_path):
    """The fallback must not turn a typo into a silent empty success: no
    run dir means exit 3, the documented 'run not found' code."""
    registry = tmp_path / "registry"
    (registry / "runs").mkdir(parents=True)

    res = _ctl(registry, "logs", "no-such-run")

    assert res.returncode == 3, (res.stdout, res.stderr)
    assert "not found" in res.stderr


def test_logs_live_run_says_nothing_about_snapshots(tmp_path, live):
    """A reachable run's output is unchanged -- no notice on stderr."""
    run = live(run_id="livelogs", stub_env={"STUB_TASKS": "1"})
    run.wait_terminal()

    res = _ctl(run.registry, "logs", run.run_id, "--tail", "0")

    assert res.returncode == 0, (res.stdout, res.stderr)
    assert SNAPSHOT_NOTICE not in res.stderr
    assert res.stdout.strip()


# ------------------------------------------- follow: the run is not over
def _event_line(text: str) -> bytes:
    return (json.dumps({"type": "message_end",
                        "message": {"content": [{"type": "text", "text": text}]}})
            + "\n").encode()


@contextlib.contextmanager
def _engine(run_dir: Path, *, stream_end: str = "normal", slow_status: bool = False,
            backlog_end: str = "sized"):
    """A stand-in engine API for `run_dir`. A followed stream sends one line
    of backlog and one new line and then ends as `stream_end` says. Chunked:
    `normal`, or cut `between` two chunks or `inside` one. With a
    `Content-Length`: all of it (`sized`), or bytes short of it, after a line
    (`short`) or inside a character of an unfinished one (`short-inside`).
    With neither: `unframed`. The backlog a pretty follow fetches first ends as
    `backlog_end` says (`sized`, `short`, `unframed`). With `slow_status`,
    `GET /status` is not answered before the block is left."""
    release = threading.Event()
    backlog, live = _event_line("backlog line"), _event_line("live line")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _reply(self, body: bytes, end: str = "sized"):
            self.send_response(200)
            if end != "unframed":
                missing = 32 if end.startswith("short") else 0
                self.send_header("Content-Length", str(len(body) + missing))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/status":
                if slow_status:
                    release.wait(30)
                with contextlib.suppress(OSError):  # the probe has given up
                    self._reply(b"{}")
            elif "follow=true" not in self.path:
                self._reply(backlog, backlog_end)
            elif stream_end in ("sized", "short", "short-inside", "unframed"):
                half = "half \u00e9".encode()[:-1] if stream_end == "short-inside" else b""
                self._reply(backlog + live + half, stream_end)
            else:
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Connection", "close")
                self.end_headers()
                for data in (backlog, live):
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                if stream_end == "normal":
                    self.wfile.write(b"0\r\n\r\n")
                elif stream_end == "inside":
                    self.wfile.write(b"ff\r\nhalf a li")
            self.close_connection = True

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    (run_dir / "host.json").write_text(json.dumps(
        {"apiUrl": f"http://127.0.0.1:{server.server_address[1]}"}))
    seed_endpoint(run_dir.parents[1], run_dir.name, server.server_address[1])
    try:
        yield
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


def _short_probe(monkeypatch) -> None:
    from ralphd.cli import main as cli_main

    monkeypatch.setattr(cli_main, "_api_reachable",
                        functools.partial(cli_main._api_reachable, timeout=0.2))


@pytest.mark.parametrize("mode", [[], ["--raw"]], ids=["pretty", "raw"])
def test_logs_follow_follows_a_run_whose_status_probe_times_out(
        tmp_path, monkeypatch, mode):
    registry, run_dir = _dead_run(tmp_path)
    _short_probe(monkeypatch)

    with _engine(run_dir, slow_status=True):
        res = _ctl(registry, "logs", "deadlogs", "--follow", *mode)

    assert res.returncode == 0, (res.stdout, res.stderr)
    assert "live line" in res.stdout, (res.stdout, res.stderr)
    assert res.stderr == ""


def test_logs_follow_prints_the_snapshot_of_a_finished_run_that_answers_late(
        tmp_path, monkeypatch):
    registry, run_dir = _dead_run(tmp_path)
    (run_dir / "status.json").write_text(json.dumps({"state": "succeeded"}))
    _short_probe(monkeypatch)

    with _engine(run_dir, slow_status=True):
        res = _ctl(registry, "logs", "deadlogs", "--follow")

    assert res.returncode == 0, (res.stdout, res.stderr)
    assert "dead worker line" in res.stdout
    assert "nothing to follow" in res.stderr


@pytest.mark.parametrize("stream_end", ["between", "inside", "short",
                                        "short-inside", "unframed"])
@pytest.mark.parametrize("mode", [[], ["--raw"], ["--iteration", "1"]],
                         ids=["pretty", "raw", "iteration"])
def test_logs_follow_of_a_cut_stream_exits_4_and_says_so(tmp_path, mode, stream_end):
    registry, run_dir = _dead_run(tmp_path)

    with _engine(run_dir, stream_end=stream_end):
        res = _ctl(registry, "logs", "deadlogs", "--follow", *mode)

    assert res.returncode == 4, (res.stdout, res.stderr)
    assert "live line" in res.stdout, (res.stdout, res.stderr)
    assert len(res.stderr.splitlines()) == 1, res.stderr
    assert "output is incomplete" in res.stderr
    assert "connection" in res.stderr


@pytest.mark.parametrize("backlog_end", ["short", "unframed"])
@pytest.mark.parametrize("mode", [[], ["--iteration", "1"]],
                         ids=["pretty", "iteration"])
def test_logs_follow_with_a_cut_backlog_exits_4_and_says_so(tmp_path, mode, backlog_end):
    registry, run_dir = _dead_run(tmp_path)

    with _engine(run_dir, backlog_end=backlog_end):
        res = _ctl(registry, "logs", "deadlogs", "--follow", *mode)

    assert res.returncode == 4, (res.stdout, res.stderr)
    assert len(res.stderr.splitlines()) == 1, res.stderr
    assert "output is incomplete" in res.stderr


@pytest.mark.parametrize("stream_end", ["normal", "sized"])
@pytest.mark.parametrize("mode", [[], ["--raw"], ["--iteration", "1"]],
                         ids=["pretty", "raw", "iteration"])
def test_logs_follow_of_a_stream_the_engine_ends_exits_0(tmp_path, mode, stream_end):
    """Also while `status.json` still says `running`: an iteration's stream
    ends before the run does, and the run's state turns terminal late."""
    registry, run_dir = _dead_run(tmp_path)

    with _engine(run_dir, stream_end=stream_end):
        res = _ctl(registry, "logs", "deadlogs", "--follow", *mode)

    assert res.returncode == 0, (res.stdout, res.stderr)
    assert "live line" in res.stdout, (res.stdout, res.stderr)
    assert res.stderr == ""
