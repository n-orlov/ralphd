"""PRD C: a run's callbacks say `stopped` for what the host recorded of an
operator's stop, and `container_died` otherwise.

The records here are the ones `abort`, `stop`, `rm --force` and the hub's delete
write, over a fake docker and an in-process engine listener. A teardown that
removes the run is looked at once it has stopped the container, while the run's
state is still there."""

from __future__ import annotations

import types

import pytest

from ralphd.cli import callbacks_launches, callbacks_process, ui_server
from ralphd.cli import main as cli
from ralphd.cli.callbacks_launches import DockerWatch, death_reason, ensure_run_file
from ralphd.cli.callbacks_store import Run, Store
from ralphd.cli.operator_stop import write_operator_stop
from ralphd.engine.state import record_operator_termination
from tests.docker_boundary import InProcessCtl, fake_docker_installed
from tests.endpoint_seed import seed_endpoint
from tests.engine_listener import listening

RUN = "r1"


@pytest.fixture
def ctl(tmp_path, monkeypatch, capsys):
    # no background process is started, and the teardown's wait is not slept
    monkeypatch.setattr(callbacks_process, "start_process", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "time", types.SimpleNamespace(
        **{**vars(cli.time), "sleep": lambda seconds: None}))
    monkeypatch.setenv("RALPHD_CALLBACKS_DIR", str(tmp_path / "callbacks"))
    with fake_docker_installed(monkeypatch, tmp_path) as fake:
        runner = InProcessCtl(tmp_path, capsys, fake)
        runner.keep_containers = True
        monkeypatch.setenv("RALPHD_REGISTRY", str(runner.registry))
        yield runner


class Launched:
    """A started run with one launch in its run file."""

    def __init__(self, ctl: InProcessCtl, how: str = "recorded", state: str = "succeeded") -> None:
        flags = ("--on-event", "true") if how == "recorded" else ()
        res = ctl.start(RUN, *flags)
        assert res.returncode == 0, res.stderr
        self.registry = ctl.registry
        self.container = ctl.fake.containers[-1].id
        self.directory = ctl.registry / "runs" / RUN
        (self.directory / "status.json").write_text(f'{{"state": "{state}"}}')
        self.run = Run.at(ctl.registry, RUN)
        self.store = Store(ctl.tmp / "callbacks")
        if how == "inferred":  # registered for a run that was there before
            with self.store.registry() as reg:
                ensure_run_file(self.store, reg, self.run)
        assert ("take" in self.launch()) == (how == "recorded")

    def launch(self) -> dict:
        (launch,) = self.store.run_file(self.run)["launches"]
        return launch

    def found_dead(self, monkeypatch) -> str:
        """The reason the callbacks write once docker shows the container gone."""
        monkeypatch.setattr(callbacks_launches, "ask_docker",
                            lambda *args: cli.CONTAINER_EXITED)
        passed = [0.0]
        watch = DockerWatch(self.store, clock=lambda: passed[0])
        assert not watch.look(self.run, {})
        passed[0] = 60.0
        assert watch.look(self.run, {})
        return self.launch()["ending"]["reason"]


def before_removal(monkeypatch, launched: Launched) -> list[str]:
    """The reason the callbacks find between a teardown's stop and its removal."""
    found: list[str] = []
    remove = cli.remove_proxy_socket_dir

    def look(run_id):
        found.append(launched.found_dead(monkeypatch))
        return remove(run_id)

    monkeypatch.setattr(cli, "remove_proxy_socket_dir", look)
    return found


@pytest.fixture(params=["recorded", "inferred"])
def how(request):
    return request.param


def test_an_abort_reads_as_stopped(ctl, monkeypatch, how):
    launched = Launched(ctl, how, state="running")
    with listening(RUN) as engine:
        seed_endpoint(ctl.registry, RUN, engine.port, container=launched.container)
        res = ctl.run("abort", RUN)
        assert res.returncode == 0, res.stderr

    assert launched.found_dead(monkeypatch) == "stopped"


@pytest.mark.parametrize("flags, state", [((), "succeeded"), (("--force",), "running")],
                         ids=["stop", "stop-force"])
def test_a_stop_reads_as_stopped(ctl, monkeypatch, how, flags, state):
    launched = Launched(ctl, how, state=state)

    res = ctl.run("stop", RUN, *flags)

    assert res.returncode == 0, res.stderr
    assert launched.found_dead(monkeypatch) == "stopped"


def test_a_forced_removal_reads_as_stopped(ctl, monkeypatch, how):
    launched = Launched(ctl, how)
    found = before_removal(monkeypatch, launched)

    res = ctl.run("rm", RUN, "--yes", "--force")

    assert res.returncode == 0, res.stderr
    assert found == ["stopped"]


def test_the_hubs_delete_reads_as_stopped(ctl, monkeypatch, how):
    launched = Launched(ctl, how)
    found = before_removal(monkeypatch, launched)

    code, body = ui_server.delete_run(ctl.registry, RUN)

    assert code == 200, body
    assert found == ["stopped"]


# -- everything else -----------------------------------------------------------

def record_stop(launched: Launched, container: str | None) -> None:
    write_operator_stop(launched.registry / "control" / RUN, RUN, container, "stop", "by hand")


def test_a_marker_left_by_the_job_alone_reads_as_container_died(ctl, how):
    launched = Launched(ctl, how)
    record_operator_termination(launched.directory, "stop", source="cli")

    assert death_reason(launched.run, launched.launch()) == "container_died"


@pytest.mark.parametrize("named", ["a" * 64, None],
                         ids=["the launch before", "no container"])
def test_a_record_that_does_not_name_the_launchs_container_reads_as_container_died(
        ctl, how, named):
    launched = Launched(ctl, how)
    record_stop(launched, named)

    assert death_reason(launched.run, launched.launch()) == "container_died"


@pytest.mark.parametrize("named", ["the container", None], ids=["named", "no container"])
def test_a_launch_whose_container_is_not_known_reads_as_container_died(ctl, named):
    launched = Launched(ctl)
    record_stop(launched, named and launched.container)

    assert death_reason(launched.run, {**launched.launch(), "container": None}) == "container_died"
