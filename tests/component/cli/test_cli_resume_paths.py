"""PRD v0.44 H.4: `resume` checks every host path it mounts before it changes anything and again
before the launch, and `start` and `resume` warn about a writable mount that reaches ralphd's own
records."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from tests.component.cli.test_cli_resume_choice import CHOICE, _old_run
from tests.component.cli.test_cli_resume_launch_record import (  # noqa: F401
    RUN,
    _dir,
    _launched,
    _record,
    _resume,
    _started,
    _state,
    _values,
    ctl,
)

WARNING = "can change ralphd's own records"


def _run_with_mounts(ctl, *argv: str) -> dict[str, Path]:
    """A run with a workspace, a second one inside it and a mount of the LLM wiring, whose job
    container has exited: what it mounts, by what the tests swap."""
    outer = _dir(ctl, "outer")
    inner = _dir(ctl, "outer/inner")
    keys = _dir(ctl, "keys")
    ctl.write_profile("p", {"mounts": [f"{keys}:/keys:ro", "cache:/cache"]})
    _started(ctl, "--llm", "p", "--workspace", f"{outer}:outer",
             "--workspace", f"{inner}:inner", *argv)
    return {"inner workspace": inner, "wiring source": keys,
            "run directory": ctl.registry / "runs" / RUN}


def _swap(ctl, path: Path) -> Path:
    """Move `path` away and put a symlink to it in its place."""
    moved = ctl.tmp / f"moved-{path.name}"
    path.rename(moved)
    path.symlink_to(moved)
    return moved


def _callbacks(ctl) -> dict:
    return {str(f): f.read_bytes() for f in (ctl.tmp / "callbacks").rglob("*.json")}


def _refused_before_step_2(ctl, *argv: str) -> str:
    before, asked = _state(ctl), len(ctl.fake.calls)
    res = _resume(ctl, *argv, "--iterations", "+3", "--no-allow-docker")
    assert res.returncode == 2, res.stderr
    assert "nothing was changed" in res.stderr
    assert _state(ctl) == before
    assert all(call[0] == "inspect" or call[:2] == ["image", "inspect"]
               for call in ctl.fake.calls[asked:]), ctl.fake.calls[asked:]
    return res.stderr


# -- the first check ------------------------------------------------------------

@pytest.mark.parametrize("swapped", ["inner workspace", "wiring source", "run directory"])
def test_a_mounted_path_swapped_for_a_symlink_is_refused_and_nothing_changes(ctl, swapped):
    path = _run_with_mounts(ctl, "--on-event", "true")[swapped]
    _swap(ctl, path)

    said = _refused_before_step_2(ctl)

    assert str(path) in said
    assert path.is_symlink()


@pytest.mark.parametrize("linked", ["runs", "configs", f"configs/{RUN}",
                                    f"configs/{RUN}/run-secrets", f"configs/{RUN}/record"])
def test_no_symlink_may_be_below_the_state_directory(ctl, linked):
    _started(ctl)
    path = ctl.registry / linked
    _swap(ctl, path)

    assert f"{path} is a symlink" in _refused_before_step_2(ctl)


@pytest.mark.parametrize("gone", ["inner workspace", "wiring source"])
def test_a_missing_mount_source_is_refused_and_not_created(ctl, gone):
    path = _run_with_mounts(ctl)[gone]
    shutil.rmtree(path)

    assert f"{path} does not exist" in _refused_before_step_2(ctl)
    assert not path.exists()


def test_a_wiring_source_given_as_a_symlink_may_not_point_elsewhere(ctl):
    keys, other = _dir(ctl, "keys"), _dir(ctl, "other")
    link = ctl.tmp / "keys-link"
    link.symlink_to(keys)
    ctl.write_profile("p", {"mounts": [f"{link}:/keys:ro"]})
    _started(ctl, "--llm", "p")
    link.unlink()
    link.symlink_to(other)

    assert f"not to the recorded {keys}" in _refused_before_step_2(ctl)


def test_a_launch_choice_with_a_missing_wiring_source_is_refused(ctl):
    _old_run(ctl)
    missing = ctl.tmp / "keys"
    (ctl.config_dir(RUN) / "llm-wiring.json").write_text(
        json.dumps({"mounts": [f"{missing}:/keys:ro"]}))

    assert f"{missing} does not exist" in _refused_before_step_2(ctl, *CHOICE)


# -- the second check -----------------------------------------------------------

def _between_the_checks(ctl, monkeypatch, then) -> list:
    """Call `then` when `resume` removes the old container, which is in its step 2."""
    done: list = []
    remove = ctl.fake._rm

    def answer(args):
        if not done:
            done.append(then())
        return remove(args)

    monkeypatch.setattr(ctl.fake, "_rm", answer)
    return done


@pytest.mark.parametrize("record", [True, False], ids=["record", "choice"])
@pytest.mark.parametrize("swapped", ["inner workspace", "wiring source"])
def test_a_swap_between_the_checks_is_refused_before_the_launch(ctl, monkeypatch, swapped,
                                                                record):
    paths = _run_with_mounts(ctl, "--on-event", "true")
    path = paths[swapped]
    launch = ctl.config_dir(RUN) / "launch.json"
    options = []
    if not record:
        launch.unlink()
        options = ["--workspace", f"{ctl.tmp / 'outer'}:outer",
                   "--workspace", f"{paths['inner workspace']}:inner", "--default-image"]
    written = launch.read_bytes() if record else None
    callbacks, host = _callbacks(ctl), ctl.host_json(RUN)
    assert callbacks, "the run is registered"
    done = _between_the_checks(ctl, monkeypatch, lambda: _swap(ctl, path))

    res = _resume(ctl, *options)

    assert done, "the swap came after the first check"
    assert res.returncode == 2, res.stderr
    assert str(path) in res.stderr and "no container was started" in res.stderr
    assert not ctl.of("run")
    assert (launch.read_bytes() if record else launch.exists()) == (written if record else False)
    assert _callbacks(ctl) == callbacks
    assert ctl.host_json(RUN) == host
    assert not ctl.fake.containers, "what step 2 did stays done"


def test_the_same_resume_without_a_swap_adds_the_callbacks_launch(ctl):
    _run_with_mounts(ctl, "--on-event", "true")
    callbacks = _callbacks(ctl)

    res = _resume(ctl)

    assert res.returncode == 0, res.stderr
    assert _callbacks(ctl) != callbacks


# -- the paths that work --------------------------------------------------------

def test_a_workspace_given_as_a_symlink_at_start_resumes(ctl):
    real, link = _dir(ctl, "real"), ctl.tmp / "link"
    link.symlink_to(real)
    _started(ctl, "--workspace", str(link))
    link.unlink()  # the recorded path is the resolved one

    res = _resume(ctl)

    assert res.returncode == 0, res.stderr
    assert f"{real}:/workspace" in _values(_launched(ctl), "-v")


def test_a_registry_behind_a_symlink_resumes(ctl):
    real = _dir(ctl, "real-registry")
    ctl.registry.rmdir()
    ctl.registry.symlink_to(real)
    _started(ctl, "--workspace", str(_dir(ctl, "ws")))

    res = _resume(ctl)

    assert res.returncode == 0, res.stderr
    assert ctl.of("run")


def test_a_missing_mounted_subdirectory_is_made_again(ctl):
    _started(ctl)
    subdirs = [ctl.config_dir(RUN) / name for name in ("run-secrets", "record")]
    for path in subdirs:
        shutil.rmtree(path)

    res = _resume(ctl)

    assert res.returncode == 0, res.stderr
    assert all(path.is_dir() and not path.is_symlink() for path in subdirs)


# -- the warning ----------------------------------------------------------------

def _start_and_resume(ctl, *argv: str) -> list[int]:
    """How often `start` and then `resume` warn; both succeed."""
    start = ctl.start(RUN, *argv)
    assert start.returncode == 0, start.stderr
    ctl.fake.named(f"ralphd-{RUN}").state = "exited"
    resume = _resume(ctl)
    assert resume.returncode == 0, resume.stderr
    assert WARNING not in start.stdout + resume.stdout
    return [start.stderr.count(WARNING), resume.stderr.count(WARNING)]


@pytest.mark.parametrize("reaches", [True, False], ids=["contains-the-state-dir", "beside-it"])
def test_start_and_resume_warn_once_of_a_workspace_that_contains_the_state_directory(ctl,
                                                                                    reaches):
    workspace = ctl.tmp if reaches else _dir(ctl, "ws")

    assert _start_and_resume(ctl, "--workspace", str(workspace)) == [int(reaches)] * 2


@pytest.mark.parametrize("options, warns", [("", True), (":rw", True), (":ro", False),
                                            (":ro,z", False)])
def test_a_wiring_mount_is_warned_of_unless_it_is_read_only(ctl, options, warns):
    ctl.write_profile("p", {"mounts": [f"{ctl.registry}:/state{options}", "cache:/cache"]})

    assert _start_and_resume(ctl, "--llm", "p") == [int(warns)] * 2


def test_several_such_mounts_give_one_line(ctl):
    ctl.write_profile("p", {"mounts": [f"{ctl.registry}:/state"]})

    assert _start_and_resume(ctl, "--llm", "p", "--workspace", str(ctl.tmp)) == [1, 1]


def test_a_state_directory_behind_a_symlink_counts(ctl):
    real = _dir(ctl, "holds-the-registry") / "registry"
    ctl.registry.rename(real)
    ctl.registry.symlink_to(real)

    assert _start_and_resume(ctl, "--workspace", str(real.parent)) == [1, 1]


@pytest.mark.parametrize("inside", ["", "record", "record/deeper"])
def test_a_workspace_that_is_or_lies_in_the_config_directory_is_warned_of(ctl, inside):
    _old_run(ctl)
    workspace = ctl.config_dir(RUN) / inside
    workspace.mkdir(exist_ok=True)

    res = _resume(ctl, "--workspace", str(workspace), "--default-image")

    assert res.returncode == 0, res.stderr
    assert res.stderr.count(WARNING) == 1
    assert _record(ctl)["workspace"] == str(workspace)
