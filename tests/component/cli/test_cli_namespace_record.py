"""What a run records in its config directory about its containers (F.2): `namespace.json`, the
label prefix with the id of its newest job container, and `docker-reap.json`, the `docker_reap`
setting (A.5). One function reads the prefix back, whatever the setting is by then."""

from __future__ import annotations

import json
import shutil
import socket

import pytest
import yaml

from ralphd.cli import callbacks_register
from ralphd.cli import main as cli
from ralphd.engine.state import read_docker_reap, read_run_namespace
from tests.docker_boundary import InProcessCtl, fake_docker_installed

RUN = "r1"
IMAGE = "ralphd:test"


@pytest.fixture
def ctl(tmp_path, monkeypatch, capsys):
    with fake_docker_installed(monkeypatch, tmp_path) as fake:
        runner = InProcessCtl(tmp_path, capsys, fake)
        runner.keep_containers = True
        yield runner


@pytest.fixture
def unix_sock(tmp_path):
    """A real unix socket standing in for the host docker socket."""
    path = tmp_path / "docker.sock"
    s = socket.socket(socket.AF_UNIX)
    s.bind(str(path))
    yield path
    s.close()


def _config(ctl, **settings) -> None:
    (ctl.registry / "config.yaml").write_text(yaml.safe_dump(settings))


def _start(ctl, *argv: str, env: dict | None = None):
    res = ctl.start(RUN, "--port", "45000", "--image", IMAGE, *argv, env=env)
    assert res.returncode == 0, res.stderr
    return res


def _resume(ctl, *argv: str, env: dict | None = None, returncode: int = 0):
    for c in ctl.fake.containers:
        c.state = "exited"
    res = ctl.run("resume", RUN, "--port", "45000", "--image", IMAGE, *argv, env=env)
    assert res.returncode == returncode, res.stderr
    return res


def _record(ctl, name: str) -> dict | None:
    path = ctl.config_dir(RUN) / name
    return json.loads(path.read_text()) if path.exists() else None


def _namespace(ctl) -> dict | None:
    return _record(ctl, "namespace.json")


def _reap(ctl) -> str | None:
    record = _record(ctl, "docker-reap.json")
    return record and record["docker_reap"]


def _job_id(ctl, prefix: str = "ralphd") -> str:
    return ctl.fake.named(f"{prefix}-{RUN}").id


def _read(ctl, installation: str = "ralphd"):
    return read_run_namespace(ctl.config_dir(RUN), installation)


def _older(ctl) -> None:
    """The run as a version before these records left it."""
    (ctl.config_dir(RUN) / "namespace.json").unlink()
    (ctl.config_dir(RUN) / "docker-reap.json").unlink()


def test_start_records_before_callbacks_and_docker_run_then_the_id(ctl, tmp_path, monkeypatch):
    seen: dict[str, tuple] = {}
    register, run = callbacks_register.Launches.register, ctl.fake._run

    def spy_register(launches, *args, **kwargs):
        seen["register"] = (_namespace(ctl), _reap(ctl))
        return register(launches, *args, **kwargs)

    def spy_run(args):
        seen["run"] = (_namespace(ctl), _reap(ctl))
        return run(args)

    monkeypatch.setattr(callbacks_register.Launches, "register", spy_register)
    monkeypatch.setattr(callbacks_register.Launches, "ensure_process", lambda self: None)
    monkeypatch.setattr(ctl.fake, "_run", spy_run)
    _config(ctl, label_prefix="worker")

    _start(ctl, "--on-event", "true", env={"RALPHD_CALLBACKS_DIR": str(tmp_path / "callbacks")})

    before = ({"labelPrefix": "worker", "containerId": None}, "caller")
    assert seen == {"register": before, "run": before}
    assert _namespace(ctl) == {"labelPrefix": "worker", "containerId": _job_id(ctl, "worker")}


def test_the_id_recorded_is_the_one_of_the_cidfile(ctl, monkeypatch):
    run = ctl.fake._run

    def other_stdout(args):
        _, rc, err = run(args)
        return "something else\n", rc, err

    monkeypatch.setattr(ctl.fake, "_run", other_stdout)

    _start(ctl)

    assert _namespace(ctl)["containerId"] == _job_id(ctl)
    [argv] = ctl.of("run")
    cidfile = argv[argv.index("--cidfile") + 1]
    assert not cidfile.startswith(str(ctl.registry / "runs"))


def test_resume_records_the_new_containers_id(ctl):
    _start(ctl)
    first = _job_id(ctl)

    _resume(ctl)

    assert _job_id(ctl) != first
    assert _namespace(ctl) == {"labelPrefix": "ralphd", "containerId": _job_id(ctl)}


@pytest.mark.parametrize("docker", [False, True], ids=["no docker access", "docker access"])
@pytest.mark.parametrize("flag, filed, recorded", [
    (None, None, "caller"),
    (None, "all", "all"),
    ("all-but-kept", "all", "all-but-kept"),
    ("caller", "all", "caller"),
])
def test_docker_reap_is_the_flag_else_the_config_else_caller_and_resume_keeps_it(
        ctl, unix_sock, docker, flag, filed, recorded):
    env = {"RALPHD_DOCKER_SOCK": str(unix_sock)}
    if filed:
        _config(ctl, docker_reap=filed)
    argv = ["--docker-reap", flag] if flag else []
    argv += ["--allow-docker"] if docker else []
    # a strict value takes an image that runs the labelling proxy
    ctl.fake.image_labels[IMAGE] = {"ralphd.docker-proxy": "1"}

    _start(ctl, *argv, env=env)
    assert _reap(ctl) == recorded

    _config(ctl, docker_reap="all" if recorded != "all" else "caller")
    _resume(ctl, env=env)
    assert _reap(ctl) == recorded
    assert _record(ctl, "docker-reap.json")["setBy"] == "resume"


def test_resume_takes_a_new_docker_reap_and_keeps_it(ctl):
    _start(ctl, "--docker-reap", "all")

    _resume(ctl, "--docker-reap", "all-but-kept")
    _resume(ctl)

    assert _reap(ctl) == "all-but-kept"


def test_a_run_from_before_the_record_resumes_as_caller_and_gets_both(ctl):
    _start(ctl)
    _older(ctl)
    _config(ctl, docker_reap="all")

    _resume(ctl)

    assert _reap(ctl) == "caller"
    assert _namespace(ctl) == {"labelPrefix": "ralphd", "containerId": _job_id(ctl)}


@pytest.mark.parametrize("command", ["start", "resume"])
def test_an_unknown_docker_reap_flag_is_refused(ctl, command):
    if command == "resume":
        _start(ctl)
        ctl.forget()
        res = ctl.run("resume", RUN, "--docker-reap", "everything")
    else:
        res = ctl.start(RUN, "--docker-reap", "everything")

    assert res.returncode == 2, res.stderr
    assert "--docker-reap" in res.stderr
    assert ctl.recorded() == []


@pytest.mark.parametrize("value", ["everything", "", True, ["all"]])
def test_an_unknown_docker_reap_in_the_config_refuses_start_before_anything(ctl, value):
    _config(ctl, docker_reap=value)

    res = ctl.start(RUN, "--image", IMAGE)

    assert res.returncode == 2, res.stderr
    assert f"invalid docker_reap in {ctl.registry / 'config.yaml'}" in res.stderr
    assert not (ctl.registry / "runs").exists() and not (ctl.registry / "configs").exists()
    assert ctl.recorded() == []


def test_a_damaged_docker_reap_record_refuses_a_bare_resume_and_a_flag_settles_it(ctl):
    _start(ctl)
    path = ctl.config_dir(RUN) / "docker-reap.json"
    path.write_text("{")
    job = ctl.config_dir(RUN) / "job.yaml"
    before = _namespace(ctl), _job_id(ctl), job.read_text()

    res = _resume(ctl, "--iterations", "+5", returncode=2)

    assert str(path) in res.stderr and "--docker-reap" in res.stderr
    assert (_namespace(ctl), _job_id(ctl), job.read_text()) == before

    _resume(ctl, "--docker-reap", "all")
    assert _reap(ctl) == "all"


def test_a_resume_that_docker_refuses_leaves_both_records(ctl, monkeypatch):
    _start(ctl, "--docker-reap", "all")
    before = _namespace(ctl), _record(ctl, "docker-reap.json")
    monkeypatch.setattr(ctl.fake, "_run", lambda args: ("", 125, "docker: no"))

    _resume(ctl, "--docker-reap", "caller", returncode=1)

    assert (_namespace(ctl), _record(ctl, "docker-reap.json")) == before


# ---------------------------------------------------------------- reading the prefix

@pytest.mark.parametrize("setting", ["worker", "other", "ralphd"])
def test_a_recorded_prefix_holds_whatever_the_setting_is(ctl, setting):
    _config(ctl, label_prefix="worker")
    _start(ctl)

    got = _read(ctl, setting)

    assert (got.status, got.prefix, got.container_id) == (
        "recorded", "worker", _job_id(ctl, "worker"))


@pytest.mark.parametrize("setting, prefix", [("ralphd", "ralphd"), ("worker", None)])
def test_an_older_run_is_read_as_ralphd_only_while_the_setting_is(ctl, setting, prefix):
    _start(ctl)
    _older(ctl)

    got = _read(ctl, setting)

    assert (got.status, got.prefix) == ("older", prefix)


@pytest.mark.parametrize("setting", ["ralphd", "worker"])
def test_a_docker_reap_record_without_namespace_json_is_a_lost_prefix(ctl, setting):
    _config(ctl, label_prefix="worker")
    _start(ctl)
    (ctl.config_dir(RUN) / "namespace.json").unlink()

    got = _read(ctl, setting)

    assert (got.status, got.prefix) == ("lost", None)


@pytest.mark.parametrize("content", [
    "{", "[]", "{}", '{"labelPrefix": "my-worker", "containerId": null}',
    '{"labelPrefix": 7}', '{"labelPrefix": "worker", "containerId": 7}', None,
], ids=["cut short", "a list", "no prefix", "a hyphen", "a number", "a number as id",
        "a directory"])
@pytest.mark.parametrize("setting", ["ralphd", "worker"])
def test_an_unreadable_or_invalid_record_is_told_apart(ctl, content, setting):
    _start(ctl)
    path = ctl.config_dir(RUN) / "namespace.json"
    path.unlink()
    if content is None:
        path.mkdir()
    else:
        path.write_text(content)

    got = _read(ctl, setting)

    assert (got.status, got.prefix) == ("invalid", None)
    assert got.problem


def test_resume_launches_under_the_recorded_prefix_after_the_setting_changed(ctl):
    _config(ctl, label_prefix="worker")
    _start(ctl)
    _config(ctl, label_prefix="other")
    ctl.forget()

    _resume(ctl)

    [argv] = ctl.of("run")
    assert argv[argv.index("--name") + 1] == f"worker-{RUN}"
    assert f"worker.run={RUN}" in argv and "RALPHD_RUN_LABEL_PREFIX=worker" in argv
    assert _namespace(ctl) == {"labelPrefix": "worker", "containerId": _job_id(ctl, "worker")}


def test_a_run_started_under_the_default_stays_under_it(ctl):
    _start(ctl)
    _config(ctl, label_prefix="worker")
    ctl.forget()

    _resume(ctl)

    [argv] = ctl.of("run")
    assert argv[argv.index("--name") + 1] == f"ralphd-{RUN}"
    assert not [a for a in argv if a.startswith("RALPHD_RUN_LABEL_PREFIX")]
    assert _namespace(ctl) == {"labelPrefix": "ralphd", "containerId": _job_id(ctl)}


@pytest.mark.parametrize("state", ["lost", "older under another prefix", "invalid"])
def test_resume_guesses_no_prefix_without_the_container_and_changes_nothing(ctl, state):
    _start(ctl)
    path = ctl.config_dir(RUN) / "namespace.json"
    if state == "older under another prefix":
        _older(ctl)
    elif state == "lost":
        path.unlink()
    else:
        path.write_text("{")
    _config(ctl, label_prefix="worker")
    config = ctl.config_dir(RUN)
    before = {p.name: p.read_text() for p in config.iterdir() if p.is_file()}
    ctl.fake.containers.clear()
    ctl.forget()

    res = _resume(ctl, "--iterations", "+5", "--docker-reap", "all", returncode=5)

    assert str(path) in res.stderr and '"labelPrefix"' in res.stderr
    assert {p.name: p.read_text() for p in config.iterdir() if p.is_file()} == before
    looked = [] if state == "invalid" else [["inspect", "--type", "container", f"ralphd-{RUN}"]]
    assert ctl.recorded() == looked


# ---------------------------------------------------------------- a reused id

def test_a_start_that_reuses_an_id_replaces_both_records(ctl):
    _config(ctl, label_prefix="worker", docker_reap="all")
    _start(ctl)
    first = _namespace(ctl)
    shutil.rmtree(ctl.registry / "runs" / RUN)
    ctl.fake.containers.clear()
    _config(ctl, label_prefix="other")

    _start(ctl)

    assert _namespace(ctl) == {"labelPrefix": "other", "containerId": _job_id(ctl, "other")}
    assert _namespace(ctl)["containerId"] != first["containerId"]
    assert read_docker_reap(ctl.config_dir(RUN)) == cli.DEFAULT_DOCKER_REAP
