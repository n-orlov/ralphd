"""`RALPHD_PRINCIPAL` (PRD v0.44 D): `ralphctl` sends it with its mutating requests and stamps it on the records it
writes itself, the `budget_changes` of `job.yaml` and the header of an amendment. What the engine records for a
request that names a principal is in tests/component/engine."""

from __future__ import annotations

import json
import os
import re
import threading
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ralphd.cli import main as cli_main
from ralphd.cli import ui_server
from ralphd.engine.config import JobConfig
from ralphd.engine.state import PRINCIPAL_HEADER, amendment_entries
from tests.component.cli.test_cli_resume_launch_record import (  # noqa: F401
    NAME,
    RUN,
    _resume,
    _started,
    ctl,
)
from tests.endpoint_seed import seed_endpoint
from tests.event_wait import scaled

VARIABLE = "RALPHD_PRINCIPAL"
WHO = "Nik Example <nik@example.invalid>"
TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z")
CAPS = {"overall": {"total": {"usd": 5.0, "source": "budget"}}}

both = pytest.mark.parametrize("principal", [WHO, None], ids=["with-a-principal", "without"])


@pytest.fixture(autouse=True)
def nobody_named(monkeypatch):
    monkeypatch.delenv(VARIABLE, raising=False)


def _name(monkeypatch, principal: str | None) -> None:
    if principal is None:
        monkeypatch.delenv(VARIABLE, raising=False)
    else:
        monkeypatch.setenv(VARIABLE, principal)


@contextmanager
def _engine(ctl, run_id: str = RUN, answers: dict | None = None):
    """A stand-in engine on the run's recorded port. Yields `(method, path, principal or None)` of each request;
    `answers` gives the JSON body of a `(method, path)`, `{}` for any other."""
    heard: list = []

    class Handler(BaseHTTPRequestHandler):
        def _answer(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            path = self.path.split("?")[0]
            heard.append((self.command, path, self.headers.get(PRINCIPAL_HEADER)))
            data = json.dumps((answers or {}).get((self.command, path), {})).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _answer

        def log_message(self, *_args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    port = httpd.server_address[1]
    (ctl.registry / "runs" / run_id / "host.json").write_text(json.dumps(
        {"runId": run_id, "port": port, "apiUrl": f"http://127.0.0.1:{port}"}))
    seed_endpoint(ctl.registry, run_id, port)
    try:
        yield heard
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=10)


def _job_path(ctl):
    return ctl.config_dir(RUN) / "job.yaml"


def _job(ctl) -> dict:
    return cli_main._read_job_yaml(_job_path(ctl))


def _priced(ctl) -> None:
    """A run whose every hat has a price, which a spend cap on `total` needs."""
    (ctl.registry / "config.yaml").write_text('pricing:\n  free: ["prov/*"]\n')
    _started(ctl, "--model", "prov/model")


def _ok(res):
    assert res.returncode == 0, res.stderr
    return res


def _entry(via: str, keys: list[str], at: str) -> dict:
    assert TIMESTAMP.fullmatch(at), at
    return {"at": at, "principal": WHO, "via": via, "keys": keys}


# -- the requests -------------------------------------------------------------

@both
def test_every_mutating_request_carries_it_and_no_read_does(ctl, monkeypatch, principal):
    monkeypatch.setenv("RALPHD_REGISTRY", str(ctl.registry))
    (ctl.registry / "runs" / RUN).mkdir(parents=True)
    _name(monkeypatch, principal)
    with _engine(ctl) as heard:
        for method in ("POST", "PUT", "PATCH", "DELETE", "GET"):
            cli_main.api(RUN, method, "/x")
        _ok(ctl.run("steer", RUN, "go"))

    assert heard == [("POST", "/x", principal), ("PUT", "/x", principal), ("PATCH", "/x", principal),
                     ("DELETE", "/x", principal), ("GET", "/x", None), ("POST", "/steering", principal)]


@pytest.mark.parametrize("bad", ["", " nik", "nik ", "a" * 129, "n\tk", "n\nk", "né"],
                         ids=["empty", "leading-space", "trailing-space", "129", "a-tab", "a-newline", "non-ascii"])
def test_an_invalid_value_ends_the_command_before_it_does_anything(ctl, monkeypatch, bad):
    _started(ctl)
    monkeypatch.setenv(VARIABLE, bad)
    before = _job_path(ctl).read_bytes()
    with _engine(ctl) as heard:
        results = [ctl.run("amend", RUN, "001", "the ruling", "--force"),
                   ctl.run("budget", RUN, "--input-timeout", "30"),
                   ctl.run("steer", RUN, "go"),
                   _resume(ctl, "--iterations", "+1"),
                   ctl.start("another-run")]

    for res in results:
        assert res.returncode == 2, res.stderr
        assert VARIABLE in res.stderr, res.stderr
    assert heard == [] and ctl.recorded() == []
    assert _job_path(ctl).read_bytes() == before
    assert not (ctl.config_dir(RUN) / "amendments").exists()
    assert not (ctl.registry / "runs" / "another-run").exists()


@pytest.mark.parametrize("value", ["x", "a" * 128, "a b"], ids=["one", "128", "inner-space"])
def test_the_longest_and_the_shortest_value_are_accepted(ctl, monkeypatch, value):
    _started(ctl)
    monkeypatch.setenv(VARIABLE, value)
    with _engine(ctl) as heard:
        _ok(ctl.run("steer", RUN, "go"))

    assert heard == [("POST", "/steering", value)]


def test_the_variable_is_not_passed_into_the_job(ctl, monkeypatch):
    monkeypatch.setenv(VARIABLE, WHO)
    monkeypatch.setenv("RALPHD_OTHER_VARIABLE", "forwarded")

    start = _started(ctl, "--forward-env", "RALPHD_*", "--forward-env", VARIABLE,
                     "--env", f"{VARIABLE}=smuggled", "--llm-env", VARIABLE)
    _ok(_resume(ctl))
    [resumed] = ctl.of("run")

    for argv in (start, resumed):
        assert "RALPHD_OTHER_VARIABLE=forwarded" in argv
        assert not [a for a in argv if VARIABLE in a or WHO in a], argv


def test_the_hub_started_by_ralphctl_ui_sends_none(ctl, monkeypatch):
    _started(ctl)
    (ctl.registry / "runs" / RUN / "status.json").write_text(json.dumps({"runId": RUN, "state": "succeeded"}))
    monkeypatch.setenv(VARIABLE, WHO)
    make_server, answered = ui_server.make_server, []

    def served_once(reg, bind, _port):
        server = make_server(reg, bind, 0)
        serve_forever = server.serve_forever

        def ask_and_return():
            thread = threading.Thread(target=serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}/api/runs/{RUN}"
            try:
                for method, url, data in (("POST", f"{base}/steer", b'{"message": "go"}'), ("DELETE", base, None)):
                    req = urllib.request.Request(url, method=method, data=data)
                    with urllib.request.urlopen(req, timeout=scaled(30)) as resp:
                        answered.append(resp.status)
            finally:
                server.shutdown()
                thread.join(timeout=10)

        server.serve_forever = ask_and_return
        return server

    monkeypatch.setattr(ui_server, "make_server", served_once)
    with _engine(ctl) as heard:
        _ok(ctl.run("ui"))

    assert answered == [200, 200]
    assert {("POST", "/steering", None), ("POST", "/shutdown", None)} <= set(heard), heard
    assert {principal for _, _, principal in heard} == {None}, heard


# -- job.yaml -----------------------------------------------------------------

@both
def test_a_budget_with_a_spend_cap_and_an_input_timeout_adds_one_entry(ctl, monkeypatch, principal):
    _priced(ctl)
    before = _job(ctl)
    _name(monkeypatch, principal)
    answers = {("PATCH", "/config/budget"): {"spendCaps": CAPS, "previousSpendCaps": {},
                                             "inputTimeoutMin": 30, "previousInputTimeoutMin": 60}}
    with _engine(ctl, answers=answers):
        _ok(ctl.run("budget", RUN, "--spend", "total=5", "--input-timeout", "30"))
        written = _job(ctl)
        _ok(ctl.run("budget", RUN, "--spend", "total=5", "--input-timeout", "30"))

    changed = {**before, "spend_caps": CAPS, "input_timeout_min": 30}
    if principal is None:
        assert written == changed and _job(ctl) == changed
        assert "budget_changes" not in _job_path(ctl).read_text()
        return
    [first] = written["budget_changes"]
    assert written == {**changed, "budget_changes": [_entry("budget", ["spend_caps", "input_timeout_min"],
                                                            first["at"])]}
    assert _job(ctl)["budget_changes"][0] == first and len(_job(ctl)["budget_changes"]) == 2


@both
def test_a_spend_cap_of_a_run_with_no_container_to_tell_adds_one_entry(ctl, monkeypatch, principal):
    _priced(ctl)
    before = _job(ctl)
    _name(monkeypatch, principal)

    _ok(ctl.run("budget", RUN, "--spend", "total=5"))

    written = _job(ctl)
    assert written.pop("spend_caps")["overall"]["total"]["usd"] == 5
    if principal is not None:
        [change] = written.pop("budget_changes")
        assert change == _entry("budget", ["spend_caps"], change["at"])
    assert written == before


@both
def test_a_live_change_that_writes_no_job_yaml_adds_none(ctl, monkeypatch, principal):
    _started(ctl)
    before = _job_path(ctl).read_bytes()
    _name(monkeypatch, principal)
    with _engine(ctl, answers={("PATCH", "/config/budget"): {"iterations": 30, "previous": 25}}) as heard:
        _ok(ctl.run("budget", RUN, "+5"))

    assert heard == [("PATCH", "/config/budget", principal)]
    assert _job_path(ctl).read_bytes() == before


RESUME_FLAGS = {
    "iterations": (["--iterations", "40"], {"iterations": 40}),
    "approaches": (["--approaches", "5"], {"max_approaches": 5}),
    "timeout": (["--timeout", "7200"], {"job_timeout_s": 7200}),
    "iteration-timeout": (["--iteration-timeout", "900"], {"iteration_timeout_s": 900}),
    "rate-limit-wait": (["--rate-limit-wait", "100"], {"rate_limit_max_wait_s": 100}),
}
RESUME_FLAGS["all"] = ([a for argv, _ in RESUME_FLAGS.values() for a in argv],
                       {k: v for _, keys in RESUME_FLAGS.values() for k, v in keys.items()})


@both
@pytest.mark.parametrize("flags", list(RESUME_FLAGS))
def test_a_resume_with_a_budget_flag_adds_one_entry(ctl, monkeypatch, principal, flags):
    argv, keys = RESUME_FLAGS[flags]
    _started(ctl)
    before = _job(ctl)
    _name(monkeypatch, principal)

    _ok(_resume(ctl, *argv))

    written = _job(ctl)
    if principal is None:
        assert written == {**before, **keys}
        assert "budget_changes" not in _job_path(ctl).read_text()
        return
    [change] = written.pop("budget_changes")
    assert change == _entry("resume", list(keys), change["at"])
    assert written == {**before, **keys}


def test_a_second_resume_adds_a_second_entry_and_one_without_a_budget_flag_none(ctl, monkeypatch):
    _started(ctl)
    monkeypatch.setenv(VARIABLE, WHO)
    for argv in (["--iterations", "40"], ["--approaches", "5"], ["--dead-end", "pause"], []):
        _ok(_resume(ctl, *argv))
        ctl.fake.named(NAME).state = "exited"

    assert [change["keys"] for change in _job(ctl)["budget_changes"]] == [["iterations"], ["max_approaches"]]
    assert "dead_end" not in _job(ctl)  # accepted, without effect


# -- amendments ---------------------------------------------------------------

# each kind of `amend`: its arguments, and the record of today without `ts` and `tsEpoch`
AMENDMENTS = {
    "replacement": (["001", "the ruling"], "001-001.md", "task: 001\nmode: replace\n", "the ruling"),
    "waive": (["001", "--waive", "the ruling"], "001-001.md", "task: 001\nmode: waive\n", "the ruling"),
    "status": (["001", "--status", "skipped", "the reason"], "001-001.md",
               "task: 001\nmode: status\nstatus: skipped\n", "the reason"),
    "wave": (["--wave", "the ruling"], "001-WAVE.md", "task: WAVE\nmode: replace\n", "the ruling"),
    "reopen": (["001", "--reopen", "--file", "{file}"], "001-001.md", "task: 001\nmode: reopen\n", "the ruling"),
}


def _planned(ctl) -> None:
    rdir = ctl.registry / "runs" / RUN
    rdir.mkdir(parents=True)
    (rdir / "tasks.json").write_text(json.dumps({"tasks": [
        {"id": "001", "title": "one", "status": "petitioned"}, {"id": "002", "title": "two", "status": "pending"}]}))


def _amend(ctl, kind: str):
    ruling = ctl.tmp / "ruling.md"
    ruling.write_text("the ruling\n")
    argv = [a.format(file=ruling) for a in AMENDMENTS[kind][0]]
    return _ok(ctl.run("amend", RUN, *argv))


def _record(ctl, name: str) -> str:
    """The amendment with its two timestamps blanked."""
    text = (ctl.config_dir(RUN) / "amendments" / name).read_text()
    text, stamped = re.subn(r"^ts: \S+\ntsEpoch: [\d.]+\n", "ts: T\ntsEpoch: E\n", text, flags=re.MULTILINE)
    assert stamped == 1, text
    return text


@both
@pytest.mark.parametrize("kind", list(AMENDMENTS))
def test_each_amendment_names_the_principal_in_its_header(ctl, monkeypatch, principal, kind):
    _planned(ctl)
    _name(monkeypatch, principal)
    with _engine(ctl) as heard:
        _amend(ctl, kind)

    _, name, head, text = AMENDMENTS[kind]
    named = "" if principal is None else f"principal: {principal}\n"
    if kind != "wave":    # which is no task that the engine could apply it to
        named += "binds: task\n"
    assert _record(ctl, name) == f"{head}ts: T\ntsEpoch: E\n{named}\n{text}\n"
    assert heard == ([("POST", "/reopen", principal)] if kind == "reopen" else [])


@both
@pytest.mark.parametrize("target, new_name, task", [(["--to", "002"], "001-002.md", "002"),
                                                    (["--wave"], "001-WAVE.md", "WAVE")], ids=["to-a-task", "to-wave"])
def test_repoint_keeps_the_principal(ctl, monkeypatch, principal, target, new_name, task):
    _planned(ctl)
    _name(monkeypatch, principal)
    _amend(ctl, "replacement")
    before = _record(ctl, "001-001.md")

    monkeypatch.setenv(VARIABLE, "someone else")
    _ok(ctl.run("amend", RUN, "--repoint", "1", *target))

    moved = before.replace("task: 001\n", f"task: {task}\n")
    if task == "WAVE":
        moved = moved.replace("binds: task\n", "")
    assert _record(ctl, new_name) == moved
    assert ("principal:" in before) == (principal is not None)


# -- records of today's format ------------------------------------------------

JOB_YAML = '''run_id: "r1"
iterations: 25
max_approaches: 3
input_timeout_min: 60
spend_caps: {"overall": {"total": {"usd": 5.0, "source": "start"}}}
'''
AMENDMENT = "task: 001\nmode: waive\napproach: 1\nts: 2026-01-01T00:00:00Z\ntsEpoch: 1767225600.5\n\nthe ruling\n"


def test_a_job_yaml_and_an_amendment_of_todays_format_load_unchanged(tmp_path):
    (tmp_path / "job.yaml").write_text(JOB_YAML)
    (tmp_path / "amendments").mkdir()
    (tmp_path / "amendments" / "001-001.md").write_text(AMENDMENT)

    job = cli_main._read_job_yaml(tmp_path / "job.yaml")
    cli_main._write_job_yaml(tmp_path / "rewritten.yaml", job)
    cfg = JobConfig.load(tmp_path / "job.yaml")

    assert (tmp_path / "rewritten.yaml").read_text() == JOB_YAML
    assert (cfg.iterations, cfg.max_approaches, cfg.input_timeout_min) == (25, 3, 60)
    assert cfg.extra == {}
    assert amendment_entries(tmp_path) == [{
        "file": "001-001.md", "seq": 1, "taskId": "001", "scope": "task", "mode": "waive", "waive": True,
        "status": None, "approach": 1, "ts": "2026-01-01T00:00:00Z", "tsEpoch": 1767225600.5,
        "text": "the ruling"}]


def test_the_new_key_and_line_change_nothing_a_reader_takes(tmp_path):
    (tmp_path / "job.yaml").write_text(JOB_YAML)
    today = JobConfig.load(tmp_path / "job.yaml")
    (tmp_path / "amendments").mkdir()
    (tmp_path / "amendments" / "001-001.md").write_text(AMENDMENT)
    entries = amendment_entries(tmp_path)
    change = {"at": "2026-01-01T00:00:00Z", "principal": 'a "quoted" \\ name: {x}', "via": "budget",
              "keys": ["spend_caps"]}

    (tmp_path / "job.yaml").write_text(JOB_YAML + f"budget_changes: {json.dumps([change])}\n")
    (tmp_path / "amendments" / "001-001.md").write_text(AMENDMENT.replace("\n\n", "\nprincipal: task: 9\n\n"))
    named = JobConfig.load(tmp_path / "job.yaml")

    assert named.extra.pop("budget_changes") == [change]
    assert named == today
    assert amendment_entries(tmp_path) == entries
    assert os.listdir(tmp_path / "amendments") == ["001-001.md"]
