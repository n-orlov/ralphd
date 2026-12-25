"""`RALPHD_CORRELATION_ID` (PRD v0.44 E): each of the five places `ralphctl` asks a run's engine something carries
it, and an invalid value ends a command before it does anything. The hub is in
tests/component/hub/test_hub_correlation_id.py."""

from __future__ import annotations

import argparse

import pytest

from ralphd.cli import main as cli_main
from tests.docker_boundary import InProcessCtl, fake_docker_installed
from tests.other_engine import ASKED, engine_on_recorded_port, seed_own_run

VARIABLE = "RALPHD_CORRELATION_ID"
ID = "req.7_a:b-c"


@pytest.fixture
def ctl(tmp_path, capsys, monkeypatch):
    with fake_docker_installed(monkeypatch, tmp_path) as daemon:
        yield InProcessCtl(tmp_path, capsys, daemon)


@pytest.fixture
def heard(ctl, monkeypatch):
    """What the run's engine was asked, as `(method, path, correlation id)`."""
    monkeypatch.setenv("RALPHD_REGISTRY", str(ctl.registry))
    monkeypatch.delenv(VARIABLE, raising=False)
    rdir = ctl.registry / "runs" / ASKED
    seed_own_run(rdir)
    requests: list = []
    with engine_on_recorded_port(rdir, ASKED, heard=requests):
        yield requests


def test_api_carries_the_id_on_a_read_and_on_a_mutation(heard, monkeypatch):
    monkeypatch.setenv(VARIABLE, ID)

    cli_main.api(ASKED, "GET", "/status")
    cli_main.api(ASKED, "POST", "/abort", {"reason": "test"})

    assert heard == [("GET", "/status", ID), ("POST", "/abort", ID)]


def test_follow_events_carries_the_id(heard, monkeypatch):
    monkeypatch.setenv(VARIABLE, ID)

    cli_main._follow_events(argparse.Namespace(json=True), ASKED)

    assert heard == [("GET", "/events", ID)]


def test_stream_logs_carries_the_id(heard, monkeypatch):
    monkeypatch.setenv(VARIABLE, ID)

    cli_main._stream_logs(argparse.Namespace(run_id=ASKED, raw=True), "/logs?follow=true", tty=False)

    assert heard == [("GET", "/logs", ID)]


def test_engine_is_live_carries_the_id(heard, monkeypatch):
    monkeypatch.setenv(VARIABLE, ID)

    assert cli_main._engine_is_live(ASKED)

    assert heard == [("GET", "/status", ID)]


def test_api_reachable_carries_the_id(heard, monkeypatch):
    monkeypatch.setenv(VARIABLE, ID)

    assert cli_main._api_reachable(ASKED)

    assert heard == [("GET", "/status", ID)]


def test_without_the_variable_no_request_carries_a_header(heard):
    cli_main.api(ASKED, "POST", "/abort", {"reason": "test"})
    cli_main._follow_events(argparse.Namespace(json=True), ASKED)
    cli_main._stream_logs(argparse.Namespace(run_id=ASKED, raw=True), "/logs?follow=true", tty=False)
    cli_main._engine_is_live(ASKED)
    cli_main._api_reachable(ASKED)

    assert [value for _, _, value in heard] == [None] * 5, heard


def test_a_command_that_asks_through_the_hubs_helpers_sends_the_id(ctl, heard):
    res = ctl.run("steer", ASKED, "--list", env={VARIABLE: ID})

    assert res.returncode == 0, res.stderr
    assert heard == [("GET", "/steering", ID)]


INVALID = {"empty": "", "a space": "a b", "a slash": "a/b", "129 characters": "a" * 129, "not ascii": "é"}
COMMANDS = {"start": None, "stop": ("stop", ASKED, "--force"), "rm": ("rm", ASKED, "--force"),
            "abort": ("abort", ASKED), "runs": ("runs",)}


@pytest.mark.parametrize("command", list(COMMANDS))
@pytest.mark.parametrize("value", INVALID.values(), ids=INVALID.keys())
def test_an_invalid_id_ends_the_command_before_it_does_anything(ctl, heard, command, value):
    before = sorted(str(p) for p in ctl.registry.rglob("*"))
    env = {VARIABLE: value}

    res = ctl.start("r-new", env=env) if command == "start" else ctl.run(*COMMANDS[command], env=env)

    assert res.returncode == 2, res.stderr
    assert f"invalid {VARIABLE}" in res.stderr, res.stderr
    assert res.stdout == "", res.stdout
    assert ctl.recorded() == [] and heard == []
    assert sorted(str(p) for p in ctl.registry.rglob("*")) == before
