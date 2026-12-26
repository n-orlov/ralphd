"""`logs --follow` when an answer of the run's API is cut (PRD G.2).

A run that is over exits 0 and every complete line that arrived is shown once; a run that is going
exits 4. The answers are a chunked one without its end and one shorter than its length.
"""

from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from tests.conftest import call_ralphctl_in_process
from tests.endpoint_seed import seed_endpoint

RUN = "cutlogs"
MODES = {"pretty": [], "raw": ["--raw"], "iteration": ["--raw", "--iteration", "1"]}
FRAMINGS = ["chunked", "short"]


def _line(text: str) -> bytes:
    return (json.dumps({"type": "message_end",
                        "message": {"content": [{"type": "text", "text": text}]}},
                       ensure_ascii=False) + "\n").encode()


OLDER = [_line("first line"), _line("second line"), _line("third line")]
#: the start of a further line, cut inside its last character
HALF = _line("half é").split("é".encode())[0] + "é".encode()[:1]


def _answer(lines: list[bytes], *, framing: str, cut: bool) -> bytes:
    """The bytes of one answer that carries `lines`; a `cut` one goes on with `HALF`."""
    body = b"".join(lines) + (HALF if cut else b"")
    head = b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
    if framing == "short":
        declared = len(body) + (32 if cut else 0)
        return head + b"Content-Length: %d\r\n\r\n" % declared + body
    head += b"Transfer-Encoding: chunked\r\n\r\n"
    if not cut:
        return head + b"%x\r\n%s\r\n0\r\n\r\n" % (len(body), body)
    # the last complete line arrives inside the chunk that never ends
    first, last = b"".join(lines[:-1]), lines[-1] + HALF
    return head + b"%x\r\n%s\r\n" % (len(first), first) + b"%x\r\n%s" % (len(last) + 32, last)


@contextmanager
def _engine(registry: Path, backlog: bytes, followed: bytes):
    """A stand-in engine: `backlog` answers a log request without `follow`, `followed` one with."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            if self.path == "/status":
                self.wfile.write(_answer([b"{}"], framing="short", cut=False))
            else:
                self.wfile.write(followed if "follow=true" in self.path else backlog)
            self.close_connection = True

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    seed_endpoint(registry, RUN, server.server_address[1])
    try:
        yield
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


@pytest.fixture
def follow(tmp_path, capsys):
    """`follow(state, backlog, followed, *argv)`: `logs --follow` of a run recorded as `state`."""
    registry = tmp_path / "registry"
    run_dir = registry / "runs" / RUN
    run_dir.mkdir(parents=True)

    def run(state: str, backlog: bytes, followed: bytes, *argv: str):
        (run_dir / "status.json").write_text(json.dumps({"runId": RUN, "state": state}))
        with _engine(registry, backlog, followed):
            env = {**os.environ, "RALPHD_REGISTRY": str(registry)}
            return call_ralphctl_in_process(["logs", RUN, "--follow", *argv], env=env,
                                            capsys=capsys)

    return run


@pytest.mark.parametrize("state,code", [("succeeded", 0), ("running", 4)],
                         ids=["ended", "going"])
@pytest.mark.parametrize("framing", FRAMINGS)
@pytest.mark.parametrize("mode", MODES)
def test_a_cut_answer_exits_by_whether_the_run_is_over(follow, mode, framing, state, code):
    cut = _answer(OLDER, framing=framing, cut=True)

    res = follow(state, cut, cut, *MODES[mode])

    assert res.returncode == code, (res.stdout, res.stderr)
    if code:
        assert "output is incomplete" in res.stderr
    else:
        assert res.stderr == ""


@pytest.mark.parametrize("framing", FRAMINGS)
@pytest.mark.parametrize("mode", ["raw", "iteration"])
def test_raw_prints_each_complete_line_of_a_cut_answer_once(follow, mode, framing):
    cut = _answer(OLDER, framing=framing, cut=True)

    res = follow("succeeded", cut, cut, *MODES[mode])

    assert res.stdout.startswith(b"".join(OLDER).decode()), res.stdout
    assert res.stdout.removeprefix(b"".join(OLDER).decode()) == "", res.stdout


@pytest.mark.parametrize("framing", FRAMINGS)
@pytest.mark.parametrize("iteration", [[], ["--iteration", "1"]], ids=["job", "iteration"])
def test_pretty_renders_a_cut_backlog_with_its_tail(follow, iteration, framing):
    """The first answer of a pretty follow holds the older lines. A second request would be
    answered with the same lines again."""
    cut = _answer(OLDER, framing=framing, cut=True)

    res = follow("succeeded", cut, cut, "--tail", "2", *iteration)

    assert res.returncode == 0, (res.stdout, res.stderr)
    assert res.stdout.splitlines() == ["second line", "third line"]


@pytest.mark.parametrize("framing", FRAMINGS)
def test_pretty_shows_each_line_once_when_the_followed_answer_is_cut(follow, framing):
    whole = _answer(OLDER, framing=framing, cut=False)
    cut = _answer([*OLDER, _line("fourth line")], framing=framing, cut=True)

    res = follow("succeeded", whole, cut)

    assert res.returncode == 0, (res.stdout, res.stderr)
    assert res.stdout.splitlines() == ["first line", "second line", "third line", "fourth line"]


def test_pretty_skips_no_line_after_a_backlog_that_holds_a_unicode_line_separator(follow):
    """The follow resumes after as many lines as the backlog held, counted by newlines."""
    older = [_line("one two")]

    res = follow("succeeded", _answer(older, framing="short", cut=False),
                 _answer([*older, _line("later line")], framing="short", cut=False))

    assert res.returncode == 0, (res.stdout, res.stderr)
    assert "later line" in res.stdout
