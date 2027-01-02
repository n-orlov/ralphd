"""Task 013 (v0.23 PRD requirement A.2, #224): black-box tests for
`ralphctl rule <run-id> --file ruling.md --name <slug>`.

`rule` is the operator-facing side of `POST /rule` (engine-side semantics
-- storage, signature resolution, prompt injection -- are proven against a
real supervisor in tests/test_operator_rule_channel.py). What is tested
here is the CLI contract:

- the verb POSTs `POST /rule` with `{"text": <file contents>, "name": ...}`
  (through a stub HTTP server standing in for the engine API, addressed
  through the run's recorded `host.json` `apiUrl`, same harness as
  test_cli_retry.py/test_cli_budget.py);
- the bearer token from the run dir's `.api-token` is forwarded;
- **a bare positional ruling message is refused with a non-zero exit
  naming `--file`** -- the success criterion's own named incident (#224:
  a positional message slot has previously swallowed a ruling silently
  while `--file` was ignored) -- and this refusal never reaches the
  network at all;
- `--json` prints the engine's JSON body verbatim;
- exit codes match the other control commands: 3 unknown run, 4
  unreachable API.

`amend --reopen --file` (v0.42 B.3) is the other operator-ruling verb that
rings the engine; its CLI contract (parser combinations, the refusal naming
a task's status, the ruling file written, the engine rung once) is proven at
the end of this module against the same stub engine.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from tests.component.cli.test_cli_docker import Ctl, ctl, unix_sock
from tests.component.cli.test_cli_resume import _seed_run
from tests.endpoint_seed import seed_endpoint

__all__ = ["ctl", "unix_sock"]


class _StubEngine:
    """Minimal stand-in for the engine API: records method/path/body,
    replies with a canned status + JSON body."""

    def __init__(self, status: int, body: dict):
        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # BaseHTTPRequestHandler API name
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                outer.requests.append({
                    "method": self.command,
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "body": json.loads(raw) if raw else None,
                })
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_a):  # silence stderr noise
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


def _seed(c: Ctl, run_id: str, engine: _StubEngine | None = None,
          token: str | None = None) -> None:
    rdir, _cdir = _seed_run(c, run_id, token=token)
    meta = json.loads((rdir / "host.json").read_text())
    port = engine.port if engine is not None else 1
    meta["port"] = port
    meta["apiUrl"] = f"http://127.0.0.1:{port}"
    (rdir / "host.json").write_text(json.dumps(meta))
    seed_endpoint(rdir.parents[1], run_id, port)
    (rdir / "status.json").write_text(json.dumps({"state": "running"}))


@pytest.fixture
def engine():
    made: list[_StubEngine] = []

    def make(status: int = 202, body: dict | None = None) -> _StubEngine:
        e = _StubEngine(status, body if body is not None else {"file": "001-ruling.md"})
        made.append(e)
        return e

    yield make
    for e in made:
        e.close()


# --------------------------------------------------------------------------
def test_rule_posts_file_contents_and_exits_0(ctl: Ctl, engine, tmp_path):
    eng = engine()
    _seed(ctl, "tst-rule", eng)
    rfile = tmp_path / "ruling.md"
    rfile.write_text("These three findings are residuals; ship it.")
    res = ctl.run("rule", "tst-rule", "--file", str(rfile), "--name", "residuals")
    assert res.returncode == 0, res.stderr
    assert len(eng.requests) == 1
    req = eng.requests[0]
    assert (req["method"], req["path"]) == ("POST", "/rule")
    assert req["body"]["text"] == "These three findings are residuals; ship it."
    assert req["body"]["name"] == "residuals"
    assert "ruling recorded" in res.stdout


def test_rule_forwards_the_api_token(ctl: Ctl, engine, tmp_path):
    eng = engine()
    _seed(ctl, "tst-rule-token", eng, token="s3cret-token")
    rfile = tmp_path / "ruling.md"
    rfile.write_text("Waived.")
    res = ctl.run("rule", "tst-rule-token", "--file", str(rfile))
    assert res.returncode == 0, res.stderr
    assert eng.requests[0]["auth"] == "Bearer s3cret-token"


def test_rule_json_prints_the_engine_body(ctl: Ctl, engine, tmp_path):
    eng = engine(body={"file": "007-x.md"})
    _seed(ctl, "tst-rule-json", eng)
    rfile = tmp_path / "ruling.md"
    rfile.write_text("text")
    res = ctl.run("--json", "rule", "tst-rule-json", "--file", str(rfile))
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout) == {"file": "007-x.md"}


def test_rule_bare_positional_message_is_refused_naming_file(ctl: Ctl, engine, tmp_path):
    """The success criterion's own named incident (#224): a positional
    message slot has previously swallowed a ruling silently while `--file`
    was ignored. There must be no positional ruling-text form at all, and
    the refusal must never reach the network."""
    eng = engine()
    _seed(ctl, "tst-rule-bare", eng)
    res = ctl.run("rule", "tst-rule-bare", "some ruling text typed inline")
    assert res.returncode != 0
    assert "--file" in res.stderr or "--file" in res.stdout
    assert eng.requests == []


def test_rule_without_file_flag_is_refused_naming_file(ctl: Ctl, engine, tmp_path):
    eng = engine()
    _seed(ctl, "tst-rule-nofile", eng)
    res = ctl.run("rule", "tst-rule-nofile")
    assert res.returncode != 0
    assert "--file" in res.stderr or "--file" in res.stdout
    assert eng.requests == []


def test_rule_empty_file_is_refused_locally(ctl: Ctl, engine, tmp_path):
    eng = engine()
    _seed(ctl, "tst-rule-empty", eng)
    rfile = tmp_path / "empty.md"
    rfile.write_text("   \n")
    res = ctl.run("rule", "tst-rule-empty", "--file", str(rfile))
    assert res.returncode != 0
    assert eng.requests == []


def test_rule_unknown_run_exits_3(ctl: Ctl, tmp_path):
    rfile = tmp_path / "ruling.md"
    rfile.write_text("text")
    res = ctl.run("rule", "no-such-run", "--file", str(rfile))
    assert res.returncode == 3, res.stderr
    assert "not found" in res.stderr


def test_rule_unreachable_api_exits_4(ctl: Ctl, tmp_path):
    _seed(ctl, "tst-rule-unreachable", None)
    rfile = tmp_path / "ruling.md"
    rfile.write_text("text")
    res = ctl.run("rule", "tst-rule-unreachable", "--file", str(rfile))
    assert res.returncode == 4


# -- v0.42 B.3: `amend --reopen --file` --------------------------------------

def _tasks_doc(rdir, status: str) -> None:
    (rdir / "tasks.json").write_text(json.dumps({"tasks": [
        {"id": "014", "title": "the stuck one", "status": status,
         "successCriteria": "old criteria"}]}))


def _ruling(tmp_path, text="The replacement criteria: the thing is done."):
    f = tmp_path / "reopen-ruling.md"
    f.write_text(text)
    return f


def _amendments(c: Ctl, run_id: str) -> list:
    return sorted((c.registry / "configs" / run_id / "amendments").glob("*.md")) \
        if (c.registry / "configs" / run_id / "amendments").is_dir() else []


@pytest.mark.parametrize("status", ["failed", "petitioned"])
def test_reopen_records_the_ruling_and_rings_the_engine(
        ctl: Ctl, engine, tmp_path, status):
    eng = engine(body={"decided": []})
    _seed(ctl, "tst-reopen", eng)
    _tasks_doc(ctl.registry / "runs" / "tst-reopen", status)
    res = ctl.run("amend", "tst-reopen", "014", "--reopen",
                  "--file", str(_ruling(tmp_path)))
    assert res.returncode == 0, res.stderr
    [written] = _amendments(ctl, "tst-reopen")
    raw = written.read_text()
    assert "task: 014\nmode: reopen\n" in raw
    assert "The replacement criteria: the thing is done." in raw
    assert [(r["method"], r["path"]) for r in eng.requests] == [
        ("POST", "/reopen")]


def test_reopen_is_refused_naming_the_status_and_records_nothing(
        ctl: Ctl, engine, tmp_path):
    eng = engine()
    _seed(ctl, "tst-reopen-validated", eng)
    _tasks_doc(ctl.registry / "runs" / "tst-reopen-validated", "validated")
    res = ctl.run("amend", "tst-reopen-validated", "014", "--reopen",
                  "--file", str(_ruling(tmp_path)))
    assert res.returncode == 2
    assert "'validated'" in res.stderr and "reopen refused" in res.stderr
    assert _amendments(ctl, "tst-reopen-validated") == []
    assert eng.requests == []


def test_reopen_without_an_engine_still_records_the_ruling(ctl: Ctl, tmp_path):
    _seed(ctl, "tst-reopen-down")           # nothing listens on the port
    _tasks_doc(ctl.registry / "runs" / "tst-reopen-down", "failed")
    res = ctl.run("amend", "tst-reopen-down", "014", "--reopen",
                  "--file", str(_ruling(tmp_path)))
    assert res.returncode == 0, res.stderr
    assert len(_amendments(ctl, "tst-reopen-down")) == 1
    assert "could not be reached" in res.stdout


@pytest.mark.parametrize("extra", [
    ["--waive"], ["--status", "skipped"], ["--wave"], ["--list"],
    ["--repoint", "1", "--to", "014"], ["inline text"],
])
def test_reopen_combines_with_nothing_but_a_task_id_and_file(
        ctl: Ctl, engine, tmp_path, extra):
    eng = engine()
    _seed(ctl, "tst-reopen-combo", eng)
    _tasks_doc(ctl.registry / "runs" / "tst-reopen-combo", "failed")
    res = ctl.run("amend", "tst-reopen-combo", "014", "--reopen",
                  "--file", str(_ruling(tmp_path)), *extra)
    assert res.returncode == 2, (res.stdout, res.stderr)
    assert _amendments(ctl, "tst-reopen-combo") == []
    assert eng.requests == []


@pytest.mark.parametrize("argv", [
    ["amend", "tst-reopen-nofile", "014", "--reopen"],
    ["amend", "tst-reopen-nofile", "--reopen", "--file", "{f}"],
])
def test_reopen_needs_file_and_a_task_id(ctl: Ctl, engine, tmp_path, argv):
    eng = engine()
    _seed(ctl, "tst-reopen-nofile", eng)
    _tasks_doc(ctl.registry / "runs" / "tst-reopen-nofile", "failed")
    argv = [a.replace("{f}", str(_ruling(tmp_path))) for a in argv]
    res = ctl.run(*argv)
    assert res.returncode == 2, (res.stdout, res.stderr)
    assert _amendments(ctl, "tst-reopen-nofile") == []
    assert eng.requests == []


def test_a_plain_amend_rings_the_engine_too(ctl: Ctl, engine, tmp_path):
    eng = engine()
    _seed(ctl, "tst-amend-plain", eng)
    _tasks_doc(ctl.registry / "runs" / "tst-amend-plain", "failed")
    res = ctl.run("amend", "tst-amend-plain", "014", "--file",
                  str(_ruling(tmp_path)))
    assert res.returncode == 0, res.stderr
    [written] = _amendments(ctl, "tst-amend-plain")
    assert "mode: replace" in written.read_text()
    assert [(r["method"], r["path"]) for r in eng.requests] == [
        ("POST", "/reopen")]


# -- `answer --note-file` at the special-kind parks (v0.42 B.5) ----------------
#
# The CLI posts `POST /answer` to a stub engine that hands the body to a REAL
# supervisor's `answer` (the engine's own writer), so what is asserted is the
# whole path: the note file the operator names ends as a ruling under
# `rulings/` with `rulingFile` on the CLI's output, or the answer is refused
# (exit 5) with the park still held -- never a silent release.

class _SupervisorEngine(_StubEngine):
    def __init__(self, sup):
        from ralphd.engine import answer as answering
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                outer.requests.append({"path": self.path, "body": body})
                try:
                    status, reply = 200, sup.answer(
                        waive=body.get("waive"), accept=body.get("accept"),
                        cure_rounds=body.get("cureRounds"),
                        approaches=body.get("approaches"),
                        note=body.get("note"), note_name=body.get("name"),
                        secret_handled=bool(body.get("secretHandled")))
                except answering.AnswerRefused as exc:
                    status, reply = exc.status, {"detail": exc.message}
                payload = json.dumps(reply).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()


def _park_for_cli(tmp_path, which):
    from tests.conftest import make_supervisor
    sup = make_supervisor(
        tmp_path / "engine-run", run_id="park-cli", cfg_defaults=False,
        max_approaches=1, vigilant=False, on_complete="exit", iterations=30,
        approach=1, peer_verdict_gate=False, tasks=[
            {"id": "001", "title": "held", "status": "petitioned",
             "successCriteria": "c1"},
            {"id": "002", "title": "waits", "status": "pending",
             "dependsOn": ["001"], "successCriteria": "c2"}])
    sup.notifier = lambda text, **kw: None
    sup._now_epoch = lambda: 1_800_000_000.0
    if which == "petition_hold":
        sup._park_for_petition_hold(
            sup.run.read_tasks(), {"002": ["001"]}, ["001"])
    elif which == "verified_unchanged":
        sup._workspace_head_sha = lambda: "a" * 40
        sup._park_for_verified_unchanged(
            1, {"head": "a" * 40, "tasks": [["001", "petitioned", False]]},
            "review")
    elif which == "dead_end":
        sup._park_for_dead_end("unreachable", ["001", "002"])
    else:
        sup._commit_range_scan_hit = lambda question: None
        sup._park_for_commit_secret(None, None)
    assert sup.run.read_status()["inputQuestion"]["kind"] == which
    return sup


def _rulings_of(sup):
    rdir = sup.run.root / "rulings"
    return sorted(rdir.glob("*")) if rdir.is_dir() else []


PARK_KINDS = ["petition_hold", "verified_unchanged", "dead_end", "secret"]


def _answer_argv(which, run_id, *extra):
    return ["answer", run_id, *(["--secret-handled"] if which == "secret"
                                else []), *extra]


@pytest.mark.parametrize("which", PARK_KINDS)
def test_answer_note_file_at_a_special_park_ends_as_a_ruling_file(
        ctl: Ctl, tmp_path, which):
    sup = _park_for_cli(tmp_path, which)
    eng = _SupervisorEngine(sup)
    try:
        _seed(ctl, "tst-answer-note", eng)
        note = tmp_path / "note.md"
        note.write_text("Ruling: the operator's decision on this park.\n")
        res = ctl.run("--json", *_answer_argv(
            which, "tst-answer-note", "--note-file", str(note),
            "--name", "decision"))
    finally:
        eng.close()

    assert res.returncode == 0, (res.stdout, res.stderr)
    [ruled] = _rulings_of(sup)
    assert "decision" in ruled.name
    assert "the operator's decision" in ruled.read_text()
    assert json.loads(res.stdout)["rulingFile"] == ruled.name
    assert sup.run.read_status()["state"] == "running"


@pytest.mark.parametrize("which", PARK_KINDS)
def test_answer_note_file_human_output_names_the_ruling_file(
        ctl: Ctl, tmp_path, which):
    sup = _park_for_cli(tmp_path, which)
    eng = _SupervisorEngine(sup)
    try:
        _seed(ctl, "tst-answer-note-h", eng)
        note = tmp_path / "note.md"
        note.write_text("a ruling")
        res = ctl.run(*_answer_argv(which, "tst-answer-note-h",
                                    "--note-file", str(note)))
    finally:
        eng.close()

    assert res.returncode == 0, (res.stdout, res.stderr)
    [ruled] = _rulings_of(sup)
    assert f"recorded as ruling {ruled.name}" in res.stdout


@pytest.mark.parametrize("which", PARK_KINDS)
def test_answer_note_file_with_a_refused_answer_holds_the_park(
        ctl: Ctl, tmp_path, which):
    """The answer itself is refused (an option the park refuses, or no
    `--secret-handled`), so the note is not recorded and nothing releases."""
    sup = _park_for_cli(tmp_path, which)
    eng = _SupervisorEngine(sup)
    try:
        _seed(ctl, "tst-answer-note-r", eng)
        note = tmp_path / "note.md"
        note.write_text("a ruling that must not be dropped silently")
        argv = (["answer", "tst-answer-note-r", "--note-file", str(note)]
                + (["--waive", "F1"] if which != "secret" else []))
        res = ctl.run(*argv)
    finally:
        eng.close()

    assert res.returncode == 5, (res.stdout, res.stderr)
    assert sup.run.read_status()["state"] == "awaiting_input"
    assert not _rulings_of(sup)
