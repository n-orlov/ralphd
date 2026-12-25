"""What `start` passes a job container for docker access (PRD A.3, A.4).

A job image that runs the labelling proxy (label `ralphd.docker-proxy=1`) gets the host's socket
where only its engine looks and a socket directory of the run's own; an image without the label
gets the socket as it is, where that breaks no promise. The argv below are the whole `docker run`,
so another launcher can be checked against them."""

from __future__ import annotations

import json
import os
import socket
import types

import pytest
import yaml

from ralphd.cli import main as cli
from ralphd.cli import ui_server
from tests.docker_boundary import InProcessCtl, fake_docker_installed

RUN = "r1"
CAPABLE = "ralphd:capable"
OLDER = "ralphd:older"
PORT = "45000"
RESERVED = ("RALPHD_HOST_WORKSPACE", "RALPHD_HOST_WORKSPACES", "RALPHD_HOST_RUN_DIR",
            "RALPHD_RUN_ID", "RALPHD_RUN_LABEL_PREFIX", "RALPHD_DOCKER_REAP",
            "RALPHD_HOST_DOCKER_SOCK", "RALPHD_HOST_DOCKER_PROXY_DIR")
NOT_ENFORCED = "labels are not enforced for this run"


@pytest.fixture
def ctl(tmp_path, monkeypatch, capsys):
    # the teardown waits a second for the engine to shut down: no real wait in a test
    monkeypatch.setattr(cli, "time",
                        types.SimpleNamespace(**{**vars(cli.time), "sleep": lambda seconds: None}))

    def no_engine(*args, **kwargs):
        raise SystemExit(4)  # as `api` ends when nothing answers on the run's port

    sock = tmp_path / "docker.sock"
    with fake_docker_installed(monkeypatch, tmp_path) as fake, \
            socket.socket(socket.AF_UNIX) as listening:
        listening.bind(str(sock))
        monkeypatch.setenv("RALPHD_DOCKER_SOCK", str(sock))
        monkeypatch.delenv("RALPHD_LABEL_PREFIX", raising=False)
        monkeypatch.setattr(cli, "api", no_engine)
        fake.image_labels[CAPABLE] = {"ralphd.docker-proxy": "1"}
        runner = InProcessCtl(tmp_path, capsys, fake)
        runner.keep_containers = True
        runner.sock = sock
        yield runner


def _start(ctl, *argv: str, image: str = CAPABLE, env: dict | None = None, code: int = 0):
    res = ctl.start(RUN, "--port", PORT, "--image", image, *argv, env=env)
    assert res.returncode == code, (res.stdout, res.stderr)
    return res


def _sockets(ctl):
    return ctl.registry / "sockets" / RUN


def _ran(ctl) -> list[str]:
    """The newest job container's `docker run` argv, its fresh `--cidfile` path blanked."""
    argv = list(ctl.fake.run_argvs()[-1])
    argv[argv.index("--cidfile") + 1] = "<cidfile>"
    return argv


def _env(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]


def _argv(ctl, *, image: str, access: list[str], env: list[str], workspaces: list[str],
          prefix: str = "ralphd", other_labels: list[str] = ()) -> list[str]:
    """A `docker run` of `start` with `--port`: today's arguments around `access` and `env`."""
    cdir = ctl.config_dir(RUN)
    token = (ctl.registry / "control" / RUN / ".control-token").read_text()
    labels = [f"{prefix}.run={RUN}", f"{prefix}.role=job", *other_labels]
    mounts = [f"{ctl.registry / 'runs' / RUN}:/run/ralphd", f"{cdir}:/config:ro",
              f"{cdir / 'run-secrets'}:/var/lib/ralphd/run-secrets",
              f"{cdir / 'record'}:/var/lib/ralphd/record", *workspaces]
    return ["run", "-d", "--cidfile", "<cidfile>", "--name", f"{prefix}-{RUN}",
            "--init", "--ulimit", "core=0", "-p", f"127.0.0.1:{PORT}:7777",
            *[a for label in labels for a in ("--label", label)], *access,
            *[a for mount in mounts for a in ("-v", mount)],
            *[a for setting in [*env, f"RALPHD_CONTROL_TOKEN={token}"] for a in ("-e", setting)],
            image]


def _proxy_access(ctl) -> list[str]:
    return ["-v", f"{ctl.sock}:/run/ralphd-docker/host.sock",
            "-v", f"{_sockets(ctl)}:/run/ralphd-docker-proxy",
            "--group-add", str(os.stat(ctl.sock).st_gid)]


def _plain_access(ctl) -> list[str]:
    return ["-v", f"{ctl.sock}:/var/run/docker.sock",
            "--group-add", str(os.stat(ctl.sock).st_gid)]


def _workspace(ctl, name: str):
    path = ctl.tmp / name
    path.mkdir(exist_ok=True)
    return path


# ------------------------------------------------------------- the launch contract

@pytest.mark.parametrize("reap", ["caller", "all", "all-but-kept"])
def test_an_image_with_the_proxy_gets_the_contract(ctl, reap):
    ws = _workspace(ctl, "ws")

    res = _start(ctl, "--allow-docker", "--workspace", str(ws), "--docker-reap", reap)

    assert _ran(ctl) == _argv(
        ctl, image=CAPABLE, access=_proxy_access(ctl), workspaces=[f"{ws}:/workspace"],
        env=[f"RALPHD_SELF_CONTAINER_ID=ralphd-{RUN}",
             f"RALPHD_HOST_WORKSPACE={ws}",
             f"RALPHD_HOST_RUN_DIR={ctl.registry / 'runs' / RUN}",
             f"RALPHD_RUN_ID={RUN}",
             f"RALPHD_DOCKER_REAP={reap}",
             f"RALPHD_HOST_DOCKER_SOCK={ctl.sock}",
             f"RALPHD_HOST_DOCKER_PROXY_DIR={_sockets(ctl)}"])
    assert "ROOT-EQUIVALENT" in res.stderr and NOT_ENFORCED not in res.stderr


def test_the_contract_under_another_prefix_with_named_workspaces(ctl):
    one, two = _workspace(ctl, "one"), _workspace(ctl, "two")

    _start(ctl, "--allow-docker", "--workspace", f"{one}:a", "--workspace", f"{two}:b",
           env={"RALPHD_LABEL_PREFIX": "acme"})

    hosts = json.dumps({"a": str(one), "b": str(two)})
    assert _ran(ctl) == _argv(
        ctl, image=CAPABLE, access=_proxy_access(ctl), prefix="acme",
        other_labels=["ralphd.run=", "ralphd.role="],
        workspaces=[f"{one}:/workspace/a", f"{two}:/workspace/b"],
        env=["RALPHD_WORKSPACES=a,b",
             f"RALPHD_SELF_CONTAINER_ID=acme-{RUN}",
             "RALPHD_RUN_LABEL_PREFIX=acme",
             f"RALPHD_HOST_WORKSPACES={hosts}",
             f"RALPHD_HOST_RUN_DIR={ctl.registry / 'runs' / RUN}",
             f"RALPHD_RUN_ID={RUN}",
             "RALPHD_DOCKER_REAP=caller",
             f"RALPHD_HOST_DOCKER_SOCK={ctl.sock}",
             f"RALPHD_HOST_DOCKER_PROXY_DIR={_sockets(ctl)}"])


@pytest.mark.parametrize("image", [CAPABLE, OLDER])
def test_a_run_without_docker_access_is_as_today(ctl, image):
    ws = _workspace(ctl, "ws")

    res = _start(ctl, "--workspace", str(ws), image=image)

    assert _ran(ctl) == _argv(
        ctl, image=image, access=[], workspaces=[f"{ws}:/workspace"],
        env=[f"RALPHD_SELF_CONTAINER_ID=ralphd-{RUN}"])
    assert NOT_ENFORCED not in res.stderr
    assert not ctl.of("image inspect") and not ctl.of("pull"), "nothing is checked"
    assert not (ctl.registry / "sockets").exists()


# ------------------------------------------------------------- an image without the label

def test_an_image_without_the_label_gets_todays_mount_and_one_warning(ctl):
    res = _start(ctl, "--allow-docker", image=OLDER)

    assert _ran(ctl) == _argv(
        ctl, image=OLDER, access=_plain_access(ctl), workspaces=[],
        env=[f"RALPHD_SELF_CONTAINER_ID=ralphd-{RUN}",
             f"RALPHD_HOST_RUN_DIR={ctl.registry / 'runs' / RUN}",
             f"RALPHD_RUN_ID={RUN}",
             "RALPHD_DOCKER_REAP=caller"])
    assert [line for line in res.stderr.splitlines() if NOT_ENFORCED in line] == [
        f"ralphctl: warning: the image {OLDER} lacks the label ralphd.docker-proxy=1: labels are "
        "not enforced for this run, and the job gets the host docker socket as it is"]
    assert not _sockets(ctl).exists()


def _nothing_was_made(ctl, *, directories=("runs", "configs", "control", "sockets")) -> None:
    assert not ctl.of("run")
    for made in directories:
        assert not (ctl.registry / made / RUN).exists(), made


@pytest.mark.parametrize("argv, env, config, why", [
    ([], {"RALPHD_LABEL_PREFIX": "acme"}, None, "the label prefix 'acme'"),
    (["--docker-reap", "all"], None, None, "docker_reap 'all'"),
    (["--docker-reap", "all-but-kept"], None, None, "docker_reap 'all-but-kept'"),
    ([], None, {"docker_reap": "all"}, "docker_reap 'all'"),
], ids=["prefix", "all", "all-but-kept", "all from config.yaml"])
def test_an_image_without_the_label_is_refused_where_labels_are_promised(ctl, argv, env, config,
                                                                         why):
    if config:
        (ctl.registry / "config.yaml").write_text(yaml.safe_dump(config))

    res = _start(ctl, "--allow-docker", *argv, image=OLDER, env=env, code=2)

    assert f"the image {OLDER} lacks the label ralphd.docker-proxy=1" in res.stderr
    assert why in res.stderr
    _nothing_was_made(ctl)


def test_an_image_that_is_not_here_is_pulled_and_then_checked(ctl):
    ctl.fake.images = set()

    _start(ctl, "--allow-docker")

    asked = [a[:2] for a in ctl.recorded() if a[0] in ("image", "pull", "run")]
    assert asked[:4] == [["image", "inspect"], ["pull", CAPABLE], ["image", "inspect"],
                         ["run", "-d"]]
    assert f"{_sockets(ctl)}:/run/ralphd-docker-proxy" in _ran(ctl)


def test_a_pulled_image_without_the_label_is_checked_too(ctl):
    ctl.fake.images = set()

    res = _start(ctl, "--allow-docker", image=OLDER)

    assert ctl.of("pull") == [["pull", OLDER]] and NOT_ENFORCED in res.stderr
    assert f"{ctl.sock}:/var/run/docker.sock" in _ran(ctl)


@pytest.mark.parametrize("sock, why", [("absent.sock", "not found"), ("plain", "is not a socket")])
def test_a_docker_socket_that_cannot_be_had_leaves_nothing_of_the_run(ctl, sock, why):
    (ctl.tmp / "plain").write_text("x")

    res = _start(ctl, "--allow-docker", code=2,
                 env={"RALPHD_DOCKER_SOCK": str(ctl.tmp / sock)})

    assert why in res.stderr
    _nothing_was_made(ctl)


def test_an_image_that_cannot_be_pulled_ends_the_start(ctl):
    ctl.fake.images = set()
    ctl.fake.pull_error = "manifest unknown"

    res = _start(ctl, "--allow-docker", code=1)

    assert f"docker pull {CAPABLE} failed: manifest unknown" in res.stderr
    _nothing_was_made(ctl)


@pytest.mark.parametrize("said", ["not labels", '{"ralphd.docker-proxy": ["1"]}'])
def test_an_image_whose_labels_cannot_be_read_ends_the_start(ctl, monkeypatch, said):
    """Such an answer does not say that the image lacks the label, so it is no older image."""
    answer = ctl.fake._answer
    monkeypatch.setattr(ctl.fake, "_answer", lambda argv: (
        (said + "\n", 0, "") if "{{json .Config.Labels}}" in argv else answer(argv)))

    res = _start(ctl, "--allow-docker", code=1)

    assert f"docker image inspect {CAPABLE} failed: its answer is not" in res.stderr
    _nothing_was_made(ctl)


# ------------------------------------------------------------- a kept container of the run

def _rm_leaving_a_kept_container(ctl) -> str:
    """A run that had docker access, removed by `rm`, which left its kept container; its id."""
    _start(ctl, "--allow-docker", "--docker-reap", "all-but-kept")
    kept = ctl.fake.add_container(
        "kept", labels={"ralphd.run": RUN, "ralphd.role": "sibling", "ralphd.reap": "no"})
    ctl.fake.named(f"ralphd-{RUN}").state = "exited"
    res = ctl.run("rm", RUN, "--yes", "--force")
    assert res.returncode == 0, res.stderr
    assert ctl.fake.containers == [kept]
    ctl.forget()
    return kept.id


def test_a_kept_container_refuses_an_image_without_the_label(ctl):
    cid = _rm_leaving_a_kept_container(ctl)

    res = _start(ctl, "--allow-docker", image=OLDER, code=2)

    assert f"kept ({cid[:12]})" in res.stderr and "ralphd.reap=no" in res.stderr
    assert [c.id for c in ctl.fake.containers] == [cid]
    # `rm` leaves the control directory, as before this version
    _nothing_was_made(ctl, directories=("runs", "configs", "sockets"))


@pytest.mark.parametrize("argv, image", [(["--allow-docker"], CAPABLE), ([], OLDER)],
                         ids=["image with the label", "no docker access"])
def test_a_kept_container_refuses_nothing_else(ctl, argv, image):
    cid = _rm_leaving_a_kept_container(ctl)

    _start(ctl, *argv, image=image)

    assert ctl.fake.container(cid) is not None


@pytest.mark.parametrize("labels", [
    {"ralphd.run": "r2", "ralphd.reap": "no"},
    {"acme.run": RUN, "acme.reap": "no"},
    {"ralphd.run": RUN, "ralphd.reap": "yes"},
    {"ralphd.run": RUN},
], ids=["another run", "another prefix", "reap=yes", "no reap label"])
def test_only_a_kept_container_of_this_prefix_and_run_refuses(ctl, labels):
    ctl.fake.add_container("other", labels=labels)

    res = _start(ctl, "--allow-docker", image=OLDER)

    assert NOT_ENFORCED in res.stderr


def test_containers_that_cannot_be_listed_refuse_an_image_without_the_label(ctl):
    ctl.fake.ps_error = "Cannot connect to the Docker daemon"

    res = _start(ctl, "--allow-docker", image=OLDER, code=2)

    assert "cannot be listed" in res.stderr and "Cannot connect" in res.stderr
    _nothing_was_made(ctl)


# ------------------------------------------------------------- the socket directory

def test_the_socket_directory_is_handled_as_the_run_directory_is(ctl, monkeypatch):
    handled = []
    real = cli._ensure_run_dir_agent_owned

    def spy(path):
        handled.append((path, path.is_dir(), len(ctl.of("run"))))
        real(path)

    monkeypatch.setattr(cli, "_ensure_run_dir_agent_owned", spy)

    _start(ctl, "--allow-docker")

    assert (_sockets(ctl), True, 0) in handled, "there before the container is"
    assert (ctl.registry / "runs" / RUN, True, 0) in handled


@pytest.mark.parametrize("argv", [["--allow-docker"], []], ids=["docker access", "none"])
def test_a_start_that_reuses_the_id_replaces_the_socket_directory(ctl, argv):
    _sockets(ctl).mkdir(parents=True)
    (_sockets(ctl) / "docker.sock").write_text("left by a failed removal")

    _start(ctl, *argv)

    assert _sockets(ctl).is_dir() is bool(argv)
    assert not (_sockets(ctl) / "docker.sock").exists()


def _closed(path) -> None:
    """The socket directory as a job can leave it: read-only, with its socket file and a
    directory of the job's in it that nobody may enter."""
    path.mkdir(parents=True, exist_ok=True)
    (path / "docker.sock").write_text("left")
    (path / "made" / "deeper").mkdir(parents=True)
    (path / "made" / "deeper" / "file").write_text("left")
    (path / "made" / "deeper").chmod(0o000)
    (path / "made").chmod(0o000)
    path.chmod(0o500)


@pytest.fixture
def held(monkeypatch):
    """Directories that cannot be removed while they are in this set, as one that holds another
    user's files cannot."""
    real, paths = cli.shutil.rmtree, set()

    def refuse(target, ignore_errors=False, **kwargs):
        if target not in paths:
            real(target, ignore_errors=ignore_errors, **kwargs)
        elif not ignore_errors:
            raise PermissionError(13, "Permission denied", str(target / "docker.sock"))

    monkeypatch.setattr(cli.shutil, "rmtree", refuse)
    return paths


@pytest.mark.parametrize("argv", [["--allow-docker"], []], ids=["docker access", "none"])
def test_a_start_replaces_a_socket_directory_that_was_closed(ctl, monkeypatch, argv):
    _closed(_sockets(ctl))
    seen = []
    real = ctl.fake._run

    def run(args):
        seen.append(os.listdir(_sockets(ctl)) if _sockets(ctl).exists() else None)
        return real(args)

    monkeypatch.setattr(ctl.fake, "_run", run)

    _start(ctl, *argv)

    assert seen == [[] if argv else None]
    if argv:
        assert os.access(_sockets(ctl), os.W_OK)


@pytest.mark.parametrize("argv", [["--allow-docker"], []], ids=["docker access", "none"])
def test_a_start_that_cannot_replace_the_socket_directory_ends_and_leaves_no_run(
        ctl, held, argv):
    _sockets(ctl).mkdir(parents=True)
    (_sockets(ctl) / "docker.sock").write_text("another user's")
    held.add(_sockets(ctl))

    res = _start(ctl, *argv, code=1)

    assert f"{_sockets(ctl)} could not be removed" in res.stderr
    assert f"{_sockets(ctl) / 'docker.sock'}: Permission denied" in res.stderr
    _nothing_was_made(ctl, directories=("runs", "configs", "control"))


def test_a_link_in_the_place_of_the_socket_directory_is_not_followed(ctl):
    elsewhere = _workspace(ctl, "elsewhere")
    (elsewhere / "file").write_text("mine")
    _sockets(ctl).parent.mkdir(parents=True)
    _sockets(ctl).symlink_to(elsewhere)

    _start(ctl, "--allow-docker")

    assert _sockets(ctl).is_dir() and not _sockets(ctl).is_symlink()
    assert (elsewhere / "file").read_text() == "mine"


def test_a_start_that_fails_before_the_launch_has_made_no_socket_directory(ctl):
    res = _start(ctl, "--allow-docker", "--creds", str(ctl.tmp / "absent"), code=2)

    assert "absent" in res.stderr
    assert not _sockets(ctl).exists()


def test_a_failed_start_leaves_no_socket_directory(ctl, monkeypatch):
    seen = []

    def refused(args):
        seen.append(_sockets(ctl).is_dir())
        return "", 125, "docker: no"

    monkeypatch.setattr(ctl.fake, "_run", refused)

    _start(ctl, "--allow-docker", code=1)

    assert seen == [True] and not _sockets(ctl).exists()


def _removed_in_order(ctl, monkeypatch) -> list[tuple[str, bool]]:
    """Each directory of the run as it is removed, with whether the job container was still
    there."""
    removed = []
    real = cli.shutil.rmtree

    def spy(path, *args, **kwargs):
        if os.fspath(path).startswith(str(ctl.registry)):
            removed.append((os.path.relpath(path, ctl.registry),
                            ctl.fake.named(f"ralphd-{RUN}") is not None))
        real(path, *args, **kwargs)

    monkeypatch.setattr(cli.shutil, "rmtree", spy)
    return removed


def _ended_with_docker_access(ctl) -> None:
    _start(ctl, "--allow-docker")
    (ctl.registry / "runs" / RUN / "status.json").write_text(
        json.dumps({"runId": RUN, "state": "succeeded", "schemaVersion": 1}))
    ctl.fake.named(f"ralphd-{RUN}").state = "exited"


def _delete(ctl, monkeypatch, how: str) -> bool:
    """Remove the run by `how`; whether it was removed."""
    if how == "rm":
        return ctl.run("rm", RUN, "--yes", "--force").returncode == 0
    monkeypatch.setenv("RALPHD_REGISTRY", str(ctl.registry))
    monkeypatch.setenv("RALPHD_DOCKER", "docker")
    code, _ = ui_server.delete_run(ctl.registry, RUN)
    return code == 200


@pytest.mark.parametrize("how", ["rm", "hub delete"])
def test_removal_takes_the_socket_directory_between_teardown_and_run_directories(
        ctl, monkeypatch, how):
    _ended_with_docker_access(ctl)
    removed = _removed_in_order(ctl, monkeypatch)

    assert _delete(ctl, monkeypatch, how)

    assert removed == [(f"sockets/{RUN}", False), (f"runs/{RUN}", False),
                       (f"configs/{RUN}", False)]
    assert not _sockets(ctl).exists()


@pytest.mark.parametrize("how", ["rm", "hub delete"])
def test_a_failed_teardown_keeps_the_socket_directory_with_the_run(ctl, monkeypatch, how):
    _ended_with_docker_access(ctl)
    ctl.fake.rm_error = "device or resource busy"

    assert not _delete(ctl, monkeypatch, how)

    assert _sockets(ctl).is_dir() and (ctl.registry / "runs" / RUN).is_dir()


@pytest.mark.parametrize("how", ["rm", "hub delete"])
def test_removal_takes_a_socket_directory_that_the_job_closed(ctl, monkeypatch, how):
    _ended_with_docker_access(ctl)
    outside = _workspace(ctl, "outside")
    outside.chmod(0o750)
    (_sockets(ctl) / "link").symlink_to(outside)
    _closed(_sockets(ctl))

    assert _delete(ctl, monkeypatch, how)

    assert not os.path.lexists(_sockets(ctl)) and not (ctl.registry / "runs" / RUN).exists()
    assert outside.stat().st_mode & 0o777 == 0o750, "a link in it is not followed"


def test_an_empty_directory_of_another_user_in_it_is_removed_too(ctl, monkeypatch):
    _ended_with_docker_access(ctl)
    theirs = _sockets(ctl) / "theirs"
    theirs.mkdir()
    real = cli.Path.chmod

    def chmod(path, mode, **kwargs):
        if path == theirs:
            raise PermissionError(1, "Operation not permitted", str(path))
        real(path, mode, **kwargs)

    monkeypatch.setattr(cli.Path, "chmod", chmod)

    assert _delete(ctl, monkeypatch, "rm")

    assert not _sockets(ctl).exists()


def test_rm_keeps_the_run_while_its_socket_directory_cannot_be_removed(ctl, held):
    _ended_with_docker_access(ctl)
    held.add(_sockets(ctl))

    res = ctl.run("rm", RUN, "--yes", "--force")

    assert res.returncode == 5
    assert f"{_sockets(ctl)} could not be removed" in res.stderr
    assert f"{RUN} was not deleted" in res.stderr
    assert (ctl.registry / "runs" / RUN).is_dir() and ctl.config_dir(RUN).is_dir()

    held.clear()
    again = ctl.run("rm", RUN, "--yes", "--force")

    assert again.returncode == 0, again.stderr
    assert not _sockets(ctl).exists() and not (ctl.registry / "runs" / RUN).exists()


def test_the_hub_keeps_the_run_while_its_socket_directory_cannot_be_removed(
        ctl, held, monkeypatch):
    _ended_with_docker_access(ctl)
    held.add(_sockets(ctl))
    monkeypatch.setenv("RALPHD_REGISTRY", str(ctl.registry))
    monkeypatch.setenv("RALPHD_DOCKER", "docker")

    code, answer = ui_server.delete_run(ctl.registry, RUN)

    assert code == 500 and f"{_sockets(ctl)} could not be removed" in answer["error"]
    assert (ctl.registry / "runs" / RUN).is_dir() and ctl.config_dir(RUN).is_dir()


# ------------------------------------------------------------- the reserved names

def _smuggle(names=RESERVED) -> list[str]:
    """One setting of each reserved name, by `--env`, `--llm-env` and a bare name in turn."""
    flags = []
    for i, name in enumerate(names):
        flags += [["--env", f"{name}=smuggled"], ["--llm-env", f"{name}=smuggled"],
                  ["--env", name]][i % 3]
    return flags


def _smuggle_updates() -> list[str]:
    return [a for name in RESERVED for a in ("--env", f"{name}=smuggled")]


@pytest.mark.parametrize("access", [["--allow-docker"], []], ids=["docker access", "none"])
def test_reserved_names_are_dropped_from_the_settings(ctl, access):
    res = _start(ctl, *access, *_smuggle(), "--forward-env", "RALPHD_*", "--env", "MINE=1",
                 env={name: "smuggled" for name in RESERVED} | {"RALPHD_MINE": "2"})

    settings = _env(_ran(ctl))
    assert not [s for s in settings if "smuggled" in s or s in RESERVED]
    assert "MINE=1" in settings and "RALPHD_MINE=2" in settings
    recorded = json.loads((ctl.config_dir(RUN) / "env-wiring.json").read_text())["extra_env"]
    assert not [s for s in recorded if s.partition("=")[0] in RESERVED]
    assert "MINE=1" in recorded and "RALPHD_MINE=2" in recorded
    for name in RESERVED:
        assert res.stderr.count(f"{name} is reserved for the launcher") == 1


def test_reserved_names_in_a_recorded_setting_are_dropped_on_resume(ctl):
    _start(ctl, "--env", "MINE=1")
    recorded = ctl.config_dir(RUN) / "env-wiring.json"
    recorded.write_text(json.dumps(
        {"extra_env": [*(f"{name}=smuggled" for name in RESERVED), "MINE=1"]}))
    ctl.fake.named(f"ralphd-{RUN}").state = "exited"

    res = ctl.run("resume", RUN, "--port", PORT)

    assert res.returncode == 0, res.stderr
    settings = _env(_ran(ctl))
    assert not [s for s in settings if "smuggled" in s] and "MINE=1" in settings


def test_repair_env_records_no_reserved_name(ctl):
    _start(ctl, "--env", "MINE=1")
    ctl.fake.named(f"ralphd-{RUN}").state = "exited"

    res = ctl.run("repair", RUN, *_smuggle_updates(), "--env", "MINE=2")

    assert res.returncode == 0, res.stderr
    recorded = json.loads((ctl.config_dir(RUN) / "env-wiring.json").read_text())["extra_env"]
    assert recorded == ["MINE=2"]
    assert f"{RUN}: updated env wiring key(s): MINE" in res.stdout.splitlines()
