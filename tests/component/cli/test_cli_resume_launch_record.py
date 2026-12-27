"""`ralphctl resume` of a run with an intact launch record (H.1, H.2): the workspaces, the image
and the network come from the record, never from `host.json`, which the job can write; what a
refusal leaves; and when the record is written again."""

from __future__ import annotations

import json
import shutil
import socket
from pathlib import Path

import pytest

from ralphd.cli import callbacks_process
from ralphd.cli import image as cli_image
from ralphd.cli import main as cli_main
from ralphd.cli.callbacks_store import ENV_DIR
from tests.docker_boundary import InProcessCtl, fake_docker_installed

RUN = "r1"
NAME = f"ralphd-{RUN}"
FORGED = "forged.example.invalid"


@pytest.fixture
def ctl(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(ENV_DIR, str(tmp_path / "callbacks"))
    monkeypatch.setattr(callbacks_process, "start_process", lambda store: None)
    with fake_docker_installed(monkeypatch, tmp_path) as fake:
        runner = InProcessCtl(tmp_path, capsys, fake)
        runner.keep_containers = True
        yield runner


def _dir(ctl, name: str) -> Path:
    path = ctl.tmp / name
    path.mkdir(exist_ok=True)
    return path


def _started(ctl, *argv: str) -> list[str]:
    """A run whose job container has exited: the argv of the start's `docker run`."""
    res = ctl.start(RUN, *argv)
    assert res.returncode == 0, res.stderr
    ctl.fake.named(NAME).state = "exited"
    [launched] = ctl.of("run")
    ctl.forget()
    return launched


def _resume(ctl, *argv: str):
    return ctl.run("resume", RUN, *argv)


def _launched(ctl) -> list[str]:
    [argv] = ctl.of("run")
    return argv


def _values(argv: list[str], flag: str) -> list[str]:
    return sorted(argv[i + 1] for i, a in enumerate(argv) if a == flag)


def _without_port(argv: list[str]) -> list[str]:
    """The argv without what differs between any two launches: the published port and the file
    docker writes the new container's id into."""
    skip = {i + 1 for i, a in enumerate(argv) if a in ("-p", "--cidfile")}
    return sorted(a for i, a in enumerate(argv) if i not in skip)


def _record(ctl) -> dict:
    return json.loads((ctl.config_dir(RUN) / "launch.json").read_text())


def _workspaces(ctl, layout: str) -> tuple[list[str], list[str]]:
    """The `start` options of one workspace layout, and its mounts."""
    if layout == "named":
        a, b = _dir(ctl, "repo-a"), _dir(ctl, "repo-b")
        return (["--workspace", f"{a}:a", "--workspace", f"{b}:b"],
                [f"{a}:/workspace/a", f"{b}:/workspace/b"])
    ws = _dir(ctl, "ws")
    return ["--workspace", str(ws)], [f"{ws}:/workspace"]


def _forge_host_json(ctl, layout: str) -> None:
    """Another workspace, image and network, as the job can write them."""
    path = ctl.registry / "runs" / RUN / "host.json"
    host = json.loads(path.read_text())
    other = str(_dir(ctl, "someone-elses"))
    host.pop("workspace", None)
    host.pop("workspaces", None)
    host.update({"workspaces": {"a": other, "x": other}} if layout == "named"
                else {"workspace": other})
    host.update(image=f"{FORGED}/image:1", imageId=None, network=FORGED)
    path.write_text(json.dumps(host))


def _plant_legacy_token(ctl) -> Path:
    """A `.control-token` in the run directory while the host's own copy is gone, the state in
    which a resume would move the one there."""
    (ctl.registry / "control" / RUN / ".control-token").unlink()
    planted = ctl.registry / "runs" / RUN / ".control-token"
    planted.write_text("planted-token")
    return planted


@pytest.mark.parametrize("layout", ["one", "named"])
def test_a_resume_takes_the_records_values_over_a_forged_host_json(ctl, layout):
    options, mounts = _workspaces(ctl, layout)
    start = _started(ctl, *options, "--image", "job:1", "--network", "net-1")
    _forge_host_json(ctl, layout)
    planted = _plant_legacy_token(ctl)

    res = _resume(ctl)

    assert res.returncode == 0, res.stderr
    argv = _launched(ctl)
    assert argv[-1] == "job:1"
    assert _values(argv, "--network") == ["net-1"]
    assert _values(argv, "-v") == _values(start, "-v")
    assert set(mounts) <= set(argv)
    assert not [a for a in argv if FORGED in a or "someone-elses" in a or "planted-token" in a]
    assert planted.read_text() == "planted-token"
    assert not (ctl.registry / "control" / RUN / ".control-token").exists()
    host = ctl.host_json(RUN)
    assert (host["image"], host["network"]) == ("job:1", "net-1"), "written over the forged one"


@pytest.mark.parametrize("option, value", [("--image", "job:2"), ("--network", "net-2")])
def test_an_option_replaces_the_records_value_and_is_recorded(ctl, option, value):
    options, mounts = _workspaces(ctl, "one")
    _started(ctl, *options, "--image", "job:1", "--network", "net-1")
    _forge_host_json(ctl, "one")

    res = _resume(ctl, option, value)

    assert res.returncode == 0, res.stderr
    argv = _launched(ctl)
    image, network = ((value, "net-1") if option == "--image" else ("job:1", value))
    assert (argv[-1], _values(argv, "--network")) == (image, [network])
    assert set(mounts) <= set(argv)
    record = _record(ctl)
    assert (record["image"]["image"], record["network"]) == (image, network)


@pytest.mark.parametrize("layout", ["one", "named", "none"])
def test_a_resume_with_no_options_does_what_start_did(ctl, layout):
    options = [] if layout == "none" else _workspaces(ctl, layout)[0]
    start = _started(ctl, *options, "--image", "job:1", "--network", "net-1",
                     "--env", "FOO=bar", "--api-token", "auto")
    written = _record(ctl)

    res = _resume(ctl)

    assert res.returncode == 0, res.stderr
    argv = _launched(ctl)
    assert argv[-1] == start[-1]
    for flag in ("-v", "-e", "--network", "--label", "--name"):
        assert _values(argv, flag) == _values(start, flag), flag
    assert _without_port(argv) == _without_port(start)
    record = _record(ctl)
    for key in ("workspace", "workspaces", "network", "mountSources"):
        assert record[key] == written[key], key
    assert record["image"]["image"] == "job:1"
    assert record["image"]["imageId"] == written["image"]["imageId"] is not None


# -- what a refusal leaves ----------------------------------------------------

def _state(ctl) -> dict:
    """What H.6 lists as unchanged: every file of the run's two directories, the callbacks'
    registration and launch, and the containers."""
    tops = (ctl.config_dir(RUN), ctl.registry / "runs" / RUN)
    files = [f for top in tops for f in top.rglob("*")
             if f.is_file() and f.name != "launch.lock"]
    files += sorted((ctl.tmp / "callbacks").rglob("*.json"))
    return {"files": {str(f): f.read_bytes() for f in files},
            "containers": [(c.id, c.name, c.state) for c in ctl.fake.containers]}


def _running(ctl) -> str:
    ctl.fake.named(NAME).state = "running"
    return "still running"


def _bad_prefix_record(ctl) -> str:
    (ctl.config_dir(RUN) / "namespace.json").write_text("{damaged")
    return "label prefix"


def _another_installations_container(ctl) -> str:
    ctl.fake.containers.clear()
    ctl.fake.add_container(NAME, state="exited", labels={"ralphd.run": RUN},
                           binds=[f"{ctl.tmp}/elsewhere:/run/ralphd"], cid="c" * 64)
    return "is not the container of run"


@pytest.mark.parametrize("refused", [_running, _bad_prefix_record,
                                     _another_installations_container],
                         ids=["running", "F.2", "F.3"])
def test_a_refused_resume_changes_nothing(ctl, refused):
    _started(ctl, "--on-event", "true")
    why = refused(ctl)
    _forge_host_json(ctl, "one")
    planted = _plant_legacy_token(ctl)
    before = _state(ctl)
    assert any("callbacks" in name for name in before["files"]), "the run is registered"

    res = _resume(ctl, "--iterations", "+3", "--no-allow-docker")

    assert res.returncode == 5, res.stderr
    assert why in res.stderr
    assert _state(ctl) == before
    assert planted.exists()
    assert not ctl.of("run") and not ctl.of("rm")


# -- a client that says in podman's words that an image is missing (G.3) ------

def _answers_as_podman(ctl, monkeypatch) -> None:
    """A missing image is reported as podman-docker reports it."""
    answer = ctl.fake._answer

    def podman(argv):
        out, rc, err = answer(argv)
        if argv[:2] == ["image", "inspect"] and rc:
            rc, err = 125, ("Emulate Docker CLI using podman. Create /etc/containers/nodocker "
                            f"to quiet msg.\nError: {argv[-1]}: image not known\n")
        return out, rc, err

    monkeypatch.setattr(ctl.fake, "_answer", podman)


@pytest.fixture
def access(ctl, monkeypatch, request) -> list[str]:
    """The options of a `resume` without docker access, or with it."""
    if not request.param:
        yield []
        return
    path = ctl.tmp / "docker.sock"
    with socket.socket(socket.AF_UNIX) as listening:
        listening.bind(str(path))
        monkeypatch.setenv("RALPHD_DOCKER_SOCK", str(path))
        yield ["--allow-docker"]


WITH_AND_WITHOUT_ACCESS = pytest.mark.parametrize(
    "access", [False, True], ids=["no-access", "docker-access"], indirect=True)


@WITH_AND_WITHOUT_ACCESS
def test_on_podmans_answer_the_recorded_id_is_tried(ctl, monkeypatch, access):
    _started(ctl, "--image", "job:1")
    recorded = _record(ctl)["image"]["imageId"]
    ctl.fake.images = {recorded}
    _answers_as_podman(ctl, monkeypatch)

    res = _resume(ctl, *access)

    assert res.returncode == 0, res.stderr
    assert _launched(ctl)[-1] == recorded
    assert not ctl.of("build")


@WITH_AND_WITHOUT_ACCESS
def test_on_podmans_answer_a_base_image_recipe_is_rebuilt(ctl, monkeypatch, access):
    _started(ctl, "--image", "job:1")
    with (ctl.config_dir(RUN) / "job.yaml").open("a") as job:
        job.write('base_image: "base:1"\n')
    ctl.fake.images = set()
    tag = cli_image.derive(cli_image.find_inputs(None).root, "base:1").tag
    _answers_as_podman(ctl, monkeypatch)

    res = _resume(ctl, *access)

    assert res.returncode == 0, res.stderr
    assert [argv[argv.index("-t") + 1] for argv in ctl.of("build")] == [tag]
    assert _launched(ctl)[-1] == tag


@WITH_AND_WITHOUT_ACCESS
@pytest.mark.parametrize("recipe, why", [
    ('dockerfile: "/ci/Dockerfile"\n', "resume never rebuilds a `dockerfile` recipe"),
    ("", "job.yaml holds no `base_image` recipe"),
], ids=["dockerfile", "no-recipe"])
def test_on_podmans_answer_what_may_not_be_rebuilt_is_refused(ctl, monkeypatch, access,
                                                              recipe, why):
    _started(ctl, "--image", "job:1")
    with (ctl.config_dir(RUN) / "job.yaml").open("a") as job:
        job.write(recipe)
    ctl.fake.images = set()
    _answers_as_podman(ctl, monkeypatch)
    before = _state(ctl)

    res = _resume(ctl, *access)

    assert res.returncode == 2, res.stderr
    assert "job:1, is gone from this daemon" in res.stderr and why in res.stderr
    assert "docker image inspect" not in res.stderr, "the image is known to be missing"
    assert _state(ctl) == before
    assert not ctl.of("run") and not ctl.of("rm") and not ctl.of("build")


# -- when the record is written -----------------------------------------------

def _at_docker_run(ctl, monkeypatch, *, fails: bool) -> list[bytes]:
    """The record as it is at each `docker run`, which then fails or not."""
    seen: list[bytes] = []
    run = ctl.fake._run

    def answer(args):
        seen.append((ctl.config_dir(RUN) / "launch.json").read_bytes())
        return ("", 125, "docker: no room") if fails else run(args)

    monkeypatch.setattr(ctl.fake, "_run", answer)
    return seen


def test_the_record_is_written_only_once_the_container_is_up(ctl, monkeypatch):
    _started(ctl, "--image", "job:1")
    before = (ctl.config_dir(RUN) / "launch.json").read_bytes()
    seen = _at_docker_run(ctl, monkeypatch, fails=False)

    res = _resume(ctl, "--image", "job:2", "--network", "net-2")

    assert res.returncode == 0, res.stderr
    assert seen == [before]
    record = _record(ctl)
    assert (record["image"]["image"], record["network"]) == ("job:2", "net-2")
    assert record["image"]["imageId"] == ctl.host_json(RUN)["imageId"] is not None


def test_a_failed_docker_run_leaves_the_record_as_it_was(ctl, monkeypatch):
    _started(ctl, "--image", "job:1")
    before = (ctl.config_dir(RUN) / "launch.json").read_bytes()
    _at_docker_run(ctl, monkeypatch, fails=True)

    res = _resume(ctl, "--image", "job:2", "--network", "net-2")

    assert res.returncode == 1 and "no room" in res.stderr
    assert (ctl.config_dir(RUN) / "launch.json").read_bytes() == before


def test_a_record_that_could_not_be_read_back_is_refused_before_docker_run(ctl):
    _started(ctl)
    before = (ctl.config_dir(RUN) / "launch.json").read_bytes()

    res = _resume(ctl, "--network", "n" * 70000)

    assert res.returncode == 2, res.stderr
    assert "launch record cannot be written" in res.stderr
    assert not ctl.of("run")
    assert (ctl.config_dir(RUN) / "launch.json").read_bytes() == before


# -- a running container before a directory-only start (H.2 step 1) -----------

def _resume_before_start_has_its_lock(ctl, monkeypatch) -> list:
    """A `start` of the deleted run's id, with a `resume` once it has made its directories and
    before it holds the launch lock: what that resume answered and what it left unchanged."""
    take = cli_main._take_launch_lock
    seen: list = []

    def taking(run_id):
        if not seen and (ctl.registry / "runs" / RUN).exists():
            seen.append(None)  # the resume's own lock goes through
            assert not list((ctl.registry / "runs" / RUN).iterdir())
            before, asked = _state(ctl), len(ctl.fake.calls)
            res = _resume(ctl, "--iterations", "+3")
            seen[0] = (res, before, _state(ctl), ctl.fake.calls[asked:])
        return take(run_id)

    monkeypatch.setattr(cli_main, "_take_launch_lock", taking)
    ctl.start(RUN)
    return seen


def _exits_5_and_changes_nothing(res, before, after, calls, name: str) -> None:
    assert res.returncode == 5, res.stderr
    assert f"container {name} is still running" in res.stderr, res.stderr
    assert after == before
    assert calls and all(argv[0] == "inspect" for argv in calls), calls


@pytest.mark.parametrize("registered", [True, False], ids=["registered", "unregistered"])
@pytest.mark.parametrize("prefix", ["ralphd", "acme"])
def test_a_reused_id_with_the_earlier_container_running_exits_5(ctl, monkeypatch, prefix,
                                                                registered):
    monkeypatch.setenv("RALPHD_LABEL_PREFIX", prefix)
    name = f"{prefix}-{RUN}"
    res = ctl.start(RUN, *(["--on-event", "true"] if registered else []))
    assert res.returncode == 0, res.stderr
    ctl.fake.named(name).state = "running"
    shutil.rmtree(ctl.registry / "runs" / RUN)

    [seen] = _resume_before_start_has_its_lock(ctl, monkeypatch)

    _exits_5_and_changes_nothing(*seen, name)


@pytest.mark.parametrize("made", ["run-directory", "both-directories"])
@pytest.mark.parametrize("earlier", ["ralphd", "acme"])
def test_a_killed_start_of_a_reused_id_leaves_the_running_container_its_5(ctl, monkeypatch,
                                                                          earlier, made):
    """The earlier launch ran under the installation's prefix, or as `ralphd-<run-id>` before
    the installation had another one. Without a config directory there is no lock to take."""
    monkeypatch.setenv("RALPHD_LABEL_PREFIX", earlier)
    name = f"{earlier}-{RUN}"
    res = ctl.start(RUN)
    assert res.returncode == 0, res.stderr
    ctl.fake.named(name).state = "running"
    monkeypatch.setenv("RALPHD_LABEL_PREFIX", "acme")
    shutil.rmtree(ctl.registry / "runs" / RUN)
    shutil.rmtree(ctl.config_dir(RUN))
    (ctl.registry / "runs" / RUN).mkdir()
    if made == "both-directories":
        ctl.config_dir(RUN).mkdir()
    before, asked = _state(ctl), len(ctl.fake.calls)

    res = _resume(ctl)

    _exits_5_and_changes_nothing(res, before, _state(ctl), ctl.fake.calls[asked:], name)


def _directories_only(ctl) -> None:
    """What a `start` leaves that was killed before it had its launch lock."""
    for top in (ctl.registry / "runs" / RUN, ctl.config_dir(RUN)):
        shutil.rmtree(top, ignore_errors=True)
        top.mkdir(parents=True)


def test_another_installations_ralphd_container_does_not_hide_the_earlier_one(ctl, monkeypatch):
    """Both names are looked at: `ralphd-<run-id>` runs too, for another installation."""
    monkeypatch.setenv("RALPHD_LABEL_PREFIX", "acme")
    res = ctl.start(RUN)
    assert res.returncode == 0, res.stderr
    ctl.fake.named(f"acme-{RUN}").state = "running"
    ctl.fake.add_container(NAME, state="running", labels={"ralphd.run": RUN},
                           binds=[f"{ctl.tmp}/elsewhere:/run/ralphd"], cid="c" * 64)
    _directories_only(ctl)
    before, asked = _state(ctl), len(ctl.fake.calls)

    res = _resume(ctl)

    _exits_5_and_changes_nothing(res, before, _state(ctl), ctl.fake.calls[asked:], f"acme-{RUN}")


@pytest.mark.parametrize("record", ["missing", "damaged", "another-runs"])
@pytest.mark.parametrize("now", ["ralphd", "other"])
def test_a_recorded_prefix_finds_the_running_container_whatever_the_launch_record(
        ctl, monkeypatch, now, record):
    """The run keeps its prefix when the installation gets another one."""
    monkeypatch.setenv("RALPHD_LABEL_PREFIX", "acme")
    res = ctl.start(RUN, "--on-event", "true")
    assert res.returncode == 0, res.stderr
    ctl.fake.named(f"acme-{RUN}").state = "running"
    monkeypatch.setenv("RALPHD_LABEL_PREFIX", now)
    path = ctl.config_dir(RUN) / "launch.json"
    if record == "missing":
        path.unlink()
    else:
        path.write_text("{" if record == "damaged" else json.dumps({**_record(ctl), "runId": "r2"}))
    before, asked = _state(ctl), len(ctl.fake.calls)

    res = _resume(ctl, "--iterations", "+3")

    _exits_5_and_changes_nothing(res, before, _state(ctl), ctl.fake.calls[asked:], f"acme-{RUN}")


def test_a_container_under_a_prefix_no_record_names_is_not_searched_for(ctl, monkeypatch):
    """The installation gave its prefix up and the run's record went with the run: exit 2, as
    without a container, and the running one is left alone."""
    monkeypatch.setenv("RALPHD_LABEL_PREFIX", "dropped")
    res = ctl.start(RUN)
    assert res.returncode == 0, res.stderr
    ctl.fake.named(f"dropped-{RUN}").state = "running"
    monkeypatch.setenv("RALPHD_LABEL_PREFIX", "acme")
    _directories_only(ctl)
    before, asked = _state(ctl), len(ctl.fake.calls)

    res = _resume(ctl)

    assert res.returncode == 2 and "is not complete" in res.stderr, res.stderr
    assert _state(ctl) == before
    assert [argv[-1] for argv in ctl.fake.calls[asked:]] == [NAME, f"acme-{RUN}"]
    assert all(argv[0] == "inspect" for argv in ctl.fake.calls[asked:])
