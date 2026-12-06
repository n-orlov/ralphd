"""Fixtures of the L2 e2e nodes: one stack per session (the images are content-hashed and cached in
the endpoint's daemon, the stack is reaped by label), and one `Scenario` per test on it. The
placement is RALPHD_L2_PLACEMENT (default all-local) and the bound on scenarios open at once is
RALPHD_L2_CONCURRENCY (default 8). See docs/testing.md, "The L2 harness"."""

from __future__ import annotations

import subprocess

import pytest

from ralphd.testing import l2
from ralphd.testing.l2.images import build_wheel
from tests.event_wait import scaled


def docker_up() -> bool:
    try:
        return subprocess.run(["docker", "version"], capture_output=True,
                              timeout=scaled(60)).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@pytest.fixture(scope="session")
def l2_stack(tmp_path_factory):
    if not docker_up():
        pytest.skip("no docker daemon")
    placement = l2.Placement.load()
    wheel = build_wheel(tmp_path_factory.mktemp("l2-wheel"))
    images = l2.ImageSet.plan(placement, wheel=wheel, work_dir=tmp_path_factory.mktemp("l2-ctx"))
    images.ensure()
    # the stack's own bring-up bound (workers online) is a wait like any other: at the agent class's
    # scale, 60 s on a fast agent
    with l2.Stack.up(placement, images, deadline=scaled(60.0)) as stack:
        yield stack


@pytest.fixture
def scenario(l2_stack):
    with l2_stack.scenario() as sc:
        yield sc
