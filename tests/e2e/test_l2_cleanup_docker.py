"""L2 cleanup (PRD D.2), against the host's own docker daemon: a stack's containers, networks and
volumes carry `ralphd.ci=<attempt id>`, and after teardown on success, on failure and on timeout,
and after a SIGKILLed session followed by the session-start reap, a docker query for that label
returns nothing. The query is plain `docker`, never the harness's own listing.

Needs the daemon and builds the four role images once (cached by content hash after that).
"""

from __future__ import annotations

import os
import signal
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from ralphd.testing import l2
from ralphd.testing.l2.images import build_wheel
from tests.event_wait import scaled

pytestmark = [
    pytest.mark.docker,
    pytest.mark.ambient,
    pytest.mark.skipif(
        os.environ.get("RALPHD_SKIP_DOCKER_PROBE") is not None
        or shutil.which("docker") is None
        or subprocess.run(["docker", "version"], capture_output=True).returncode != 0,
        reason="no docker daemon"),
]

QUERIES = (("ps", "-aq"), ("network", "ls", "-q"), ("volume", "ls", "-q"))


def labelled(attempt: str) -> dict[str, list[str]]:
    """What a plain docker query for the attempt's label returns, per kind."""
    out = {}
    for q in QUERIES:
        r = subprocess.run(["docker", *q, "--filter", f"label=ralphd.ci={attempt}"],
                           capture_output=True, text=True, timeout=scaled(60), check=True)
        out[q[0]] = r.stdout.split()
    return out


def nothing_left(attempt: str) -> None:
    assert labelled(attempt) == {"ps": [], "network": [], "volume": []}


@pytest.fixture(scope="session")
def wheel(tmp_path_factory) -> Path:
    return build_wheel(tmp_path_factory.mktemp("wheel"))


@pytest.fixture(scope="session")
def images(wheel, tmp_path_factory):
    placement = l2.Placement.load()
    s = l2.ImageSet.plan(placement, wheel=wheel, work_dir=tmp_path_factory.mktemp("ctx"))
    s.ensure()
    return s


@pytest.fixture
def placement() -> l2.Placement:
    return l2.Placement.load()


def test_teardown_on_success_leaves_nothing_labelled(placement, images):
    attempt = l2.attempt_id()
    with l2.Stack.up(placement, images, attempt=attempt) as stack:
        held = labelled(attempt)
        assert len(held["ps"]) == 5 and len(held["network"]) == 1 and len(held["volume"]) == 4
        assert stack.get("/workers")["body"]["online"] == ["worker-1", "worker-2"]
    nothing_left(attempt)


def test_teardown_on_failure_leaves_nothing_labelled(placement, images):
    attempt = l2.attempt_id()
    with pytest.raises(AssertionError, match="deliberate"), \
            l2.Stack.up(placement, images, attempt=attempt):
        assert labelled(attempt)["ps"]
        raise AssertionError("deliberate failure in the test body")
    nothing_left(attempt)


def test_teardown_on_timeout_leaves_nothing_labelled(placement, images):
    attempt = l2.attempt_id()
    with pytest.raises(l2.StackTimeout), l2.Stack.up(placement, images, attempt=attempt) as stack:
        stack.exec("cli", "sleep", "300", timeout=3)
    nothing_left(attempt)


CHILD = textwrap.dedent("""
    import sys, time
    from ralphd.testing import l2
    placement = l2.Placement.load()
    images = l2.ImageSet.plan(placement, work_dir=sys.argv[2])
    images.ensure()
    with l2.Stack.up(placement, images, attempt=sys.argv[1]):
        print("UP", flush=True)
        time.sleep(600)
""")


def test_a_sigkilled_session_is_reaped_by_the_next_session_start(placement, images, wheel,
                                                                  tmp_path):
    attempt = l2.attempt_id()
    env = {**os.environ, "RALPHD_L2_WHEEL": str(wheel)}
    child = subprocess.Popen([sys.executable, "-c", CHILD, attempt, str(tmp_path / "ctx")],
                             stdout=subprocess.PIPE, text=True, env=env,
                             preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
    try:
        assert child.stdout.readline().strip() == "UP"
        assert labelled(attempt)["ps"], "the killed session's containers should be running"
    finally:
        child.kill()          # SIGKILL: no finally, no teardown
        child.wait(timeout=scaled(30))
    assert child.returncode == -signal.SIGKILL
    left = labelled(attempt)
    assert left["ps"] and left["network"] and left["volume"], \
        "a killed session leaves its stack behind"
    # The next session start, and nothing else, removes it: no explicit reap call here.
    with l2.Stack.up(placement, images) as nxt:
        nothing_left(attempt)
        assert sum(r["containers"] for r in nxt.reaped.values()) >= len(left["ps"])
        assert nxt.get("/workers")["body"]["online"] == ["worker-1", "worker-2"]
    nothing_left(attempt)
    nothing_left(nxt.attempt)
