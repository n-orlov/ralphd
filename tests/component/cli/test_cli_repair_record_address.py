"""`ralphctl repair <run> --record-address` records where a running job's API is (PRD A.4)."""

from __future__ import annotations

import errno
import json
import shutil
from pathlib import Path

import pytest

from ralphd.cli import callbacks_process
from ralphd.cli import main as cli
from ralphd.cli.callbacks_store import ENV_DIR
from ralphd.cli.endpoint import ENDPOINT_FILE, run_endpoint
from ralphd.engine.state import DOCKER_REAP_FILE, NAMESPACE_FILE, take_launch_lock
from tests.docker_boundary import InProcessCtl, fake_docker_installed

RUN = "rec1"
NAME = f"ralphd-{RUN}"
# unlike the address `start` publishes, so that a record that holds it came from `inspect`
_BRIDGE = {"network": "bridge", "env": ["RALPHD_BIND=127.0.0.9", "RALPHD_PORT=40009"],
           "ports": {"7777/tcp": [{"HostIp": "127.0.0.2", "HostPort": "45123"}]}}
_HOST = {"network": "host", "ports": {},
         "env": ["PATH=/usr/bin", "RALPHD_PORT=45124", "RALPHD_BIND=127.0.0.3"]}


@pytest.fixture
def ctl(tmp_path, monkeypatch, capsys):
    """A run at work that has no endpoint record, as every run has at the upgrade."""
    monkeypatch.setenv(ENV_DIR, str(tmp_path / "callbacks"))
    monkeypatch.setattr(callbacks_process, "start_process", lambda store: None)
    with fake_docker_installed(monkeypatch, tmp_path) as fake:
        runner = InProcessCtl(tmp_path, capsys, fake)
        runner.keep_containers = True
        res = runner.start(RUN)
        assert res.returncode == 0, res.stderr
        (runner.config_dir(RUN) / ENDPOINT_FILE).unlink()
        runner.forget()
        yield runner


def _script(ctl, monkeypatch, answer: dict) -> None:
    """What `docker inspect` says of the job container's network."""
    inspection = ctl.fake.inspection

    def scripted(container):
        doc = inspection(container)
        doc["Config"]["Env"] = answer["env"]
        doc["HostConfig"]["NetworkMode"] = answer["network"]
        doc["NetworkSettings"] = {"Ports": answer["ports"]}
        return doc

    monkeypatch.setattr(ctl.fake, "inspection", scripted)


def _record_address(ctl, *argv: str):
    return ctl.run("repair", RUN, "--record-address", *argv)


def _run_dir(ctl) -> Path:
    return ctl.registry / "runs" / RUN


def _files(root: Path) -> dict[str, bytes | None]:
    return {str(p.relative_to(root)): p.read_bytes() if p.is_file() else None
            for p in sorted(root.rglob("*"))}


def _namespace(ctl) -> dict:
    return json.loads((ctl.config_dir(RUN) / NAMESPACE_FILE).read_text())


def _assert_recorded(ctl, bind: str, port: int) -> None:
    endpoint, reason = run_endpoint(ctl.registry, RUN)
    assert reason is None
    assert (endpoint.container, endpoint.bind, endpoint.port) == (
        ctl.fake.named(NAME).id, bind, port)


@pytest.mark.parametrize("answer, bind, port", [
    (_BRIDGE, "127.0.0.2", 45123),
    ({**_BRIDGE, "network": "a-named-network"}, "127.0.0.2", 45123),
    (_HOST, "127.0.0.3", 45124),
    ({**_HOST, "env": ["RALPHD_BIND=[::1]", "RALPHD_PORT=45125"]}, "::1", 45125),
], ids=["bridge", "named network", "host network", "host network, bracketed IPv6"])
def test_the_address_is_the_one_in_the_answer_that_passed_the_owner_check(
        ctl, monkeypatch, answer, bind, port):
    _script(ctl, monkeypatch, answer)

    res = _record_address(ctl)

    assert res.returncode == 0, res.stderr
    _assert_recorded(ctl, bind, port)
    assert len(ctl.of("inspect")) == 1
    host = f"[{bind}]" if ":" in bind else bind
    assert f"http://{host}:{port}" in res.stdout


def test_json_output_names_the_address_and_the_container(ctl, monkeypatch):
    _script(ctl, monkeypatch, _BRIDGE)

    res = ctl.run("--json", "repair", RUN, "--record-address")

    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout) == {
        "runId": RUN, "action": "record-address", "container": ctl.fake.named(NAME).id,
        "apiUrl": "http://127.0.0.2:45123"}


def _without_record(cdir: Path) -> None:
    (cdir / NAMESPACE_FILE).unlink()
    (cdir / DOCKER_REAP_FILE).unlink(missing_ok=True)  # a run from before 0.44.0 has neither


def _rewritten(cdir: Path, container_id: str | None) -> None:
    (cdir / NAMESPACE_FILE).write_text(
        json.dumps({"labelPrefix": "ralphd", "containerId": container_id}))


@pytest.mark.parametrize("change", [
    _without_record,
    lambda cdir: _rewritten(cdir, None),
    lambda cdir: _rewritten(cdir, "0" * 64),
], ids=["no namespace record", "no id", "another id"])
def test_the_namespace_record_holds_the_id_before_the_endpoint_is_written(
        ctl, monkeypatch, change):
    change(ctl.config_dir(RUN))
    _script(ctl, monkeypatch, _BRIDGE)
    cid = ctl.fake.named(NAME).id
    seen: list[tuple] = []
    write_endpoint = cli.write_endpoint

    def endpoint(cdir, *args):
        seen.append(("namespace then", _namespace(ctl)["containerId"]))
        write_endpoint(cdir, *args)

    monkeypatch.setattr(cli, "write_endpoint", endpoint)

    res = _record_address(ctl)

    assert res.returncode == 0, res.stderr
    assert seen == [("namespace then", cid)]
    assert _namespace(ctl) == {"labelPrefix": "ralphd", "containerId": cid}
    _assert_recorded(ctl, "127.0.0.2", 45123)


@pytest.mark.parametrize("writer, name", [
    ("write_run_namespace", NAMESPACE_FILE),
    ("write_endpoint", ENDPOINT_FILE),
])
def test_a_failed_write_names_the_file_and_a_second_call_mends_it(
        ctl, monkeypatch, writer, name):
    _without_record(ctl.config_dir(RUN))
    _script(ctl, monkeypatch, _BRIDGE)
    write = getattr(cli, writer)

    def full(*args):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(cli, writer, full)
    res = _record_address(ctl)

    assert res.returncode == 2, res.stderr
    assert str(ctl.config_dir(RUN) / name) in res.stderr
    assert not (ctl.config_dir(RUN) / ENDPOINT_FILE).exists()

    monkeypatch.setattr(cli, writer, write)
    res = _record_address(ctl)

    assert res.returncode == 0, res.stderr
    _assert_recorded(ctl, "127.0.0.2", 45123)


def _refused(ctl, code: int, *argv: str, run_id: str = RUN) -> str:
    """The message of a refusal, which has written nothing."""
    before = _files(ctl.registry)
    res = ctl.run("repair", run_id, "--record-address", *argv)
    assert res.returncode == code, res.stderr
    assert _files(ctl.registry) == before
    return res.stderr


def test_a_held_launch_lock_is_not_waited_for(ctl, monkeypatch):
    _script(ctl, monkeypatch, _BRIDGE)
    waits: list[bool] = []
    take = cli.take_launch_lock

    def spy(cdir, *, wait=True):
        waits.append(wait)
        return take(cdir, wait=False)  # a test never waits for the lock

    monkeypatch.setattr(cli, "take_launch_lock", spy)

    with take_launch_lock(ctl.config_dir(RUN), wait=False):
        said = _refused(ctl, 5)

    assert "launch lock" in said
    assert waits == [False]
    assert ctl.of("inspect") == []


def _another_installations(ctl) -> None:
    """A container under the run's name that neither record nor bind ties to this registry."""
    container = ctl.fake.named(NAME)
    container.id = "1" * 64
    container.binds = ["/elsewhere/runs/x:/run/ralphd"]


def _other_label(ctl) -> None:
    ctl.fake.named(NAME).labels["ralphd.run"] = "another"


def _silent_docker(ctl) -> None:
    ctl.fake.inspect_error = "Cannot connect to the Docker daemon"


@pytest.mark.parametrize("change", [
    _another_installations,
    _other_label,
    _silent_docker,
    lambda ctl: (ctl.config_dir(RUN) / NAMESPACE_FILE).write_text("not json"),
], ids=["another installation's", "another run's label", "docker does not answer",
        "unreadable namespace record"])
def test_what_the_owner_check_refuses_exits_5(ctl, monkeypatch, change):
    _script(ctl, monkeypatch, _BRIDGE)
    change(ctl)

    _refused(ctl, 5)


def _bound(*bindings: dict) -> dict:
    return {**_BRIDGE, "ports": {"7777/tcp": list(bindings)}}


def _on_host(*env: str) -> dict:
    return {**_HOST, "env": list(env)}


@pytest.mark.parametrize("answer", [
    {**_BRIDGE, "ports": None},
    {**_BRIDGE, "ports": {"7777/tcp": None}},
    {**_BRIDGE, "ports": {"80/tcp": [{"HostIp": "127.0.0.2", "HostPort": "45123"}]}},
    _bound({"HostIp": "0.0.0.0", "HostPort": "45123"}, {"HostIp": "::", "HostPort": "45123"}),
    _bound({"HostIp": "", "HostPort": "45123"}),
    _bound({"HostIp": "127.0.0.2", "HostPort": ""}),
    _bound({"HostIp": "127.0.0.2", "HostPort": "0"}),
    _bound({"HostIp": "127.0.0.2", "HostPort": "65536"}),
    _on_host("RALPHD_BIND=127.0.0.3"),
    _on_host("RALPHD_PORT=45124"),
    _on_host("RALPHD_BIND=http://127.0.0.3", "RALPHD_PORT=45124"),
    _on_host("RALPHD_BIND=127.0.0.3", "RALPHD_PORT=4512x"),
], ids=["no ports", "port not published", "another port", "two bindings", "no host ip",
        "no host port", "port 0", "port too high", "host: no port", "host: no bind",
        "host: bind with a scheme", "host: port not a number"])
def test_an_answer_without_one_usable_address_exits_2(ctl, monkeypatch, answer):
    _without_record(ctl.config_dir(RUN))
    _script(ctl, monkeypatch, answer)

    said = _refused(ctl, 2)

    assert "no single usable address" in said


@pytest.mark.parametrize("state", ["exited", "absent"])
def test_a_container_that_is_not_running_exits_2_and_names_resume(ctl, monkeypatch, state):
    _script(ctl, monkeypatch, _BRIDGE)
    if state == "absent":
        ctl.fake.containers.clear()
    else:
        ctl.fake.named(NAME).state = state

    said = _refused(ctl, 2)

    assert "not running" in said
    assert f"`ralphctl resume {RUN}` writes the record" in said


def test_an_unknown_run_exits_3(ctl):
    assert "not found" in _refused(ctl, 3, run_id="no-such-run")


@pytest.mark.parametrize("argv", [("--set-state", "aborted"), ("--env", "KEY=VAL")],
                         ids=["--set-state", "--env"])
def test_it_is_not_combined_with_the_other_repairs(ctl, monkeypatch, argv):
    _script(ctl, monkeypatch, _BRIDGE)

    said = _refused(ctl, 2, *argv)

    assert "--record-address cannot be combined" in said
    assert ctl.of("inspect") == []


def test_it_neither_reads_nor_writes_the_run_directory(ctl, monkeypatch):
    _script(ctl, monkeypatch, _BRIDGE)
    rdir = _run_dir(ctl)
    meta = ctl.host_json(RUN)
    (rdir / "host.json").write_text(json.dumps(
        {**meta, "apiUrl": "http://api.example.invalid:1", "port": 1}))
    (rdir / "events.jsonl").unlink(missing_ok=True)
    before = _files(rdir)

    res = _record_address(ctl)

    assert res.returncode == 0, res.stderr
    _assert_recorded(ctl, "127.0.0.2", 45123)
    assert _files(rdir) == before

    shutil.rmtree(rdir)
    rdir.mkdir()  # nothing in it: no host.json, no events.jsonl
    assert _record_address(ctl).returncode == 0
    assert _files(rdir) == {}
