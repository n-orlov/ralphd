"""`ralphctl` asks the engine that the run's endpoint record names, and follows no redirect (PRD A.3).

Each run here has a `host.json` that names a listener which is not the engine.
"""

from __future__ import annotations

import argparse
import json
import socket
from types import SimpleNamespace

import pytest

from ralphd.cli import main as cli
from tests.endpoint_seed import seed_endpoint
from tests.engine_listener import EVENT, LOG_LINE, listening

RUN = "ask1"
TOKEN = "dummy-api-token"
CONTROL = "dummy-control-token"
NAMED = "c" * 64


def _write_run(registry, engine_port: int, decoy_url: str) -> None:
    rdir = registry / "runs" / RUN
    rdir.mkdir(parents=True)
    (rdir / "host.json").write_text(json.dumps(
        {"runId": RUN, "apiUrl": decoy_url, "container": "d" * 64}))
    control = registry / "control" / RUN
    control.mkdir(parents=True)
    (control / ".api-token").write_text(TOKEN + "\n")
    (control / ".control-token").write_text(CONTROL + "\n")
    seed_endpoint(registry, RUN, engine_port, container=NAMED)


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setenv("RALPHD_REGISTRY", str(tmp_path))
    monkeypatch.delenv("RALPHD_CORRELATION_ID", raising=False)
    monkeypatch.delenv(cli.PRINCIPAL_ENV, raising=False)
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
    with listening(RUN) as engine, listening(RUN) as decoy:
        _write_run(tmp_path, engine.port, decoy.url)
        yield SimpleNamespace(engine=engine, decoy=decoy)


def _follow():
    cli._follow_events(argparse.Namespace(json=True), RUN)


def _stream():
    cli._stream_logs(argparse.Namespace(run_id=RUN, raw=True), "/logs?follow=true", tty=False)


#: each caller of an engine: what it does, the request it makes, whether that request mutates
CALLERS = {
    "api, reading": (lambda: cli.api(RUN, "GET", "/status"), "GET", "/status", False),
    "api, mutating": (lambda: cli.api(RUN, "POST", "/pause"), "POST", "/pause", True),
    "_engine_is_live": (lambda: cli._engine_is_live(RUN), "GET", "/status", False),
    "_follow_events": (_follow, "GET", "/events", False),
    "_api_reachable": (lambda: cli._api_reachable(RUN), "GET", "/status", False),
    "_stream_logs": (_stream, "GET", "/logs", False),
}


@pytest.mark.parametrize("name", list(CALLERS))
def test_the_request_goes_to_the_recorded_endpoint_with_the_token(run, name):
    call, method, path, mutating = CALLERS[name]

    call()

    assert run.decoy.heard == []
    assert run.engine.heard == [
        (method, path, f"Bearer {TOKEN}", CONTROL if mutating else None)]


def test_the_answers_are_the_ones_of_the_recorded_engine(run, capsys):
    assert cli.api(RUN, "GET", "/status")["runId"] == RUN
    assert cli._engine_is_live(RUN)
    assert cli._api_reachable(RUN)
    _follow()
    _stream()

    printed = capsys.readouterr().out.splitlines()
    assert printed == [json.dumps(EVENT), LOG_LINE]


@pytest.fixture
def redirected(run):
    """The engine's address answers with a redirect to a second listener."""
    with listening(RUN) as second:
        run.engine.redirect = (302, second.url)
        run.second = second
        yield run


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_a_redirect_is_an_error_answer_of_api(redirected, capsys, code):
    redirected.engine.redirect = (code, redirected.second.url)

    with pytest.raises(SystemExit) as ended:
        cli.api(RUN, "GET", "/status")

    assert ended.value.code == 1
    assert f"API {code}" in capsys.readouterr().err
    assert redirected.second.heard == []


@pytest.mark.parametrize("name, exit_code, answer", [
    ("api, mutating", 1, None),
    ("_engine_is_live", None, False),
    ("_follow_events", 4, None),
    # an error answer is an answer: the follow that comes next reports it
    ("_api_reachable", None, True),
    ("_stream_logs", 4, None),
])
def test_a_redirect_is_an_error_answer_of_every_caller(redirected, capsys, name, exit_code, answer):
    call = CALLERS[name][0]

    if exit_code is None:
        assert call() is answer
    else:
        with pytest.raises(SystemExit) as ended:
            call()
        assert ended.value.code == exit_code

    assert redirected.engine.heard
    assert redirected.second.heard == []
    assert capsys.readouterr().out == ""


def test_follow_events_asks_docker_about_the_container_of_the_namespace_record(
        tmp_path, monkeypatch):
    monkeypatch.setenv("RALPHD_REGISTRY", str(tmp_path))
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
    with socket.socket() as s:  # a port nothing listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    _write_run(tmp_path, port, "http://127.0.0.1:1")
    asked = []

    def liveness(container):
        asked.append(container)
        return "exited"

    monkeypatch.setattr(cli, "_container_liveness", liveness)

    cli._follow_events(argparse.Namespace(json=True), RUN, fatal=False)

    assert asked == [NAMED]


def test_steer_list_asks_the_recorded_endpoint(run, capsys):
    cli.cmd_steer_list(argparse.Namespace(run_id=RUN, json=True))

    assert json.loads(capsys.readouterr().out)["live"] is False  # `{}` is no list
    assert run.decoy.heard == []
    assert run.engine.heard == [("GET", "/steering", f"Bearer {TOKEN}", None)]
