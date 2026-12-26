"""`ralphctl start` and `ralphctl resume` write the run's endpoint record (PRD A.1)."""

from __future__ import annotations

import errno
import json
from pathlib import Path

import pytest

from ralphd.cli import callbacks_process
from ralphd.cli import main as cli
from ralphd.cli.callbacks_store import ENV_DIR
from ralphd.cli.endpoint import ENDPOINT_FILE, run_endpoint
from ralphd.engine.state import NAMESPACE_FILE, TERMINAL_STATES
from tests.docker_boundary import InProcessCtl, fake_docker_installed

RUN = "epr1"
NAME = f"ralphd-{RUN}"
_REPAIR = f"ralphctl repair {RUN} --record-address"


@pytest.fixture
def ctl(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(ENV_DIR, str(tmp_path / "callbacks"))
    monkeypatch.setattr(callbacks_process, "start_process", lambda store: None)
    with fake_docker_installed(monkeypatch, tmp_path) as fake:
        runner = InProcessCtl(tmp_path, capsys, fake)
        runner.keep_containers = True
        yield runner


def _record(ctl) -> Path:
    return ctl.config_dir(RUN) / ENDPOINT_FILE


def _container_id(ctl) -> str:
    return ctl.fake.named(NAME).id


def _assert_endpoint_of_the_launch(ctl) -> None:
    endpoint, reason = run_endpoint(ctl.registry, RUN)
    assert reason is None
    assert endpoint.container == _container_id(ctl)
    assert (endpoint.bind, endpoint.port) == ("127.0.0.1", ctl.host_json(RUN)["port"])
    assert endpoint.url == ctl.host_json(RUN)["apiUrl"]


def _exited_run(ctl, *argv: str) -> None:
    res = ctl.start(RUN, *argv)
    assert res.returncode == 0, res.stderr
    ctl.fake.named(NAME).state = "exited"
    ctl.forget()


def _launch(ctl, how: str):
    """`start`, or `resume` of a run whose container has exited."""
    if how == "start":
        return lambda: ctl.start(RUN)
    _exited_run(ctl)
    return lambda: ctl.run("resume", RUN)


def _watch(ctl, monkeypatch) -> list[tuple]:
    """The order of `docker run` and the writes of the two records."""
    seen: list[tuple] = []
    write_namespace, write_endpoint, run = (
        cli.write_run_namespace, cli.write_endpoint, ctl.fake._run)

    def namespace(cdir, prefix, cid):
        write_namespace(cdir, prefix, cid)
        seen.append(("namespace", cid))

    def endpoint(cdir, run_id, container, bind, port):
        write_endpoint(cdir, run_id, container, bind, port)
        seen.append(("endpoint", container))

    def docker_run(args):
        seen.append(("docker run", _record(ctl).exists()))
        return run(args)

    monkeypatch.setattr(cli, "write_run_namespace", namespace)
    monkeypatch.setattr(cli, "write_endpoint", endpoint)
    monkeypatch.setattr(ctl.fake, "_run", docker_run)
    return seen


def test_start_writes_the_endpoint_record_after_the_namespace_record(ctl, monkeypatch):
    seen = _watch(ctl, monkeypatch)

    res = ctl.start(RUN)

    assert res.returncode == 0, res.stderr
    cid = _container_id(ctl)
    assert seen == [("namespace", None), ("docker run", False),
                    ("namespace", cid), ("endpoint", cid)]
    _assert_endpoint_of_the_launch(ctl)


def test_resume_removes_the_old_record_before_docker_run_and_writes_the_new_one(ctl, monkeypatch):
    _exited_run(ctl, "--port", "41001")
    assert json.loads(_record(ctl).read_text())["port"] == 41001
    seen = _watch(ctl, monkeypatch)

    res = ctl.run("resume", RUN, "--port", "41002")

    assert res.returncode == 0, res.stderr
    cid = _container_id(ctl)
    assert [s for s in seen if s != ("namespace", None)] == [
        ("docker run", False), ("namespace", cid), ("endpoint", cid)]
    assert json.loads(_record(ctl).read_text())["port"] == 41002
    _assert_endpoint_of_the_launch(ctl)


def test_resume_that_cannot_remove_the_old_record_starts_no_container(ctl):
    _exited_run(ctl)
    _record(ctl).unlink()
    _record(ctl).mkdir()  # a directory cannot be unlinked
    old = _container_id(ctl)

    res = ctl.run("resume", RUN)

    assert res.returncode == 2, res.stderr
    assert ENDPOINT_FILE in res.stderr and "no container was started" in res.stderr
    assert ctl.of("run") == [] and ctl.of("rm") == []
    assert _container_id(ctl) == old


def _break_the_write(ctl, monkeypatch) -> None:
    def refuse(*args):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(cli, "write_endpoint", refuse)


def _docker_client_writes(ctl, monkeypatch, cid: str | None) -> None:
    """What the docker client leaves in `--cidfile`: `cid`, or (None) no file."""
    run = ctl.fake._run

    def docker_run(args):
        answer = run(args)
        cidfile = Path(args[args.index("--cidfile") + 1])
        if cid is None:
            cidfile.unlink()
        else:
            cidfile.write_text(cid)
        return answer

    monkeypatch.setattr(ctl.fake, "_run", docker_run)


FAILURES = {
    "the write fails": _break_the_write,
    "no id": lambda ctl, mp: _docker_client_writes(ctl, mp, None),
    "a short id": lambda ctl, mp: _docker_client_writes(ctl, mp, "f" * 12),
}


@pytest.mark.parametrize("how", ["start", "resume"])
@pytest.mark.parametrize("failure", FAILURES)
def test_a_launch_that_cannot_record_its_endpoint_warns_once_and_keeps_running(
        ctl, monkeypatch, how, failure):
    launch = _launch(ctl, how)
    FAILURES[failure](ctl, monkeypatch)

    res = launch()

    assert res.returncode == 0, res.stderr
    assert ctl.fake.named(NAME).state == "running"
    assert not _record(ctl).exists()
    [warning] = [line for line in res.stderr.splitlines() if _REPAIR in line]
    assert warning.startswith("ralphctl: warning: ")
    assert res.stderr.count("--record-address") == 1
    assert (ctl.config_dir(RUN) / NAMESPACE_FILE).exists()


def test_resume_without_detach_cannot_follow_a_run_it_could_not_record(ctl, monkeypatch):
    _exited_run(ctl)
    _break_the_write(ctl, monkeypatch)
    monkeypatch.setattr(cli, "_follow_to_the_end", lambda *a: pytest.fail("followed"))
    (ctl.registry / "runs" / RUN / "status.json").write_text(
        json.dumps({"state": "succeeded", "verdict": "verified"}))

    res = ctl.run("resume", RUN, "--no-detach")

    assert res.returncode == 1, res.stderr
    assert "cannot follow" in res.stderr and "left running" in res.stderr
    assert ctl.fake.named(NAME).state == "running"


def test_an_ipv6_bind_is_recorded_without_its_brackets(ctl):
    res = ctl.start(RUN, "--api-bind", "[::1]", "--port", "41003")

    assert res.returncode == 0, res.stderr
    endpoint, reason = run_endpoint(ctl.registry, RUN)
    assert reason is None
    assert (endpoint.bind, endpoint.url) == ("::1", "http://[::1]:41003")


def test_rm_removes_the_endpoint_record(ctl):
    assert ENDPOINT_FILE in cli._RUN_RECORDS
    _exited_run(ctl)
    assert _record(ctl).exists()
    (ctl.registry / "runs" / RUN / "status.json").write_text(
        json.dumps({"state": sorted(TERMINAL_STATES)[0]}))
    ctl.fake.containers.clear()  # `rm` refuses a run whose container exists

    res = ctl.run("rm", RUN)

    assert res.returncode == 0, res.stderr
    assert not _record(ctl).exists()


def test_a_start_drops_the_record_a_deleted_run_of_the_id_left(ctl, monkeypatch):
    ctl.config_dir(RUN).mkdir(parents=True)
    _record(ctl).write_text("{}")
    _break_the_write(ctl, monkeypatch)

    res = ctl.start(RUN)

    assert res.returncode == 0, res.stderr
    assert not _record(ctl).exists()


def test_a_run_from_before_the_record_resumes_and_has_one(ctl):
    _exited_run(ctl)
    launch = json.loads((ctl.config_dir(RUN) / "launch.json").read_text())
    assert launch["schema"] == 1
    assert set(launch) == {"schema", "runId", "workspace", "workspaces", "image", "network",
                           "mountSources"}
    # what 0.44.0 left: a launch record and a namespace record, no endpoint record
    _record(ctl).unlink()
    assert (ctl.config_dir(RUN) / NAMESPACE_FILE).exists()

    res = ctl.run("resume", RUN)

    assert res.returncode == 0, res.stderr
    _assert_endpoint_of_the_launch(ctl)
    assert set(json.loads((ctl.config_dir(RUN) / "launch.json").read_text())) == set(launch)
