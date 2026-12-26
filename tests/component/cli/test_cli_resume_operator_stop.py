"""A `ralphctl resume` whose new container runs ends the old operator stop (PRD C): it removes the
host's record, `operator-stop.json`, and the run directory's `operator-termination.json`, so that
`doctor --fix` recovers the run after a later crash. What cannot be removed keeps its veto."""

from __future__ import annotations

import json
import shutil
import types
from pathlib import Path

import pytest

from ralphd.cli import main as cli
from ralphd.engine import state
from tests.docker_boundary import InProcessCtl, add_job_container, fake_docker_installed

RUN = "r1"
RECORD, MARKER = "operator-stop.json", "operator-termination.json"


@pytest.fixture
def ctl(tmp_path, monkeypatch, capsys):
    # `stop` and the teardown wait for the engine to shut down: no real wait in a test
    monkeypatch.setattr(cli, "time", types.SimpleNamespace(**{**vars(cli.time), "sleep": lambda seconds: None}))
    with fake_docker_installed(monkeypatch, tmp_path) as fake:
        runner = InProcessCtl(tmp_path, capsys, fake)
        res = runner.start(RUN)
        assert res.returncode == 0, res.stderr
        _running(runner)
        yield runner


def _rdir(ctl) -> Path:
    return ctl.registry / "runs" / RUN


def _record(ctl) -> Path:
    return ctl.registry / "control" / RUN / RECORD


def _running(ctl) -> None:
    """The status of a run at work: with no container, that of a crashed one."""
    (_rdir(ctl) / "status.json").write_text(
        json.dumps({"state": "running", "schemaVersion": 1, "iterationsUsed": 3}))


def _stop(ctl, *, container: bool = True) -> None:
    """`stop --force`; no engine runs, so the marker that stays is the one `ralphctl` wrote."""
    if container:
        add_job_container(ctl.fake, ctl.registry, RUN, state="running")
    res = ctl.run("stop", RUN, "--force")
    assert res.returncode == 0, res.stderr
    assert (_record(ctl).is_file(), (_rdir(ctl) / MARKER).is_file()) == (True, True)
    held = json.loads(_record(ctl).read_text())["container"]
    assert (held is not None) == container


def _resume(ctl) -> str:
    res = ctl.run("resume", RUN)
    assert res.returncode == 0, res.stderr
    return res.stderr


def _crash_and_fix(ctl) -> dict:
    """The container is gone (the runner drops it) and the run is recorded at work."""
    _running(ctl)
    res = ctl.run("--json", "doctor", "--fix")
    assert res.stdout, res.stderr
    return json.loads(res.stdout)["autoResume"]


# ---------------------------------------------------------------- a resume that runs, and one that fails

def test_a_resume_removes_the_record_and_the_marker_once_the_container_runs(ctl, monkeypatch):
    _stop(ctl)
    there: list[tuple[bool, bool]] = []
    run = ctl.fake._run

    def running(args):
        there.append((_record(ctl).is_file(), (_rdir(ctl) / MARKER).is_file()))
        return run(args)

    monkeypatch.setattr(ctl.fake, "_run", running)

    stderr = _resume(ctl)

    assert there == [(True, True)]
    assert not _record(ctl).exists()
    assert not (_rdir(ctl) / MARKER).exists()
    assert "could not be removed" not in stderr


def test_a_resume_of_a_run_that_was_never_stopped_says_nothing(ctl):
    stderr = _resume(ctl)

    assert "could not be removed" not in stderr


def test_a_linked_marker_is_removed_and_its_target_stays(ctl, tmp_path):
    _stop(ctl)
    outside = tmp_path / "outside.json"
    shutil.move(_rdir(ctl) / MARKER, outside)
    held = outside.read_bytes()
    (_rdir(ctl) / MARKER).symlink_to(outside)

    _resume(ctl)

    assert not (_rdir(ctl) / MARKER).is_symlink()
    assert outside.read_bytes() == held


@pytest.mark.parametrize("failure", ["docker-run", "refused"])
def test_a_resume_that_fails_keeps_both(ctl, monkeypatch, failure):
    _stop(ctl)
    if failure == "docker-run":
        monkeypatch.setattr(ctl.fake, "_run", lambda args: ("", 125, "no space left on device"))
    else:
        add_job_container(ctl.fake, ctl.registry, RUN, state="running")

    res = ctl.run("resume", RUN)

    assert res.returncode != 0, res.stdout
    assert _record(ctl).is_file() and (_rdir(ctl) / MARKER).is_file()


def test_the_engine_passes_over_a_marker_removed_while_it_archives_it(tmp_path, monkeypatch):
    (tmp_path / MARKER).write_text("{}")

    def moving(src, dest):
        Path(src).unlink()
        raise FileNotFoundError(src)

    monkeypatch.setattr(state, "shutil", types.SimpleNamespace(**{**vars(shutil), "move": moving}))

    assert state.archive_operator_termination(tmp_path, 1) is None


# ---------------------------------------------------------------- stop, resume, crash, doctor --fix

@pytest.mark.parametrize("container", [True, False], ids=["marker-left", "without-a-container"])
def test_a_crash_after_a_stop_and_a_resume_is_recovered(ctl, container):
    """The fake container runs no engine, so nothing but `resume` retires the marker."""
    _stop(ctl, container=container)
    left = _crash_and_fix(ctl)
    assert [t["runId"] for t in left["operatorTerminated"]] == [RUN]
    assert left["resumed"] == []

    _resume(ctl)
    swept = _crash_and_fix(ctl)

    assert swept["resumed"] == [RUN]
    assert swept["operatorTerminated"] == []


# ---------------------------------------------------------------- a removal that fails

def _refuse_removing_the_record(monkeypatch) -> None:
    unlink = Path.unlink

    def refusing(path, *args, **kwargs):
        if path.name == RECORD:
            raise PermissionError(13, "Permission denied", str(path))
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refusing)


def _refuse_removing_the_marker(monkeypatch) -> None:
    def refusing(run_dir, name):
        raise PermissionError(13, "Permission denied", name)

    monkeypatch.setattr(cli, "remove_in_run_dir", refusing)


@pytest.mark.parametrize("kept", [MARKER, RECORD], ids=["marker", "record"])
@pytest.mark.parametrize("container", [True, False], ids=["full-id", "no-container"])
def test_what_cannot_be_removed_is_named_and_keeps_automatic_resume_off(
        ctl, monkeypatch, kept, container):
    _stop(ctl, container=container)
    refuse = _refuse_removing_the_record if kept == RECORD else _refuse_removing_the_marker
    path = _record(ctl) if kept == RECORD else _rdir(ctl) / MARKER
    with monkeypatch.context() as failing:
        refuse(failing)
        stderr = _resume(ctl)

    warnings = [line for line in stderr.splitlines() if "could not be removed" in line]
    assert len(warnings) == 1, stderr
    assert str(path) in warnings[0]
    assert "automatic resume stays off" in warnings[0]
    assert path.is_file()
    assert [_record(ctl).exists(), (_rdir(ctl) / MARKER).exists()] == [kept == RECORD, kept == MARKER]

    swept = _crash_and_fix(ctl)

    assert [t["runId"] for t in swept["operatorTerminated"]] == [RUN]
    assert swept["resumed"] == []


def test_a_leftover_that_vetoes_nothing_is_not_said_to(ctl):
    """A directory at each name is neither a record nor an operator's marker."""
    for path in (_record(ctl), _rdir(ctl) / MARKER):
        path.mkdir(parents=True)

    stderr = _resume(ctl)

    assert str(_record(ctl)) in stderr and str(_rdir(ctl) / MARKER) in stderr
    assert "stays off" not in stderr
    assert _crash_and_fix(ctl)["resumed"] == [RUN]
