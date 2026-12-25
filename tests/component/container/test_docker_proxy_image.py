"""Both job images lead the usual docker socket path to the labelling proxy and say that they can run
it (PRD A.3, A.4): `container/Dockerfile`, and the recipe `ralphctl` renders onto a user's base.

Docker-free: each recipe's link step is run by `sh` in a root of the test's own, so what is checked
is where the link leads, not how the step is spelled. `tests/e2e/test_docker_proxy_images_docker.py`
builds both images and runs them.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

import pytest

from ralphd.cli import image
from ralphd.engine import docker_access
from tests.checkout import PRODUCT_CHECKOUT

REPO = Path(__file__).resolve().parents[3]
SOCKET_PATH = "/var/run/docker.sock"
PROXY_SOCKET = str(docker_access.PROXY_DIR / docker_access.PROXY_SOCKET_NAME)
LABEL = ("ralphd.docker-proxy", "1")
ENTRYPOINT = 'ENTRYPOINT ["/opt/ralphd/container/entrypoint.sh"]'


def shipped_recipe() -> str:
    return (REPO / "container" / "Dockerfile").read_text()


def derived_recipe() -> str:
    return image.derive(PRODUCT_CHECKOUT, "debian:bookworm-slim").dockerfile


RECIPES = {"shipped": shipped_recipe, "derived": derived_recipe}


def final_stage(text: str) -> list[str]:
    """The instructions of the stage that becomes the image, continuation lines joined."""
    lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    joined = "\n".join(lines).replace("\\\n", " ")
    steps = [ln.strip() for ln in joined.splitlines() if ln.strip()]
    return steps[max(i for i, st in enumerate(steps) if st.startswith("FROM ")):]


def link_steps(stage: list[str]) -> list[int]:
    return [i for i, st in enumerate(stage) if st.startswith("RUN ") and SOCKET_PATH in st]


@pytest.mark.parametrize("name", RECIPES)
def test_the_image_carries_the_docker_proxy_label(name):
    labels = [tuple(pair.split("=", 1)) for st in final_stage(RECIPES[name]())
              if st.startswith("LABEL ") for pair in shlex.split(st)[1:]]
    assert labels == [LABEL]


@pytest.mark.parametrize("base_has", ["nothing", "no /var/run", "a socket file", "a link"])
@pytest.mark.parametrize("name", RECIPES)
def test_the_usual_socket_path_is_a_link_to_the_proxys_socket(name, base_has, tmp_path):
    stage = final_stage(RECIPES[name]())
    steps = link_steps(stage)
    assert len(steps) == 1, f"the {name} recipe has no one step for {SOCKET_PATH}"
    root = tmp_path / "root"
    (root / "run").mkdir(parents=True)
    link = root / "var" / "run" / "docker.sock"
    if base_has != "no /var/run":          # as on Debian, `/var/run` is itself a link
        (root / "var").mkdir()
        (root / "var" / "run").symlink_to("../run")
    if base_has == "a socket file":
        link.write_text("")
    if base_has == "a link":
        link.symlink_to("/somewhere/else")
    command = stage[steps[0]][len("RUN "):].replace("/var/run", str(root / "var" / "run"))
    res = subprocess.run(["sh", "-ec", command], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert os.readlink(link) == PROXY_SOCKET


def test_the_final_users_and_the_entrypoint_are_as_they_were():
    shipped, derived = final_stage(shipped_recipe()), final_stage(derived_recipe())
    # the shipped image starts as root, so the engine can hold its uid boundary (#48)
    assert not [st for st in shipped if st.startswith("USER ")]
    assert [st for st in derived if st.startswith("USER ")] == ["USER root", "USER 1000"]
    # the link is made while the derived recipe still is root
    (step,) = link_steps(derived)
    assert derived.index("USER root") < step < derived.index("USER 1000")
    assert shipped[-1] == derived[-1] == ENTRYPOINT
    entrypoint = (REPO / "container" / "entrypoint.sh").read_text()
    assert entrypoint.rstrip().splitlines()[-1] == 'exec ralphd-engine "$@"'
