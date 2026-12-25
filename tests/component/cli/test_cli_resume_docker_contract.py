"""What `resume` passes a job container for docker access (PRD v0.44 A.4, A.5).

The contract is `start`'s: an image that runs the labelling proxy gets the same arguments; one
without the label gets the host's socket as it is, and is refused where that would break a
promise. A `base_image` derivative that is not built yet counts as one that runs the proxy."""

from __future__ import annotations

import json
import socket

import pytest

from ralphd.cli import image as cli_image
from ralphd.cli import main as cli
from tests.component.cli.test_cli_resume_choice import CHOICE, _old_run
from tests.component.cli.test_cli_resume_launch_record import (  # noqa: F401
    NAME,
    RUN,
    _dir,
    _launched,
    _resume,
    _started,
    _state,
    _values,
    _without_port,
    ctl,
)
from tests.component.cli.test_cli_resume_paths import _swap

CAPABLE = "job:capable"
OLDER = "job:older"
LABEL = {"ralphd.docker-proxy": "1"}
NOT_ENFORCED = "labels are not enforced for this run"
BASE = "ubuntu:24.04"


@pytest.fixture
def docker_sock(ctl, monkeypatch):
    path = ctl.tmp / "docker.sock"
    with socket.socket(socket.AF_UNIX) as listening:
        listening.bind(str(path))
        monkeypatch.setenv("RALPHD_DOCKER_SOCK", str(path))
        ctl.fake.image_labels[CAPABLE] = LABEL
        yield path


def _sockets(ctl):
    return ctl.registry / "sockets" / RUN


def _env(argv: list[str]) -> dict[str, str]:
    settings = (argv[i + 1].partition("=") for i, a in enumerate(argv) if a == "-e")
    return {name: value for name, _, value in settings}


def _plain_mounts(argv: list[str], sock) -> None:
    """The socket as it is: no proxy's mounts and no proxy's variables."""
    mounts = _values(argv, "-v")
    assert f"{sock}:/var/run/docker.sock" in mounts, mounts
    assert not [m for m in mounts if "ralphd-docker" in m]
    assert not [name for name in _env(argv) if name.startswith("RALPHD_HOST_DOCKER_")]


def _proxy_mounts(argv: list[str], ctl, sock) -> None:
    mounts = _values(argv, "-v")
    assert {f"{sock}:/run/ralphd-docker/host.sock",
            f"{_sockets(ctl)}:/run/ralphd-docker-proxy"} <= set(mounts), mounts
    env = _env(argv)
    assert env["RALPHD_HOST_DOCKER_SOCK"] == str(sock)
    assert env["RALPHD_HOST_DOCKER_PROXY_DIR"] == str(_sockets(ctl))


def _lacks_the_label(ctl) -> None:
    """The run's image is one of an older version by now."""
    ctl.fake.image_labels.pop(CAPABLE)


def _refused(ctl, *argv: str) -> str:
    before, asked = _state(ctl), len(ctl.fake.calls)
    res = _resume(ctl, *argv, "--iterations", "+3")
    assert res.returncode == 2, res.stderr
    assert "lacks the label ralphd.docker-proxy=1" in res.stderr
    assert "nothing was changed" in res.stderr
    assert _state(ctl) == before
    assert not ctl.of("run") and not ctl.of("rm")
    return res.stderr


# -- an image that runs the proxy -----------------------------------------------------

@pytest.mark.parametrize("reap", ["caller", "all", "all-but-kept"])
@pytest.mark.parametrize("layout", ["one", "named under another prefix"])
def test_a_resume_passes_what_start_passed(ctl, docker_sock, monkeypatch, layout, reap):
    if layout == "one":
        options = ["--workspace", str(_dir(ctl, "ws"))]
    else:
        monkeypatch.setenv("RALPHD_LABEL_PREFIX", "acme")
        options = ["--workspace", f"{_dir(ctl, 'a')}:a", "--workspace", f"{_dir(ctl, 'b')}:b"]
    name = f"{'ralphd' if layout == 'one' else 'acme'}-{RUN}"
    res = ctl.start(RUN, "--allow-docker", "--docker-reap", reap, "--image", CAPABLE, *options)
    assert res.returncode == 0, res.stderr
    ctl.fake.named(name).state = "exited"
    [start] = ctl.of("run")
    ctl.forget()

    res = _resume(ctl)

    assert res.returncode == 0, res.stderr
    argv = _launched(ctl)
    assert _without_port(argv) == _without_port(start)
    _proxy_mounts(argv, ctl, docker_sock)
    assert _env(argv)["RALPHD_DOCKER_REAP"] == reap
    assert NOT_ENFORCED not in res.stderr


def test_access_given_on_resume_passes_the_contract_too(ctl, docker_sock):
    _started(ctl, "--image", CAPABLE)

    res = _resume(ctl, "--allow-docker")

    assert res.returncode == 0, res.stderr
    _proxy_mounts(_launched(ctl), ctl, docker_sock)
    assert _sockets(ctl).is_dir()


@pytest.mark.parametrize("argv", [[], ["--no-allow-docker"]], ids=["none", "dropped"])
def test_without_docker_access_nothing_of_the_image_is_checked(ctl, docker_sock, argv):
    _started(ctl, *(["--allow-docker"] if argv else []), "--image", CAPABLE,
             "--docker-reap", "all")
    _lacks_the_label(ctl)

    res = _resume(ctl, *argv)

    assert res.returncode == 0, res.stderr
    assert not [a for a in ctl.of("image inspect") if "{{json .Config.Labels}}" in a]
    assert not ctl.of("pull")
    assert not [name for name in _env(_launched(ctl)) if "DOCKER" in name]
    assert NOT_ENFORCED not in res.stderr


def test_a_socket_directory_that_the_job_closed_is_replaced(ctl, docker_sock):
    _started(ctl, "--allow-docker", "--image", CAPABLE)
    (_sockets(ctl) / "docker.sock").write_text("left")
    _sockets(ctl).chmod(0o500)

    res = _resume(ctl)

    assert res.returncode == 0, res.stderr
    assert list(_sockets(ctl).iterdir()) == []
    assert _sockets(ctl).stat().st_mode & 0o200


def test_a_socket_directory_that_cannot_be_removed_starts_nothing(ctl, docker_sock, monkeypatch):
    _started(ctl, "--allow-docker", "--image", CAPABLE)
    real = cli.shutil.rmtree

    def refuse(path, *args, **kwargs):
        if path == _sockets(ctl):
            raise PermissionError(13, "Permission denied", str(path / "theirs"))
        real(path, *args, **kwargs)

    monkeypatch.setattr(cli.shutil, "rmtree", refuse)

    res = _resume(ctl)

    assert res.returncode == 1 and "could not be removed" in res.stderr, res.stderr
    assert "no container was started" in res.stderr
    assert not ctl.of("run")


def test_a_link_above_the_socket_directory_is_refused(ctl, docker_sock):
    _started(ctl, "--allow-docker", "--image", CAPABLE)
    _swap(ctl, ctl.registry / "sockets")
    before = _state(ctl)

    res = _resume(ctl)

    assert res.returncode == 2, res.stderr
    assert f"{ctl.registry / 'sockets'} is a symlink" in res.stderr
    assert _state(ctl) == before and not ctl.of("run")


# -- an image without the label -------------------------------------------------------

@pytest.mark.parametrize("given", ["recorded", "flag"])
def test_an_older_image_warns_and_is_mounted_as_today(ctl, docker_sock, given):
    _started(ctl, *(["--allow-docker"] if given == "recorded" else []), "--image", OLDER)

    res = _resume(ctl, *(["--allow-docker"] if given == "flag" else []))

    assert res.returncode == 0, res.stderr
    argv = _launched(ctl)
    _plain_mounts(argv, docker_sock)
    assert _env(argv)["RALPHD_DOCKER_REAP"] == "caller"
    assert res.stderr.count(NOT_ENFORCED) == 1


def test_an_image_given_with_resume_is_the_one_checked(ctl, docker_sock):
    _started(ctl, "--allow-docker", "--image", CAPABLE)

    res = _resume(ctl, "--image", OLDER)

    assert res.returncode == 0, res.stderr
    _plain_mounts(_launched(ctl), docker_sock)
    assert NOT_ENFORCED in res.stderr


def test_an_image_that_is_not_here_is_pulled_and_then_checked(ctl, docker_sock):
    _started(ctl, "--allow-docker", "--image", CAPABLE)
    ctl.fake.images = {CAPABLE}

    res = _resume(ctl, "--image", OLDER)

    assert res.returncode == 0, res.stderr
    assert ctl.of("pull") == [["pull", OLDER]] and NOT_ENFORCED in res.stderr


@pytest.mark.parametrize("given", ["recorded", "flag"])
def test_another_prefix_refuses_an_older_image(ctl, docker_sock, monkeypatch, given):
    monkeypatch.setenv("RALPHD_LABEL_PREFIX", "acme")
    res = ctl.start(RUN, *(["--allow-docker"] if given == "recorded" else []),
                    "--image", CAPABLE)
    assert res.returncode == 0, res.stderr
    ctl.fake.named(f"acme-{RUN}").state = "exited"
    ctl.forget()
    _lacks_the_label(ctl)
    monkeypatch.delenv("RALPHD_LABEL_PREFIX")  # the run keeps its prefix

    said = _refused(ctl, *(["--allow-docker"] if given == "flag" else []))

    assert "the label prefix 'acme'" in said
    assert "--image REF" in said and "--no-allow-docker" in said


@pytest.mark.parametrize("how", ["recorded", "given with resume"])
@pytest.mark.parametrize("reap", ["all", "all-but-kept"])
def test_a_strict_docker_reap_refuses_an_older_image(ctl, docker_sock, reap, how):
    recorded = how == "recorded"
    _started(ctl, "--allow-docker", "--image", CAPABLE,
             *(["--docker-reap", reap] if recorded else []))
    _lacks_the_label(ctl)

    said = _refused(ctl, *([] if recorded else ["--docker-reap", reap]))

    assert f"docker_reap {reap!r}" in said


def _kept_container(ctl) -> None:
    ctl.fake.add_container("kept", state="exited", cid="d" * 64, labels={
        "ralphd.run": RUN, "ralphd.role": "sibling", "ralphd.reap": "no"})


def test_a_kept_container_of_the_run_refuses_an_older_image(ctl, docker_sock):
    _started(ctl, "--allow-docker", "--image", CAPABLE)
    _lacks_the_label(ctl)
    _kept_container(ctl)

    said = _refused(ctl)

    assert f"kept ({'d' * 12})" in said and "ralphd.reap=no" in said
    assert "remove them by hand" in said


def test_a_kept_container_refuses_no_image_that_runs_the_proxy(ctl, docker_sock):
    _started(ctl, "--allow-docker", "--image", CAPABLE)
    _kept_container(ctl)

    res = _resume(ctl)

    assert res.returncode == 0, res.stderr
    _proxy_mounts(_launched(ctl), ctl, docker_sock)


def test_containers_that_cannot_be_listed_refuse_an_older_image(ctl, docker_sock):
    _started(ctl, "--allow-docker", "--image", CAPABLE)
    _lacks_the_label(ctl)
    ctl.fake.ps_error = "Cannot connect to the Docker daemon"

    said = _refused(ctl)

    assert "cannot be listed" in said and "Cannot connect" in said


@pytest.mark.parametrize("image", [OLDER, CAPABLE])
def test_the_default_image_of_a_launch_choice_is_checked(ctl, docker_sock, image, monkeypatch):
    monkeypatch.setattr(cli, "DEFAULT_IMAGE", image)
    _old_run(ctl, "--image", CAPABLE)

    res = _resume(ctl, *CHOICE, "--allow-docker", "--docker-reap", "all")

    if image == OLDER:
        assert res.returncode == 2 and "lacks the label" in res.stderr, res.stderr
        assert not ctl.of("run") and not ctl.of("rm")
    else:
        assert res.returncode == 0, res.stderr
        _proxy_mounts(_launched(ctl), ctl, docker_sock)


# -- a `base_image` derivative --------------------------------------------------------

def _derivative(ctl) -> str:
    """A run of a `base_image` recipe whose recorded image is gone: the derivative's tag."""
    _started(ctl, "--allow-docker", "--image", CAPABLE, "--docker-reap", "all")
    with (ctl.config_dir(RUN) / "job.yaml").open("a") as job:
        job.write(f"base_image: {json.dumps(BASE)}\n")
    ctl.fake.images, ctl.fake.image_ids = set(), {}
    return cli_image.derive(cli_image.find_inputs(None).root, BASE).tag


def test_a_derivative_not_yet_built_counts_as_one_with_the_proxy(ctl, docker_sock):
    tag = _derivative(ctl)

    res = _resume(ctl)

    assert res.returncode == 0, res.stderr
    assert not ctl.of("pull")
    assert [argv[argv.index("-t") + 1] for argv in ctl.of("build")] == [tag]
    argv = _launched(ctl)
    assert argv[-1] == tag
    _proxy_mounts(argv, ctl, docker_sock)
    order = [a[0] for a in ctl.fake.calls if a[0] in ("rm", "build", "run")]
    assert order == ["rm", "build", "run"], "built after the old container is removed"


def test_a_cached_derivative_is_checked_as_usual(ctl, docker_sock):
    tag = _derivative(ctl)
    ctl.fake.images = {tag}

    said = _refused(ctl)

    assert f"the image {tag} lacks the label" in said
    assert not ctl.of("build") and not ctl.of("pull")

    ctl.fake.image_labels[tag] = LABEL
    res = _resume(ctl)

    assert res.returncode == 0, res.stderr
    assert not ctl.of("build")
    _proxy_mounts(_launched(ctl), ctl, docker_sock)


# -- what a user who sets nothing keeps (A.5) -----------------------------------------

@pytest.mark.parametrize("given, reap", [([], "caller"), (["--docker-reap", "all"], "all")],
                         ids=["no flag", "flag"])
def test_a_run_without_a_docker_reap_record_resumes_as_caller(ctl, docker_sock, given, reap):
    """A run from before this version has neither record of its prefix or setting."""
    _started(ctl, "--allow-docker", "--image", CAPABLE, "--docker-reap", "all-but-kept")
    for name in ("docker-reap.json", "namespace.json"):
        (ctl.config_dir(RUN) / name).unlink()

    res = _resume(ctl, *given)

    assert res.returncode == 0, res.stderr
    assert _env(_launched(ctl))["RALPHD_DOCKER_REAP"] == reap
    assert json.loads((ctl.config_dir(RUN) / "docker-reap.json").read_text())["docker_reap"] == reap


def test_a_reserved_name_in_a_recorded_setting_is_dropped(ctl, docker_sock):
    _started(ctl, "--allow-docker", "--image", CAPABLE, "--env", "MINE=1")
    (ctl.config_dir(RUN) / "env-wiring.json").write_text(json.dumps(
        {"extra_env": [*(f"{name}=smuggled" for name in sorted(cli.RESERVED_LAUNCH_ENV)),
                       "MINE=1"]}))

    res = _resume(ctl)

    assert res.returncode == 0, res.stderr
    env = _env(_launched(ctl))
    assert env["MINE"] == "1" and "smuggled" not in env.values()
    for name in cli.RESERVED_LAUNCH_ENV:
        assert f"{name} is reserved for the launcher" in res.stderr
