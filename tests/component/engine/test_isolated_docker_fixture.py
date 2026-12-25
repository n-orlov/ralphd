"""The isolated-daemon fixture of the e2e tests (PRD A.7, `tests/e2e/isolated_docker.py`), driven
with a fake client: no docker daemon is asked anything.

A `FakeDaemons` answers the argv of the host's daemon and of the inner one, and records both; the
checkout is a directory of the test's own.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tests import docker_image_share
from tests.e2e import isolated_docker
from tests.e2e.isolated_docker import DIND_IMAGE, IsolatedDaemonError, running

JOB_FROM = "python:3.12-slim-example"
VOLUME = "3f9a" * 16


class FakeDaemons:
    def __init__(self, host_id: str = "HOST-ID", inner_id: str = "INNER-ID",
                 fails: tuple[str, ...] = ()) -> None:
        self.host_id = host_id
        self.inner_id = inner_id
        self.fails = fails                    # host commands (first word) that exit 1
        self.host: list[tuple[str, ...]] = []
        self.inner: list[tuple[str, ...]] = []

    def run_host(self, cmd, **kwargs) -> subprocess.CompletedProcess:
        argv = tuple(cmd[1:])
        self.host.append(argv)
        if argv[0] in self.fails:
            return subprocess.CompletedProcess(cmd, 1, "", f"{argv[0]} refused")
        out = ""
        if argv[0] == "info":
            out = self.host_id + "\n"
        elif argv[0] == "inspect":
            out = json.dumps({
                "State": {"Running": True},
                "Mounts": [{"Type": "bind", "Destination": "/tmp/x"},
                           {"Type": "volume", "Name": VOLUME, "Destination": "/var/lib/docker"}],
                "NetworkSettings": {"Networks": {"bridge": {"IPAddress": "192.0.2.7"}}}})
        elif argv[0] == "save":
            Path(argv[2]).write_bytes(b"an image")
        return subprocess.CompletedProcess(cmd, 0, out, "")

    def run_inner(self, cmd, **kwargs) -> subprocess.CompletedProcess:
        argv = tuple(cmd[1:])
        self.inner.append(argv)
        out = self.inner_id + "\n" if argv[0] == "info" else ""
        return subprocess.CompletedProcess(cmd, 0, out, "")


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    repo = tmp_path / "co"
    (repo / "container").mkdir(parents=True)
    (repo / "container" / "Dockerfile").write_text(f"FROM {JOB_FROM} AS system\n")
    return repo


def _running(checkout: Path, fake: FakeDaemons, **environ):
    return running(repo=checkout,
                   environ={"RALPHD_RUN_ID": "run-x", "RALPHD_HOST_WORKSPACE": "/host/ws",
                            "PATH": "/usr/bin", **environ},
                   host_run=fake.run_host, inner_run=fake.run_inner)


def _left_in(checkout: Path) -> list[str]:
    return [p.name for p in checkout.glob(f"{isolated_docker.TMP_PREFIX}*")]


@pytest.mark.parametrize("host_id, inner_id", [
    ("", "INNER-ID"), ("HOST-ID", ""), ("", ""), ("SAME-ID", "SAME-ID"),
], ids=["empty-host-id", "empty-inner-id", "both-empty", "equal-ids"])
def test_an_empty_or_equal_daemon_id_ends_the_set_up_before_the_daemon_is_used(
        checkout, host_id, inner_id):
    fake = FakeDaemons(host_id, inner_id)
    used = []
    with pytest.raises(IsolatedDaemonError, match="empty id|not isolated"):
        with _running(checkout, fake) as daemon:
            used.append(daemon)       # a test, or `ralphctl`, would use the daemon from here
    assert used == []
    # no image was exported, loaded or built, and the inner daemon was asked its id and no more
    assert not {argv[0] for argv in fake.host} & {"save", "load", "build"}
    assert {argv[0] for argv in fake.inner} <= {"info"}
    assert _left_in(checkout) == []
    if not host_id:
        assert [argv[0] for argv in fake.host] == ["info"]   # nothing was created at all
    else:
        assert [argv[0] for argv in fake.host] == ["info", "pull", "run", "inspect", "rm",
                                                   "volume"]


def test_a_whole_set_up_and_tear_down_makes_only_the_listed_host_calls(checkout, monkeypatch):
    monkeypatch.delenv(docker_image_share.JOB_BASE_ENV, raising=False)
    fake = FakeDaemons()
    with _running(checkout, fake) as daemon:
        daemon.build_job_image()
        daemon.new_dir("w")
        archive = str(daemon.tmp / "image.tar")
        assert not Path(archive).exists()     # the export does not stay behind
    name, tmp = daemon.name, str(daemon.tmp)
    mounted = f"/host/ws/{daemon.tmp.name}:{tmp}"
    create = fake.host[2]
    assert create[:5] == ("run", "-d", "--name", name, "--privileged")
    assert create[5:13] == ("--label", "ralphd.run=run-x", "--label", "ralphd.role=sibling",
                            "-v", mounted, "--entrypoint", "sh")
    assert create[13] == DIND_IMAGE
    assert fake.host == [
        ("info", "--format", "{{.ID}}"),                                    # its id
        ("pull", "-q", DIND_IMAGE),                                         # pulls
        create,                                                             # the one container
        ("inspect", "--type", "container", "--format", "{{json .}}", name),  # its address
        ("pull", "-q", JOB_FROM),                                           # pulls, exports
        ("save", "-o", archive, JOB_FROM),
        ("rm", "-f", name),                                                 # by exact name
        ("volume", "rm", VOLUME),
    ]
    assert isolated_docker.unlisted_host_calls(daemon) == []
    assert daemon.address == "192.0.2.7"
    assert ("load", "-q", "-i", archive) in fake.inner
    assert daemon.inner.env["DOCKER_HOST"] == f"unix://{daemon.socket}"
    assert "DOCKER_HOST" not in daemon.host.env
    assert not daemon.tmp.exists()


def test_a_host_call_outside_the_list_and_a_container_the_inner_daemon_lacks_are_caught(checkout):
    fake = FakeDaemons()
    with _running(checkout, fake) as daemon:
        second = ("run", "-d", "--name", daemon.name, "--privileged", "another-image")
        foreign = [("ps", "-aq"), ("rm", "-f", "another"), ("volume", "rm", "another"),
                   ("save", "-o", str(checkout / "image.tar"), JOB_FROM), second]
        for argv in foreign:
            daemon.host(*argv)
        assert isolated_docker.unlisted_host_calls(daemon) == foreign
        # the fake inner daemon knows no container: a clean record is not enough
        daemon.host.calls = [c for c in daemon.host.calls if c.argv not in foreign]
        with pytest.raises(AssertionError, match="does not have container"):
            isolated_docker.assert_isolated(daemon, "a" * 64)


@pytest.mark.parametrize("refused", ["run", "inspect"])
def test_a_container_that_cannot_be_created_or_read_is_removed_with_its_volume(checkout, refused):
    fake = FakeDaemons(fails=(refused,))
    with pytest.raises(IsolatedDaemonError, match=f"{refused} refused"):
        with _running(checkout, fake):
            pytest.fail("the set-up did not end")
    # the volume's name was never read, so `-v` removes it with the container
    assert fake.host[-1][:3] == ("rm", "-f", "-v")
    assert fake.host[-1][3] == fake.host[2][3]
    assert fake.inner == []
    assert _left_in(checkout) == []


@pytest.mark.parametrize("refused", ["rm", "volume"])
def test_a_removal_that_fails_fails_the_tear_down(checkout, refused):
    fake = FakeDaemons(fails=(refused,))
    with pytest.raises(IsolatedDaemonError, match=f"{refused} refused"):
        with _running(checkout, fake):
            pass


def test_a_host_without_a_daemon_creates_nothing(checkout):
    fake = FakeDaemons(fails=("info",))
    with pytest.raises(isolated_docker.NoDaemon):
        with _running(checkout, fake):
            pytest.fail("the set-up did not end")
    assert [argv[0] for argv in fake.host] == ["info"]
    assert _left_in(checkout) == []
