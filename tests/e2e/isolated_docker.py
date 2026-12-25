"""A docker daemon of the e2e tests' own, in one privileged container (PRD A.7).

A test that starts, stops or reaps job containers must not do it on the host's daemon. This module
starts `dockerd` in one container of a pinned image and points `ralphctl` and the test at it with
`RALPHD_DOCKER_SOCK` and `DOCKER_HOST`.

On the host's daemon it only reads the daemon's id, pulls or exports the images it needs, creates
that one container, reads its address, and removes it and its anonymous volume by exact name. All
of these go through `IsolatedDaemon.host`, one client that records every call
(`tests/component/engine/test_isolated_docker_fixture.py` holds the list). The two daemons' ids are
compared before anything else uses the new one.

One temporary directory inside the checkout holds the inner socket, the registries and the
workspaces. It is mounted into the daemon's container at the path the test process sees it at, so
every path a test hands the inner daemon is the test's own. Runs publish their API on the daemon
container's address (`--api-bind`).

Use: `isolated_daemon` (one daemon per module), `isolated_env` (per test: points the environment at
it, with a registry inside the temporary directory) and `isolated_job_image` (the job image built
from the checkout inside it, with the stub `pi` baked in). `assert_isolated` shows, for a container
a test created, that it lives in the inner daemon.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests import docker_image_share
from tests.conftest import AMBIENT_ENVIRON
from tests.event_wait import scaled, wait_for_event

REPO = Path(__file__).resolve().parents[2]
# docker's own daemon image, by the digest of its multi-architecture index
DIND_IMAGE = ("docker:29.7.2-dind@sha256:"
              "3ef33f2e220b79ed3ef3b99d81746f06f306cd6340e2cb7331d17ae996e74cb6")
TMP_PREFIX = ".idd-"
SOCKET_NAME = "s"          # short: a Unix socket's path is limited to 107 bytes
DAEMON_LOG = "dockerd.log"
BASE_TAG = "ralphd:isolated-base"
JOB_TAG = "ralphd:isolated-job"
# what would make a docker client talk to another daemon than the one its DOCKER_HOST names
CLIENT_VARS = ("DOCKER_CONTEXT", "DOCKER_TLS", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH")
# dockerd inside the container: on the socket the test sees, and on the usual path, which is what a
# job's sibling mounts; `--group` lets the test's user use both. Its log stays in the temporary
# directory, so a daemon that does not come up is explained without another call to the host.
_DAEMON_SCRIPT = (
    'exec dockerd-entrypoint.sh dockerd --host="unix://$1/' + SOCKET_NAME + '" '
    '--host=unix:///var/run/docker.sock --group="$2" >"$1/' + DAEMON_LOG + '" 2>&1')


class IsolatedDaemonError(RuntimeError):
    """The isolated daemon could not be set up, or torn down."""


class NoDaemon(IsolatedDaemonError):
    """The host has no docker daemon to start one in: the fixture skips."""


@dataclass(frozen=True)
class Call:
    argv: tuple[str, ...]
    returncode: int


class Client:
    """The `docker` client of one daemon. Every call it makes is recorded."""

    def __init__(self, env: Mapping[str, str], run: Callable = subprocess.run) -> None:
        self.env = dict(env)
        self._run = run
        self.calls: list[Call] = []

    def __call__(self, *argv: str, timeout: float = 120,
                 check: bool = True) -> subprocess.CompletedProcess:
        try:
            res = self._run(["docker", *argv], env=self.env, capture_output=True, text=True,
                            timeout=scaled(timeout))
        except (OSError, subprocess.TimeoutExpired) as exc:
            res = subprocess.CompletedProcess(["docker", *argv], 127, "", str(exc))
        self.calls.append(Call(argv, res.returncode))
        if check and res.returncode != 0:
            raise IsolatedDaemonError(f"docker {' '.join(argv)} exited {res.returncode}: "
                                      f"{res.stdout[-2000:]}{res.stderr[-2000:]}")
        return res


class IsolatedDaemon:
    """One daemon in one privileged container. `start`, then `close`; `running` does both."""

    def __init__(self, *, repo: Path = REPO, environ: Mapping[str, str] | None = None,
                 host_run: Callable = subprocess.run,
                 inner_run: Callable = subprocess.run) -> None:
        # the environment pytest started with: the hermetic fixture drops RALPHD_HOST_WORKSPACE
        self.environ = dict(AMBIENT_ENVIRON if environ is None else environ)
        self.repo = repo
        self.tmp = repo / f"{TMP_PREFIX}{secrets.token_hex(2)}"
        self.socket = self.tmp / SOCKET_NAME
        self.run_id = self.environ.get("RALPHD_RUN_ID") or "local-dev"
        self.name = f"ralphd-isolated-docker-{self.run_id}-{secrets.token_hex(4)}"
        inner_env = {k: v for k, v in self.environ.items() if k not in CLIENT_VARS}
        inner_env["DOCKER_HOST"] = f"unix://{self.socket}"
        self.host = Client(self.environ, host_run)
        self.inner = Client(inner_env, inner_run)
        self.host_id = ""
        self.inner_id = ""
        self.address = ""
        self.volumes: list[str] = []
        self.job_image = ""
        self._created = False
        self._isolated = False     # the two ids were read and differ

    # --- set-up ---------------------------------------------------------------------------

    def start(self) -> None:
        res = self.host("info", "--format", "{{.ID}}", check=False, timeout=60)
        if res.returncode != 0:
            raise NoDaemon(f"no docker daemon: {res.stderr.strip()[-500:]}")
        self.host_id = res.stdout.strip()
        if not self.host_id:
            raise IsolatedDaemonError("the host's daemon answered with an empty id")
        # a failed pull is not the end: `run` still finds an image this daemon already has
        self.host("pull", "-q", DIND_IMAGE, check=False, timeout=900)
        self.tmp.mkdir()
        self._created = True
        self.host("run", "-d", "--name", self.name, "--privileged",
                  "--label", f"ralphd.run={self.run_id}", "--label", "ralphd.role=sibling",
                  "-v", f"{self._host_path(self.tmp)}:{self.tmp}", "--entrypoint", "sh",
                  DIND_IMAGE, "-c", _DAEMON_SCRIPT, "sh", str(self.tmp), str(os.getgid()),
                  timeout=300)
        self._read_container()
        self.inner_id = self._await_daemon()
        if not self.inner_id:
            raise IsolatedDaemonError("the isolated daemon answered with an empty id")
        if self.inner_id == self.host_id:
            raise IsolatedDaemonError("the isolated daemon has the host daemon's id: "
                                      "it is not isolated")
        self._isolated = True

    def _host_path(self, path: Path) -> str:
        """`path` as the host's daemon sees it: inside a job the checkout is itself a bind mount
        of `RALPHD_HOST_WORKSPACE` (as `test_docker_sibling_e2e.py`'s `_host_path`)."""
        host_repo = self.environ.get("RALPHD_HOST_WORKSPACE")
        if not host_repo:
            return str(path)
        return str(Path(host_repo) / path.relative_to(self.repo))

    def _read_container(self) -> None:
        res = self.host("inspect", "--type", "container", "--format", "{{json .}}", self.name)
        doc = json.loads(res.stdout)
        self.volumes = [m["Name"] for m in doc.get("Mounts", []) if m.get("Type") == "volume"]
        networks = (doc.get("NetworkSettings") or {}).get("Networks") or {}
        self.address = next((n["IPAddress"] for n in networks.values() if n.get("IPAddress")), "")
        if not doc.get("State", {}).get("Running") or not self.address:
            raise IsolatedDaemonError("the daemon's container is not running: " + self._log_tail())

    def _await_daemon(self) -> str:
        def answer() -> str | None:
            res = self.inner("info", "--format", "{{.ID}}", check=False, timeout=30)
            return res.stdout.strip() if res.returncode == 0 else None
        try:
            return wait_for_event(answer, what="the isolated daemon to answer",
                                  bound=scaled(120), interval=0.5)
        except TimeoutError as exc:
            raise IsolatedDaemonError(f"{exc}: {self._log_tail()}") from exc

    def _log_tail(self) -> str:
        try:
            return (self.tmp / DAEMON_LOG).read_text(errors="replace")[-3000:]
        except OSError as exc:
            return f"(no daemon log: {exc})"

    # --- images and paths ------------------------------------------------------------------

    def load(self, ref: str) -> None:
        """Give the isolated daemon the host's image `ref`: pull it, export it, load it."""
        # a failed pull is not the end: an image that only this host has is exported as it is
        self.host("pull", "-q", ref, check=False, timeout=1200)
        archive = self.tmp / "image.tar"
        try:
            self.host("save", "-o", str(archive), ref, timeout=1200)
            self.inner("load", "-q", "-i", str(archive), timeout=1200)
        finally:
            archive.unlink(missing_ok=True)

    def build_job_image(self) -> str:
        """The job image, built from the checkout inside the isolated daemon the way
        `tests/docker_image_share.py` builds it (on CI's job base when there is one), with the
        stub `pi` layered on top (`tests/docker-hostpath-wrapper/Dockerfile.stub-overlay`)."""
        if self.job_image:
            return self.job_image
        dockerfile = self.repo / "container" / "Dockerfile"
        base = self.environ.get(docker_image_share.JOB_BASE_ENV, "").strip()
        self.load(base or next(line.split()[1] for line in dockerfile.read_text().splitlines()
                               if line.startswith("FROM ")))
        with pytest.MonkeyPatch.context() as mp:
            # `job_image_from_base` runs `docker` with this process's environment
            self._point_at_daemon(mp)
            for name in (docker_image_share.JOB_BASE_ENV, docker_image_share.PIP_INDEX_ENV):
                if self.environ.get(name):
                    mp.setenv(name, self.environ[name])
                else:
                    mp.delenv(name, raising=False)
            if not docker_image_share.job_image_from_base(
                    "docker", BASE_TAG, run_tag=f"ralphd:{self.tmp.name[1:]}-job", repo=self.repo):
                self.inner("build", "-f", str(dockerfile), "-t", BASE_TAG, str(self.repo),
                           timeout=1800)
        overlay = self.repo / "tests" / "docker-hostpath-wrapper" / "Dockerfile.stub-overlay"
        self.inner("build", "-f", str(overlay), "--build-arg", f"BASE_IMAGE={BASE_TAG}",
                   "-t", JOB_TAG, str(self.repo / "tests"), timeout=600)
        self.job_image = JOB_TAG
        return JOB_TAG

    def new_dir(self, prefix: str) -> Path:
        """A directory of the caller's own that the inner daemon sees at the same path."""
        return Path(tempfile.mkdtemp(prefix=prefix, dir=self.tmp))

    def _point_at_daemon(self, mp: pytest.MonkeyPatch) -> None:
        mp.setenv("DOCKER_HOST", f"unix://{self.socket}")
        mp.setenv("RALPHD_DOCKER_SOCK", str(self.socket))
        for name in (*CLIENT_VARS, "RALPHD_DOCKER"):
            mp.delenv(name, raising=False)

    # --- tear-down -------------------------------------------------------------------------

    def close(self, *, strict: bool = True) -> None:
        """Remove the daemon's container, its anonymous volume and the temporary directory.
        With `strict`, raise when one of the three could not be removed."""
        problems: list[str] = []
        if self._isolated:
            self._hand_back_files()
        if self._created:
            # without the volume's name (the container was never read) `-v` takes it along
            removal = ["rm", "-f", *([] if self.volumes else ["-v"]), self.name]
            for argv in [removal, *(["volume", "rm", v] for v in self.volumes)]:
                res = self.host(*argv, check=False)
                if res.returncode != 0:
                    problems.append(f"docker {' '.join(argv)}: {res.stderr.strip()[-500:]}")
            self._created = False
        if self.tmp.exists():
            try:
                shutil.rmtree(self.tmp)
            except OSError as exc:
                problems.append(f"removing {self.tmp}: {exc}")
        if problems and strict:
            raise IsolatedDaemonError("; ".join(problems))

    def _hand_back_files(self) -> None:
        """Stop what still runs in the isolated daemon, and let a root container of its own give
        the temporary directory back to the test's user: a job leaves root-owned files there.
        Only ever called for a daemon proven to be another one than the host's."""
        ids = self.inner("ps", "-aq", check=False).stdout.split()
        if ids:
            self.inner("rm", "-f", "-v", *ids, check=False, timeout=300)
        images = self.inner("images", "-q", check=False).stdout.split()
        if images:
            self.inner("run", "--rm", "--user", "0:0", "--entrypoint", "sh",
                       "-v", f"{self.tmp}:{self.tmp}", images[-1], "-c",
                       'chown -R "$1" "$2" && chmod -R u+rwX "$2"', "sh",
                       f"{os.getuid()}:{os.getgid()}", str(self.tmp), check=False, timeout=300)


@contextmanager
def running(**kwargs) -> Iterator[IsolatedDaemon]:
    """A started `IsolatedDaemon`, removed again when the block ends, however it ends."""
    daemon = IsolatedDaemon(**kwargs)
    try:
        daemon.start()
    except BaseException:
        daemon.close(strict=False)   # the set-up's own error is the one to report
        raise
    try:
        yield daemon
    finally:
        daemon.close()


def unlisted_host_calls(daemon: IsolatedDaemon) -> list[tuple[str, ...]]:
    """The recorded calls to the host's daemon that A.7 does not allow. It may read the daemon's id,
    pull or export an image, create the one container, read its address, and remove it and its
    anonymous volume by exact name."""
    name = daemon.name
    exact = {("info", "--format", "{{.ID}}"),
             ("inspect", "--type", "container", "--format", "{{json .}}", name),
             ("rm", "-f", name), ("rm", "-f", "-v", name),
             *(("volume", "rm", v) for v in daemon.volumes)}
    unlisted, created = [], False
    for argv in (call.argv for call in daemon.host.calls):
        if argv in exact or (argv[:2] == ("pull", "-q") and len(argv) == 3):
            continue
        if argv[:2] == ("save", "-o") and len(argv) == 4 and Path(argv[2]).parent == daemon.tmp:
            continue
        if argv[:4] == ("run", "-d", "--name", name) and not created:
            created = True
            continue
        unlisted.append(argv)
    return unlisted


def assert_isolated(daemon: IsolatedDaemon, container_id: str) -> None:
    """Show, without listing or inspecting the host's containers, that the container a test created
    is in another daemon than the host's: the two ids differ, the inner daemon finds it by its id,
    and the host's daemon was asked nothing but what A.7 allows."""
    assert daemon.host_id and daemon.inner_id and daemon.host_id != daemon.inner_id
    res = daemon.inner("inspect", "--type", "container", "--format", "{{.Id}}", container_id,
                       check=False)
    assert len(container_id) == 64 and res.stdout.strip() == container_id, (
        f"the inner daemon does not have container {container_id!r}: {res.stderr}")
    assert unlisted_host_calls(daemon) == []


@pytest.fixture(scope="module")
def isolated_daemon() -> Iterator[IsolatedDaemon]:
    """The module's own docker daemon. Its whole life, the removal included, asks the host's daemon
    only what A.7 allows."""
    try:
        with running() as daemon:
            yield daemon
    except NoDaemon as exc:
        pytest.skip(str(exc))
    assert unlisted_host_calls(daemon) == []


@pytest.fixture(scope="module")
def isolated_job_image(isolated_daemon) -> str:
    return isolated_daemon.build_job_image()


@pytest.fixture
def isolated_env(isolated_daemon, monkeypatch) -> IsolatedDaemon:
    """Point this test's environment, and so `ralphctl`, at the module's daemon, with a registry
    inside the temporary directory."""
    isolated_daemon._point_at_daemon(monkeypatch)
    monkeypatch.setenv("RALPHD_REGISTRY", str(isolated_daemon.new_dir("r")))
    return isolated_daemon
