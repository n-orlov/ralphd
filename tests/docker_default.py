"""The docker client a test below e2e gets when it sets none of its own.

`status` of an ended run, the reaps and `doctor` all ask docker, so a test that says nothing about
docker would otherwise ask whatever daemon the host has. It asks `tests/fake-docker/docker` instead:

* `LiveRun.ralphctl` and `call_ralphctl_in_process` (`tests/conftest.py`) pass it as `RALPHD_DOCKER`
  (`with_default_client`);
* a direct call of `cli.main` (`cmd_status`) reads `cli.main.DOCKER`, which the hermetic fixture
  points at it.

What a test sets itself is kept: a `RALPHD_DOCKER`, a `cli.main.DOCKER` patched for a direct call, a
`docker` of its own on PATH, and a client that is missing (a name that resolves nowhere, or a PATH
without `docker`). e2e tests are left alone.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from tests import tier_layers

FAKE_CLIENT = Path(__file__).resolve().parent / "fake-docker" / "docker"


def _clients_on(path: str) -> list[str]:
    found = (shutil.which("docker", path=entry) for entry in path.split(os.pathsep) if entry)
    return sorted({os.path.realpath(f) for f in found if f})


# The host's own client(s), read at import: before any test changes PATH.
HOST_CLIENTS = _clients_on(os.environ.get("PATH", os.defpath))


def below_e2e() -> bool:
    """Whether the test running now is outside tests/e2e/ (no test running counts as below)."""
    nodeid = os.environ.get("PYTEST_CURRENT_TEST", "").split(" (")[0]
    return not nodeid or tier_layers.layer_of(nodeid) != "e2e"


def path_with_a_client(path: str) -> str:
    """`path`, ending in the fake client's directory on a host that has no client of its own, so
    that a test sees one there too, and one that takes docker off its PATH finds none anywhere."""
    return path if HOST_CLIENTS else f"{path}{os.pathsep}{FAKE_CLIENT.parent}"


def stub_client_env(tmp: Path) -> dict[str, str]:
    """The environment that gives a spawned engine the fake client, recording under `tmp`."""
    return {"RALPHD_DOCKER": str(FAKE_CLIENT), "FAKE_DOCKER_LOG": str(tmp / "docker-client.log")}


def stub_client_calls(tmp: Path) -> list[str]:
    """The stub's own record of those calls: one line of arguments each."""
    log = tmp / "docker-client.log"
    return log.read_text().splitlines() if log.exists() else []


def with_default_client(env: dict[str, str]) -> dict[str, str]:
    """`env` for a `ralphctl` call, naming the fake client where the call would otherwise reach the
    host's own: no `RALPHD_DOCKER`, and `docker` on its PATH is the host's (or the fake itself)."""
    if not below_e2e() or "RALPHD_DOCKER" in env:
        return env
    found = shutil.which("docker", path=env.get("PATH", os.defpath))
    if found is None or os.path.realpath(found) not in (*HOST_CLIENTS, str(FAKE_CLIENT)):
        return env
    return {**env, "RALPHD_DOCKER": str(FAKE_CLIENT)}
