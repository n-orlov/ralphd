"""What `ralphctl` does with a run that has no endpoint (PRD A.3): no request, no token read.

The run's `host.json` names a listener, which no command here asks.
"""

from __future__ import annotations

import builtins
import io
import json
import os
from types import SimpleNamespace

import pytest

from ralphd.cli import callbacks_process
from ralphd.cli.callbacks_store import ENV_DIR
from ralphd.cli.endpoint import ENDPOINT_FILE, INVALID, MISSING, STALE, write_endpoint
from ralphd.engine.state import write_run_namespace
from tests.docker_boundary import (
    InProcessCtl,
    add_job_container,
    fake_docker_installed,
)
from tests.engine_listener import listening

RUN = "lost1"
TOKEN_FILES = (".api-token", ".control-token")
LOG_TEXT = "the transcript on disk"


@pytest.fixture
def ctl(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(ENV_DIR, str(tmp_path / "callbacks"))
    monkeypatch.setattr(callbacks_process, "start_process", lambda store: None)
    with fake_docker_installed(monkeypatch, tmp_path) as fake:
        yield InProcessCtl(tmp_path, capsys, fake)


@pytest.fixture
def run(ctl):
    """A run at work whose records are a namespace record and nothing else."""
    rdir = ctl.registry / "runs" / RUN
    iteration = rdir / "iterations" / "0001"
    iteration.mkdir(parents=True)
    (iteration / "meta.json").write_text(json.dumps({"number": 1, "phase": "worker"}))
    (iteration / "output.jsonl").write_text(json.dumps(
        {"type": "message_end", "message": {
            "role": "assistant", "content": [{"type": "text", "text": LOG_TEXT}]}}) + "\n")
    (rdir / "status.json").write_text(json.dumps(
        {"runId": RUN, "state": "running", "phase": "worker", "iterationsUsed": 1}))
    (rdir / "tasks.json").write_text(json.dumps(
        {"tasks": [{"id": "001", "title": "the task on disk", "status": "pending"}]}))
    control = ctl.registry / "control" / RUN
    control.mkdir(parents=True)
    for name in TOKEN_FILES:
        (control / name).write_text("dummy-token\n")
    cdir = ctl.config_dir(RUN)
    cdir.mkdir(parents=True)
    write_run_namespace(cdir, "ralphd", "c" * 64)
    with listening(RUN) as decoy:
        (rdir / "host.json").write_text(json.dumps({"runId": RUN, "apiUrl": decoy.url}))
        yield SimpleNamespace(cdir=cdir, decoy=decoy)


def _lose(run, reason: str) -> None:
    if reason == INVALID:
        (run.cdir / ENDPOINT_FILE).write_text("{")
    elif reason == STALE:
        write_endpoint(run.cdir, RUN, "e" * 64, "127.0.0.1", run.decoy.port)


@pytest.fixture
def opened(monkeypatch):
    """The name of every file the command opens."""
    names: list[str] = []

    def recording(real):
        def opening(path, *args, **kwargs):
            names.append(os.path.basename(str(path)))
            return real(path, *args, **kwargs)
        return opening

    for module in (io, builtins, os):
        monkeypatch.setattr(module, "open", recording(module.open))
    return names


def _say(reason: str) -> str:
    return f"endpoint record is {reason}"


REASONS = [MISSING, INVALID, STALE]


@pytest.mark.parametrize("reason", REASONS)
@pytest.mark.parametrize("command", [("pause", RUN), ("skills", RUN, "ls")],
                         ids=["a mutating command", "a reading command with no fallback"])
def test_a_command_without_a_fallback_exits_4_and_names_the_way_out(
        ctl, run, opened, reason, command):
    _lose(run, reason)

    res = ctl.run(*command)

    assert res.returncode == 4, (res.stdout, res.stderr)
    assert _say(reason) in res.stderr
    assert f"ralphctl repair {RUN} --record-address" in res.stderr
    assert not set(TOKEN_FILES) & set(opened)
    assert run.decoy.heard == []


@pytest.mark.parametrize("reason", REASONS)
@pytest.mark.parametrize("command, shown", [
    (("status", RUN), "running"),
    (("tasks", RUN), "the task on disk"),
    (("logs", RUN), LOG_TEXT),
    (("steer", RUN, "--list"), "no steering"),
], ids=["status", "tasks", "logs", "steer --list"])
def test_a_command_with_a_fallback_uses_it_and_says_why_in_one_line(
        ctl, run, opened, reason, command, shown):
    _lose(run, reason)

    res = ctl.run(*command)

    assert res.returncode == 0, (res.stdout, res.stderr)
    assert shown in res.stdout
    assert [_say(reason) in line for line in res.stderr.splitlines()].count(True) == 1, res.stderr
    assert not set(TOKEN_FILES) & set(opened)
    assert run.decoy.heard == []


def test_the_token_files_are_among_the_opened_ones_when_a_request_is_made(ctl, run, opened):
    """What the assertions above rest on: a token read shows up in `opened`."""
    write_endpoint(run.cdir, RUN, "c" * 64, "127.0.0.1", run.decoy.port)

    res = ctl.run("pause", RUN)

    assert res.returncode == 0, res.stderr
    assert set(TOKEN_FILES) <= set(opened)


def test_a_mutating_command_reaches_the_engine_once_the_address_is_recorded(
        ctl, monkeypatch):
    ctl.keep_containers = True
    started = ctl.start(RUN)
    assert started.returncode == 0, started.stderr
    (ctl.config_dir(RUN) / ENDPOINT_FILE).unlink()
    with listening(RUN) as engine:
        inspection = ctl.fake.inspection

        def published(container):
            doc = inspection(container)
            doc["HostConfig"]["NetworkMode"] = "bridge"
            doc["NetworkSettings"] = {"Ports": {"7777/tcp": [
                {"HostIp": "127.0.0.1", "HostPort": str(engine.port)}]}}
            return doc

        monkeypatch.setattr(ctl.fake, "inspection", published)
        before = ctl.run("pause", RUN)
        assert before.returncode == 4, before.stderr
        assert engine.heard == []

        repaired = ctl.run("repair", RUN, "--record-address")
        assert repaired.returncode == 0, repaired.stderr
        res = ctl.run("pause", RUN)

    assert res.returncode == 0, res.stderr
    token = (ctl.registry / "control" / RUN / ".control-token").read_text().strip()
    assert [(method, path, control) for method, path, _, control in engine.heard] == [
        ("POST", "/pause", token)]


# -- teardown: every gate stays, no request goes out, the inspected container is removed
def _job(ctl, run, state: str = "running"):
    """The run's job container, and its recorded state."""
    status = ctl.registry / "runs" / RUN / "status.json"
    status.write_text(json.dumps({**json.loads(status.read_text()), "state": state}))
    return add_job_container(ctl.fake, ctl.registry, RUN, state="running")


@pytest.mark.parametrize("reason", REASONS)
@pytest.mark.parametrize("command, state", [
    (("stop", RUN, "--force"), "running"),
    (("rm", RUN, "--force", "--yes"), "succeeded"),
], ids=["stop --force", "rm --force"])
def test_a_teardown_asks_no_engine_and_removes_the_inspected_container(
        ctl, run, opened, reason, command, state):
    _lose(run, reason)
    job = _job(ctl, run, state)

    res = ctl.run(*command)

    assert res.returncode == 0, (res.stdout, res.stderr)
    assert ctl.of("rm") == [["rm", "-f", job.id]]
    assert "endpoint" not in res.stderr
    assert run.decoy.heard == []
    assert not set(TOKEN_FILES) & set(opened)


def _nested_job(ctl) -> None:
    """A second container of this run with the role `job`, from another state directory."""
    ctl.fake.add_container("nested", cid="nested",
                           labels={"ralphd.run": RUN, "ralphd.role": "job"})


@pytest.mark.parametrize("gate, command, state, said", [
    ("at work", ("stop", RUN), "running", "job still running"),
    ("at work", ("rm", RUN, "--force", "--yes"), "running", "job still running"),
    ("owner", ("stop", RUN, "--force"), "running", "is not the container of run"),
    ("owner", ("rm", RUN, "--force", "--yes"), "succeeded", "is not the container of run"),
    ("reap", ("stop", RUN, "--force"), "running", "has the role job"),
    ("reap", ("rm", RUN, "--force", "--yes"), "succeeded", "has the role job"),
])
def test_a_teardown_keeps_its_gates(ctl, run, gate, command, state, said):
    job = _job(ctl, run, state)
    if gate == "owner":
        job.labels = {}
    if gate == "reap":
        _nested_job(ctl)
    held = [c.id for c in ctl.fake.containers]

    res = ctl.run(*command)

    assert res.returncode == 5, (res.stdout, res.stderr)
    assert said in res.stderr
    assert [c.id for c in ctl.fake.containers] == held
    assert (ctl.registry / "runs" / RUN).is_dir()
    assert run.decoy.heard == []


# -- a ruling is recorded on disk; only the courtesy call is left out
@pytest.mark.parametrize("ruling", [
    ("001", "the replacement criteria"),
    ("001", "--status", "skipped", "no longer wanted"),
    ("001", "--reopen", "--file", "RULING"),
], ids=["replacement", "status", "reopen"])
def test_an_amendment_is_recorded_and_exits_0(ctl, run, opened, tmp_path, ruling):
    ruling_file = tmp_path / "ruling.md"
    ruling_file.write_text("the replacement criteria\n")
    (ctl.registry / "runs" / RUN / "tasks.json").write_text(json.dumps(
        {"tasks": [{"id": "001", "title": "the task on disk", "status": "petitioned"}]}))

    res = ctl.run("amend", RUN, *(str(ruling_file) if a == "RULING" else a for a in ruling))

    assert res.returncode == 0, (res.stdout, res.stderr)
    assert len(list((run.cdir / "amendments").glob("001-*.md"))) == 1
    assert run.decoy.heard == []
    assert not set(TOKEN_FILES) & set(opened)


# -- following: as when nothing answers, with the reason
@pytest.mark.parametrize("reason", REASONS)
@pytest.mark.parametrize("raw", [(), ("--raw",)], ids=["pretty", "raw"])
def test_logs_follow_prints_the_snapshot_and_says_why(ctl, run, opened, reason, raw):
    _lose(run, reason)

    res = ctl.run("logs", RUN, "--follow", *raw)

    assert res.returncode == 0, (res.stdout, res.stderr)
    assert LOG_TEXT in res.stdout
    assert _say(reason) in res.stderr
    assert "nothing to follow" in res.stderr
    assert run.decoy.heard == []
    assert not set(TOKEN_FILES) & set(opened)


@pytest.mark.parametrize("reason", REASONS)
def test_watch_exits_4_and_says_why(ctl, run, opened, reason):
    _lose(run, reason)

    res = ctl.run("watch", RUN)

    assert res.returncode == 4, (res.stdout, res.stderr)
    assert "could not connect to event stream" in res.stderr
    assert _say(reason) in res.stderr
    assert run.decoy.heard == []
    assert not set(TOKEN_FILES) & set(opened)
