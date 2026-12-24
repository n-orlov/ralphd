"""The owner check of a job container (F.3), with F.2's rule for a run whose record is missing:
`stop`, `stop --force`, `rm`, `rm --force`, `resume` and `repair` inspect the container by the
run's name once, before any engine call or write, and then act on the id they inspected.

The engine's API is recorded in the same list as docker's argv, so what came before what is an
assertion."""

from __future__ import annotations

import json
import types

import pytest
import yaml

from ralphd.cli import main as cli
from ralphd.engine.state import write_docker_reap, write_run_namespace
from tests.docker_boundary import InProcessCtl, add_job_container, fake_docker_installed, job_container_id, reap_listing
from tests.hub_inprocess import seed_run
from tests.launch_record_seed import seed_launch_record

RUN = "r1"
NAME = f"ralphd-{RUN}"
CID = job_container_id(NAME)
IMAGE = "ralphd:test"
INSPECT = ["inspect", "--type", "container", NAME]

COMMANDS = {
    "stop": ("stop", RUN),
    "stop-force": ("stop", RUN, "--force"),
    "rm": ("rm", RUN, "--yes"),
    "rm-force": ("rm", RUN, "--yes", "--force"),
    "resume": ("resume", RUN, "--port", "45000", "--image", IMAGE, "--iterations", "+5"),
}
# Those that act on a run whose own container has exited; plain `rm` then says `stop` first.
ACTING = ("stop", "stop-force", "rm-force", "resume")


@pytest.fixture
def ctl(tmp_path, monkeypatch, capsys):
    # the teardown waits a second for the engine to shut down: no real wait in a test
    monkeypatch.setattr(cli, "time", types.SimpleNamespace(**{**vars(cli.time), "sleep": lambda seconds: None}))
    with fake_docker_installed(monkeypatch, tmp_path) as fake:
        runner = InProcessCtl(tmp_path, capsys, fake)
        runner.keep_containers = True
        monkeypatch.setattr(cli, "api", lambda run_id, method, path, *a, **kw: fake.calls.append(["api", path]))
        yield runner


def _seed(ctl, state: str = "succeeded", **container):
    """A run as a version before the container records left it, with a launch record, and its
    exited job container."""
    seed_run(ctl.registry, RUN, state=state)
    seed_launch_record(ctl.registry, RUN)
    found = add_job_container(ctl.fake, ctl.registry, RUN)
    for attribute, value in container.items():
        setattr(found, attribute, value)
    return found


def _files(ctl) -> dict[str, str]:
    return {str(path.relative_to(ctl.registry)): path.read_text()
            for root in ("runs", "configs")
            for path in (ctl.registry / root).rglob("*") if path.is_file()}


def _namespace(ctl) -> dict | None:
    path = ctl.config_dir(RUN) / "namespace.json"
    return json.loads(path.read_text()) if path.exists() else None


def _prefix_setting(ctl, prefix: str) -> None:
    (ctl.registry / "config.yaml").write_text(yaml.safe_dump({"label_prefix": prefix}))


def _refused(ctl, argv, *, env: dict | None = None, code: int = 5) -> str:
    """Run `argv`, which must refuse: one inspection, no engine call, nothing written or removed."""
    before, held = _files(ctl), [(c.id, c.name, c.state) for c in ctl.fake.containers]
    ctl.forget()
    res = ctl.run(*argv, env=env)
    assert res.returncode == code, (res.stdout, res.stderr)
    assert ctl.recorded() == [INSPECT]
    assert _files(ctl) == before
    assert [(c.id, c.name, c.state) for c in ctl.fake.containers] == held
    return res.stderr


def _went_ahead(ctl, argv, cid: str = CID, *, env: dict | None = None) -> None:
    """Run `argv`, which must act: the inspection first and only once, then the inspected id."""
    ctl.forget()
    res = ctl.run(*argv, env=env)
    assert res.returncode == 0, (res.stdout, res.stderr)
    calls = ctl.recorded()
    assert calls[0] == INSPECT
    assert [a for a in calls if a[:1] == ["inspect"] and "--type" in a] == [INSPECT]
    assert [a for a in calls if a[:1] == ["rm"]] == [["rm", "-f", cid]]


FOREIGN = {
    "missing label": lambda ctl: {"labels": {}},
    "another run's label": lambda ctl: {"labels": {"ralphd.run": "r2", "ralphd.role": "job"}},
    "another registry's bind": lambda ctl: {"binds": [f"{ctl.tmp}/other/runs/{RUN}:/run/ralphd"]},
    "no bind": lambda ctl: {"binds": []},
    "the run directory bound elsewhere": lambda ctl: {"binds": [f"{ctl.registry}/runs/{RUN}:/workspace"]},
}


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("case", FOREIGN)
def test_a_container_that_fails_the_check_is_refused_and_nothing_changes(ctl, command, case):
    (ctl.tmp / "other" / "runs" / RUN).mkdir(parents=True)
    _seed(ctl, "running" if command == "stop-force" else "succeeded", **FOREIGN[case](ctl))

    stderr = _refused(ctl, COMMANDS[command])

    assert NAME in stderr and f"docker rm -f {CID[:12]}" in stderr


@pytest.mark.parametrize("state", ["running", "exited"])
@pytest.mark.parametrize("command", COMMANDS)
def test_a_foreign_container_is_refused_in_either_state(ctl, command, state):
    _seed(ctl, labels={}, state=state)

    assert "is not the container of run r1" in _refused(ctl, COMMANDS[command])


@pytest.mark.parametrize("command", COMMANDS)
def test_an_inspection_docker_cannot_answer_removes_nothing(ctl, command):
    _seed(ctl)
    ctl.fake.inspect_error = "Cannot connect to the Docker daemon. Is the docker daemon running?"

    assert "cannot tell whether the job container exists" in _refused(ctl, COMMANDS[command])


@pytest.mark.parametrize("command", ACTING)
def test_the_container_of_this_registry_is_acted_on_by_its_id(ctl, command):
    _seed(ctl)

    _went_ahead(ctl, COMMANDS[command])


@pytest.mark.parametrize("command", ACTING)
def test_a_symlinked_registry_passes(ctl, command):
    _seed(ctl)
    link = ctl.tmp / "link"
    link.symlink_to(ctl.registry)

    _went_ahead(ctl, COMMANDS[command], env={"RALPHD_REGISTRY": str(link)})


@pytest.mark.parametrize("command", ACTING)
def test_the_recorded_id_passes_with_a_bind_a_wrapper_rewrote(ctl, command):
    _seed(ctl, binds=["/rewritten/elsewhere:/run/ralphd"])
    write_run_namespace(ctl.config_dir(RUN), "ralphd", CID)

    _went_ahead(ctl, COMMANDS[command])


@pytest.mark.parametrize("command", COMMANDS)
def test_the_recorded_id_does_not_stand_in_for_the_label(ctl, command):
    _seed(ctl, labels={})
    write_run_namespace(ctl.config_dir(RUN), "ralphd", CID)

    _refused(ctl, COMMANDS[command])


def test_a_stopped_run_with_no_container_is_stopped_without_removing_by_name(ctl):
    seed_run(ctl.registry, RUN)

    res = ctl.run("stop", RUN)

    assert res.returncode == 0, res.stderr
    assert not [a for a in ctl.recorded() if a[:1] == ["rm"]]


# ---------------------------------------------------------------- F.2: a missing record

def _lose(ctl, how: str) -> None:
    if how == "lost":
        write_docker_reap(ctl.config_dir(RUN), "caller", "start")
    else:  # an older run, the installation's prefix changed since
        _prefix_setting(ctl, "worker")


MISSING = ("lost", "older under another prefix")


def _names_the_record(ctl, stderr: str) -> None:
    assert str(ctl.config_dir(RUN) / "namespace.json") in stderr
    assert '{"labelPrefix": ' in stderr and '"containerId": null}' in stderr


@pytest.mark.parametrize("how", MISSING)
@pytest.mark.parametrize("command", ACTING)
def test_a_run_without_its_record_goes_ahead_on_its_own_container(ctl, command, how):
    _seed(ctl)
    _lose(ctl, how)

    _went_ahead(ctl, COMMANDS[command])

    if command == "rm-force":
        assert not ctl.config_dir(RUN).exists()
    else:
        record = _namespace(ctl)
        assert record["labelPrefix"] == "ralphd" and record["containerId"]


@pytest.mark.parametrize("how", MISSING)
def test_the_record_is_written_before_resume_removes_the_container(ctl, monkeypatch, how):
    _seed(ctl)
    _lose(ctl, how)
    monkeypatch.setattr(ctl.fake, "_run", lambda args: ("", 125, "docker: no"))

    res = ctl.run(*COMMANDS["resume"])

    assert res.returncode == 1, res.stderr
    assert _namespace(ctl) == {"labelPrefix": "ralphd", "containerId": CID}


@pytest.mark.parametrize("how", MISSING)
@pytest.mark.parametrize("command", COMMANDS)
def test_a_run_without_its_record_and_without_its_container_is_refused(ctl, command, how):
    _seed(ctl)
    ctl.fake.containers.clear()
    _lose(ctl, how)

    _names_the_record(ctl, _refused(ctl, COMMANDS[command]))


@pytest.mark.parametrize("how", MISSING)
@pytest.mark.parametrize("command", COMMANDS)
def test_a_run_without_its_record_whose_container_fails_is_refused(ctl, command, how):
    _seed(ctl, binds=[])
    _lose(ctl, how)

    _names_the_record(ctl, _refused(ctl, COMMANDS[command]))


@pytest.mark.parametrize("how", MISSING)
def test_a_run_without_its_record_and_no_answer_from_docker_is_refused(ctl, how):
    _seed(ctl)
    _lose(ctl, how)
    ctl.fake.inspect_error = "permission denied"

    _names_the_record(ctl, _refused(ctl, COMMANDS["rm-force"]))


@pytest.mark.parametrize("command", COMMANDS)
def test_a_record_that_cannot_be_read_refuses_without_asking_docker(ctl, command):
    _seed(ctl)
    (ctl.config_dir(RUN) / "namespace.json").write_text("{")
    before = _files(ctl)
    ctl.forget()

    res = ctl.run(*COMMANDS[command])

    assert res.returncode == 5, res.stderr
    _names_the_record(ctl, res.stderr)
    assert ctl.recorded() == [] and _files(ctl) == before


def test_the_run_is_reaped_under_its_own_prefix_not_the_installations(ctl):
    seed_run(ctl.registry, RUN)
    add_job_container(ctl.fake, ctl.registry, RUN, prefix="worker")
    write_run_namespace(ctl.config_dir(RUN), "worker", None)
    theirs = ctl.fake.add_container("ralphd-theirs", labels={"ralphd.run": RUN})

    res = ctl.run("stop", RUN)

    assert res.returncode == 0, res.stderr
    assert [c.id for c in ctl.fake.containers] == [theirs.id]
    # one listing for the check, one for the reap
    assert [a for a in ctl.recorded() if a[:1] == ["ps"]] == [reap_listing(RUN, "worker")] * 2


# ---------------------------------------------------------------- an id the registry does not hold

def _unknown(ctl, **container):
    """A job container whose run directory is not in the registry."""
    found = add_job_container(ctl.fake, ctl.registry, RUN)
    for attribute, value in container.items():
        setattr(found, attribute, value)


@pytest.mark.parametrize("prefix", [None, "worker"])
@pytest.mark.parametrize("argv", [COMMANDS["stop"], COMMANDS["stop-force"]], ids=["stop", "stop-force"])
def test_stop_of_an_unknown_id_with_no_container_is_run_not_found(ctl, argv, prefix):
    if prefix:
        _prefix_setting(ctl, prefix)
    ctl.forget()

    res = ctl.run(*argv)

    assert res.returncode == 3, res.stderr
    assert "not found" in res.stderr
    assert ctl.recorded() == [["inspect", "--type", "container", f"{prefix or 'ralphd'}-{RUN}"]]


@pytest.mark.parametrize("argv", [COMMANDS["stop"], COMMANDS["stop-force"]], ids=["stop", "stop-force"])
def test_stop_of_an_unknown_id_refuses_a_foreign_container(ctl, argv):
    _unknown(ctl, binds=[f"/elsewhere/runs/{RUN}:/run/ralphd"])

    _refused(ctl, argv)


def test_stop_of_an_unknown_id_on_this_registrys_container_behaves_as_before(ctl):
    _unknown(ctl)

    res = ctl.run("stop", RUN)

    assert res.returncode == 5 and "job still running" in res.stderr
    _went_ahead(ctl, COMMANDS["stop-force"])


# ---------------------------------------------------------------- repair

@pytest.mark.parametrize("state", ["running", "exited"])
def test_repair_refuses_a_name_another_installation_holds(ctl, state):
    _seed(ctl, binds=[f"/elsewhere/runs/{RUN}:/run/ralphd"], state=state)

    stderr = _refused(ctl, ("repair", RUN, "--set-state", "aborted"))

    assert "is not the container of run r1" in stderr


def test_repair_works_on_a_run_whose_own_container_has_exited_and_removes_nothing(ctl):
    _seed(ctl)
    ctl.forget()

    res = ctl.run("repair", RUN, "--set-state", "aborted")

    assert res.returncode == 0, res.stderr
    assert not [a for a in ctl.recorded() if a[:1] == ["rm"]]
    assert _namespace(ctl) is None
