"""Automatic resume (`doctor --fix`) runs H.2's step 1 of `resume` before its crash-loop guard
(H.3): it mounts what the launch record says, and a run that step 1 refuses is reported with the
exit code and the command to run, with nothing of it changed and no attempt counted. The last test
is H.5's: no command starts, mounts, replaces or removes anything because of `host.json`."""

from __future__ import annotations

import json

import pytest

from ralphd.cli import image as cli_image
from tests.component.cli.test_cli_resume_choice import SPOILED
from tests.component.cli.test_cli_resume_launch_record import (  # noqa: F401
    FORGED,
    NAME,
    RUN,
    _another_installations_container,
    _dir,
    _forge_host_json,
    _record,
    _started,
    _state,
    _values,
    _workspaces,
    ctl,
)
from tests.component.cli.test_cli_resume_paths import _between_the_checks, _run_with_mounts, _swap

CHOICE_NEEDED = "(--workspace DIR[:NAME] ... | --no-workspace) (--image REF | --default-image)"
# a guard that has used its attempts: asked, it would write that it gives up
SPENT = {"attempts": 5, "lastAt": "2026-01-01T00:00:00Z", "maxAttempts": 5, "gaveUp": False}


def _guard(ctl):
    return ctl.registry / "runs" / RUN / "auto-resume.json"


def _dangling(ctl) -> None:
    """The run is recorded running and its container has exited."""
    (ctl.registry / "runs" / RUN / "status.json").write_text(
        json.dumps({"state": "running", "iterationsUsed": 3}))


def _launches(ctl) -> list[list[str]]:
    """The job containers' `docker run`s: `doctor`'s own probes are `run --rm`."""
    return [a for a in ctl.of("run") if a[1] == "-d"]


def _launched_one(ctl) -> list[str]:
    [argv] = _launches(ctl)
    return argv


def _changing(calls: list[list[str]]) -> list[list[str]]:
    return [a for a in calls
            if a[:2] == ["run", "-d"] or a[0] in ("start", "stop", "kill", "rm", "build")]


def _sweep(ctl) -> tuple[dict, int]:
    res = ctl.run("--json", "doctor", "--fix")
    assert res.stdout, res.stderr
    return json.loads(res.stdout)["autoResume"], res.returncode


def _refused(ctl, code: int = 2) -> dict:
    """The sweep refuses the run: nothing of it changes, the guard's bookkeeping included, and
    `doctor` exits as it does without `--fix`. The run's entry."""
    _dangling(ctl)
    _guard(ctl).write_text(json.dumps(SPENT))
    before, asked = _state(ctl), len(ctl.fake.calls)

    swept, exit_code = _sweep(ctl)

    assert swept["resumed"] == swept["gaveUp"] == swept["waiting"] == [], swept
    [entry] = swept["failed"]
    assert (entry["runId"], entry["exitCode"]) == (RUN, code), entry
    assert entry["error"].startswith(f"resume exited {code}: "), entry
    assert _state(ctl) == before
    assert not _changing(ctl.fake.calls[asked:])
    assert exit_code == ctl.run("doctor").returncode
    return entry


@pytest.mark.parametrize("layout", ["one", "named"])
def test_automatic_resume_takes_the_records_values_over_a_forged_host_json(ctl, layout):
    options, mounts = _workspaces(ctl, layout)
    start = _started(ctl, *options, "--image", "job:1", "--network", "net-1")
    _forge_host_json(ctl, layout)
    _dangling(ctl)

    swept, _ = _sweep(ctl)

    assert swept["resumed"] == [RUN], swept
    argv = _launched_one(ctl)
    assert argv[-1] == "job:1"
    assert _values(argv, "--network") == ["net-1"]
    assert _values(argv, "-v") == _values(start, "-v")
    assert set(mounts) <= set(argv)
    assert not [a for a in argv if FORGED in a or "someone-elses" in a]
    assert json.loads(_guard(ctl).read_text())["attempts"] == 1


@pytest.mark.parametrize("spoiled", SPOILED)
def test_automatic_resume_reports_a_run_without_an_intact_record(ctl, spoiled):
    _started(ctl, "--on-event", "true", "--image", "job:1")
    path = ctl.config_dir(RUN) / "launch.json"
    SPOILED[spoiled](path, _record(ctl))

    entry = _refused(ctl)

    assert f"no intact launch record at {path} (" in entry["error"]
    assert entry["command"] == f"ralphctl resume {RUN} {CHOICE_NEEDED}"


def test_the_report_says_that_no_attempt_was_counted_and_what_to_run(ctl):
    _started(ctl)
    (ctl.config_dir(RUN) / "launch.json").unlink()
    _dangling(ctl)

    res = ctl.run("doctor", "--fix")

    assert "no attempt counted: resume exited 2: " in res.stdout, res.stdout
    assert f"run: ralphctl resume {RUN} {CHOICE_NEEDED}\n" in res.stdout
    assert "0 failed, 1 refused" in res.stdout
    assert "auto-resume FAILED" not in res.stdout
    assert not _guard(ctl).exists()


def _gone_image(ctl, recipe: dict) -> None:
    _started(ctl, "--image", "job:1", "--on-event", "true")
    with (ctl.config_dir(RUN) / "job.yaml").open("a") as job:
        job.write("".join(f"{key}: {json.dumps(value)}\n" for key, value in recipe.items()))
    ctl.fake.images, ctl.fake.image_ids = set(), {}


def test_automatic_resume_refuses_a_gone_image_of_a_dockerfile_recipe(ctl):
    _gone_image(ctl, {"dockerfile": "/ci/Dockerfile"})

    entry = _refused(ctl)

    assert "job:1, is gone" in entry["error"]
    assert entry["command"] == f"ralphctl resume {RUN} --image REF"


def test_automatic_resume_rebuilds_a_gone_image_of_a_base_image_recipe(ctl):
    _gone_image(ctl, {"base_image": "ubuntu:24.04"})
    _dangling(ctl)

    swept, _ = _sweep(ctl)

    assert swept["resumed"] == [RUN], swept
    derived = _launched_one(ctl)[-1]
    assert derived.startswith(f"{cli_image.DERIVED_REPO}:")
    assert [a[2] for a in ctl.of("build")] == [derived]


@pytest.mark.parametrize("swapped", ["inner workspace", "wiring source"])
def test_automatic_resume_refuses_a_swapped_mount_source(ctl, swapped):
    path = _run_with_mounts(ctl, "--on-event", "true")[swapped]
    _swap(ctl, path)

    entry = _refused(ctl)

    assert str(path) in entry["error"]
    assert entry["command"] == f"ralphctl resume {RUN}"


def test_automatic_resume_leaves_another_installations_container_alone(ctl):
    _started(ctl, "--on-event", "true")
    why = _another_installations_container(ctl)

    entry = _refused(ctl, code=5)

    assert why in entry["error"]
    assert entry["command"] == f"ralphctl resume {RUN}"


def test_a_refusal_after_step_1_is_a_failed_attempt_as_before(ctl, monkeypatch):
    path = _run_with_mounts(ctl)["inner workspace"]
    _dangling(ctl)
    done = _between_the_checks(ctl, monkeypatch, lambda: _swap(ctl, path))

    swept, _ = _sweep(ctl)

    assert done
    [entry] = swept["failed"]
    assert entry["error"].startswith("resume exited 2: ") and "command" not in entry
    assert json.loads(_guard(ctl).read_text())["attempts"] == 1


# -- H.5 ----------------------------------------------------------------------

BYSTANDER = "bystander"


def _forge_every_launch_field(ctl) -> None:
    path = ctl.registry / "runs" / RUN / "host.json"
    other = str(_dir(ctl, "someone-elses"))
    host = json.loads(path.read_text())
    host.update(container=BYSTANDER, workspace=other, workspaces={"a": other},
                network=FORGED, image=f"{FORGED}/image:1", imageId="sha256:" + "d" * 64,
                imageSource="recorded", imageHash="0" * 12, imageBase=f"{FORGED}/base:1",
                imageDockerfile=f"{other}/Dockerfile")
    path.write_text(json.dumps(host))


@pytest.mark.parametrize("command", ["stop", "rm", "resume", "doctor-fix"])
def test_no_command_acts_because_of_what_host_json_says(ctl, command):
    options, _mounts = _workspaces(ctl, "one")
    start = _started(ctl, *options, "--image", "job:1", "--network", "net-1")
    bystander = ctl.fake.add_container(BYSTANDER, state="running", cid="b" * 64)
    job = ctl.fake.named(NAME)
    _forge_every_launch_field(ctl)
    if command == "stop":
        job.state = "running"
    if command == "doctor-fix":
        _dangling(ctl)
    argv = {"stop": ("stop", RUN, "--force"), "rm": ("rm", RUN, "--force"),
            "resume": ("resume", RUN), "doctor-fix": ("doctor", "--fix")}[command]

    res = ctl.run(*argv)

    if command != "doctor-fix":  # its exit code is the host's checks
        assert res.returncode == 0, res.stderr
    assert bystander in ctl.fake.containers and bystander.state == "running"
    changing = _changing(ctl.fake.calls)
    assert not [word for a in changing for word in a
                if FORGED in word or "someone-elses" in word or word in (BYSTANDER, bystander.id)]
    assert job.id in [word for a in changing for word in a], "the run's own container"
    runs = _launches(ctl)
    if command in ("stop", "rm"):
        assert not runs
    else:
        [launched] = runs
        assert _values(launched, "-v") == _values(start, "-v")
        assert (launched[-1], _values(launched, "--network")) == ("job:1", ["net-1"])
