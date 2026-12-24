"""Task 037 (#7): the *documented* cleanup idiom cannot delete the job container.

tests/test_sibling_cleanup_guidance.py proves the sibling-only cleanup rule is
*present* in the prompt and the docs (text assertions). This module proves the
rule actually *works* against a real docker daemon: it builds a labeled fleet
(a job container carrying `ralphd.run=<rid>` + `ralphd.role=job`, a disposable
sibling carrying `ralphd.run=<rid>` + `ralphd.role=sibling`, one that also
carries `ralphd.reap=no`, plus a sibling of an unrelated run), then executes the
exact cleanup command lifted verbatim from the two places an agent copies it
from -- the rendered prompt (`LoopSupervisor._docker_siblings_note()`) and
`examples/skills/toolchain-sibling/SKILL.md` -- and asserts that only the
disposable sibling is removed and the job container is still *running*. It does
so under the default label prefix and under another one. The command text is
never retyped here: it is extracted from the source of truth, so a future edit
that drops the `role=sibling` filter fails this test instead of a real run.

The counterpart is asserted too: host-side `ralphctl stop`/`rm` still reap
everything with the run label alone (job container included), the `reap=no` one
excepted -- that asymmetry
is deliberate (issue #7) and must not be "fixed" by narrowing the reap query.

The module creates and reaps job containers, so it never uses the host's daemon:
it runs on the isolated one (PRD A.7, `tests/e2e/isolated_docker.py`), and skips
only where no daemon can be started.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import uuid
from pathlib import Path

import pytest

from ralphd.engine.loop import LoopSupervisor
from tests.conftest import RALPHCTL
from tests.e2e.isolated_docker import (  # noqa: F401
    assert_isolated,
    isolated_daemon,
    isolated_env,
)
from tests.event_wait import scaled

REPO = Path(__file__).parent.parent.parent
SKILL_MD = REPO / "examples" / "skills" / "toolchain-sibling" / "SKILL.md"
IMAGE = "busybox:stable"  # stands in for the job image and for a sibling's


pytestmark = [pytest.mark.docker, pytest.mark.ambient]


def d(*argv: str) -> subprocess.CompletedProcess:
    # `isolated_env` points this process's `docker` at the isolated daemon
    return subprocess.run(["docker", *argv], capture_output=True,
                          text=True, timeout=scaled(120))


def _exists(name: str) -> bool:
    return d("inspect", name).returncode == 0


def _running(name: str) -> bool:
    res = d("inspect", "-f", "{{.State.Running}}", name)
    return res.returncode == 0 and res.stdout.strip() == "true"


@pytest.fixture(scope="module")
def image(isolated_daemon):
    isolated_daemon.load(IMAGE)
    return IMAGE


class Fleet:
    """A labeled container fleet for one synthetic run, plus a bystander.

    The run id is freshly generated so it can never collide with this very
    job's own `ralphd.run=$RALPHD_RUN_ID` label, and teardown removes only
    the exact names created here -- never a label query (which, run from
    inside a job container, is the whole hazard under test).

    The job's stand-in has the run directory bound at `/run/ralphd`, as a real
    job container does: `ralphctl` recognises its own job container by it.
    """

    def __init__(self, image: str, daemon, prefix: str = "ralphd"):
        self.daemon = daemon
        self.prefix = prefix
        self.registry = Path(os.environ["RALPHD_REGISTRY"])  # `isolated_env`'s
        self.run_id = f"t037-{uuid.uuid4().hex[:8]}"
        assert self.run_id != os.environ.get("RALPHD_RUN_ID")
        self.other_run_id = f"t037-other-{uuid.uuid4().hex[:8]}"
        self.image = image
        self.job = f"{prefix}-{self.run_id}"        # main.job_container_name()
        self.sibling = f"{self.run_id}-sib"
        self.kept = f"{self.run_id}-kept"
        self.bystander = f"{self.other_run_id}-sib"
        self.names = [self.job, self.sibling, self.kept, self.bystander]
        self.run_dir = self.registry / "runs" / self.run_id

    def start(self) -> None:
        self.run_dir.mkdir(parents=True)
        self._up(self.job, self.run_id, "job", "-v", f"{self.run_dir}:/run/ralphd")
        self._up(self.sibling, self.run_id, "sibling")
        self._up(self.kept, self.run_id, "sibling", "--label", f"{self.prefix}.reap=no")
        self._up(self.bystander, self.other_run_id, "sibling")

    def _up(self, name: str, run_id: str, role: str, *args: str) -> None:
        res = d("run", "-d", "--name", name,
                "--label", f"{self.prefix}.run={run_id}",
                "--label", f"{self.prefix}.role={role}",
                *args, self.image, "sleep", "600")
        assert res.returncode == 0, res.stderr
        assert_isolated(self.daemon, res.stdout.strip())
        assert _running(name), f"{name} did not start"

    def add_sibling(self, suffix: str) -> str:
        name = f"{self.run_id}-{suffix}"
        self._up(name, self.run_id, "sibling")
        self.names.append(name)
        return name

    def teardown(self) -> None:
        for name in self.names:
            d("rm", "-f", name)


@pytest.fixture
def fleet(isolated_env, image):
    f = Fleet(image, isolated_env)
    try:
        f.start()
        yield f
    finally:
        f.teardown()


# ---------------------------------------------------------------------------
# The cleanup command, lifted verbatim from the two places agents copy it from
# ---------------------------------------------------------------------------

def _rendered_note(run_id: str, prefix: str = "ralphd") -> str:
    env = {"RALPHD_HOST_WORKSPACE": "/host/ws", "RALPHD_HOST_RUN_DIR": "/host/run",
           "RALPHD_RUN_ID": run_id, "RALPHD_SELF_CONTAINER_ID": f"{prefix}-{run_id}"}
    with pytest.MonkeyPatch.context() as mp:
        for key, value in env.items():
            mp.setenv(key, value)
        mp.setenv("RALPHD_RUN_LABEL_PREFIX", prefix)
        mp.delenv("RALPHD_DOCKER_REAP", raising=False)
        return LoopSupervisor._docker_siblings_note()


def _prompt_cleanup_command(run_id: str, prefix: str) -> str:
    """The sanctioned `remove:` one-liner out of the `## Docker siblings` note.

    The note also quotes the *forbidden* form (as the thing not to run), so the
    sanctioned one is addressed by its `remove:` bullet rather than by being
    the only match.
    """
    note = _rendered_note(run_id, prefix)
    cmds = re.findall(r"remove: `(docker ps -a [^`]*docker rm -f)`", note)
    assert len(cmds) == 1, f"expected exactly one removal one-liner, got {cmds}"
    return cmds[0]


def _prompt_forbidden_command(run_id: str) -> str:
    """The run-label-only form the note explicitly forbids."""
    note = _rendered_note(run_id)
    cmds = [c for c in re.findall(r"`(docker rm -f \$\(docker ps [^`]*\))`", note)
            if "ralphd.role" not in c]
    assert len(cmds) == 1, f"expected one forbidden form, got {cmds}"
    return cmds[0]


def _skill_cleanup_command() -> str:
    """The fenced bash block from SKILL.md rule 5, executed as written."""
    blocks = re.findall(r"```bash\n(.*?)```", SKILL_MD.read_text(), re.DOTALL)
    matching = [b for b in blocks if "remove siblings only" in b]
    assert len(matching) == 1, f"expected one cleanup block, got {len(matching)}"
    return matching[0]


@pytest.fixture(params=["prompt", "skill"])
def documented_cleanup(request):
    """Callable(run_id) -> the exact documented cleanup shell snippet."""
    if request.param == "prompt":
        return _prompt_cleanup_command
    return lambda run_id, prefix: _skill_cleanup_command()


@pytest.mark.parametrize("prefix", ["ralphd", "acme"])
def test_documented_cleanup_removes_only_the_disposable_sibling(
        isolated_env, image, documented_cleanup, prefix):
    fleet = Fleet(image, isolated_env, prefix)
    env = {k: v for k, v in os.environ.items() if k != "RALPHD_RUN_LABEL_PREFIX"}
    env["RALPHD_RUN_ID"] = fleet.run_id
    if prefix != "ralphd":  # the launcher sets it only when it is not the default
        env["RALPHD_RUN_LABEL_PREFIX"] = prefix
    try:
        fleet.start()
        snippet = documented_cleanup(fleet.run_id, prefix)
        res = subprocess.run(["bash", "-c", snippet], capture_output=True, text=True,
                             timeout=scaled(180), env=env)
        assert res.returncode == 0, res.stdout + res.stderr
        _assert_only_the_disposable_sibling_is_gone(fleet)
    finally:
        fleet.teardown()


def _assert_only_the_disposable_sibling_is_gone(fleet: Fleet) -> None:
    assert not _exists(fleet.sibling), "the disposable sibling survived the cleanup"
    assert _running(fleet.kept), "the cleanup removed a sibling labelled reap=no"
    # The whole point: the container the agent runs in is untouched and still
    # running -- not merely present, so a `stop` would fail this too.
    assert _running(fleet.job), "the documented cleanup killed the job container"
    assert _running(fleet.bystander), "cleanup reached another run's sibling"


def test_the_forbidden_form_really_does_delete_the_job_container(fleet):
    """The prohibition is not a strawman: the run-label-only one-liner the
    prompt forbids destroys the job container on the same fleet the sanctioned
    form leaves running. Safe here only because the fixture's run id is freshly
    generated and can never be this job's own label (asserted again below)."""
    assert fleet.run_id != os.environ.get("RALPHD_RUN_ID")
    snippet = _prompt_forbidden_command(fleet.run_id)
    assert "label=ralphd.run=$RALPHD_RUN_ID" in snippet
    assert "ralphd.role" not in snippet

    res = subprocess.run(["bash", "-c", snippet], capture_output=True, text=True,
                         timeout=scaled(180),
                         env={**os.environ, "RALPHD_RUN_ID": fleet.run_id})
    assert res.returncode == 0, res.stdout + res.stderr
    assert not _exists(fleet.job), "the forbidden form spared the job container"
    assert _running(fleet.bystander), "cleanup reached another run's sibling"


def test_ralphctl_stop_and_rm_still_reap_everything(fleet):
    """Host-side reaping is deliberately run-label-only: `stop`/`rm` take the
    job container down with the siblings. Unchanged behaviour (task 034)."""
    registry = fleet.registry
    run_dir = fleet.run_dir
    (run_dir / "status.json").write_text(json.dumps({"state": "succeeded"}))
    env = {k: v for k, v in os.environ.items() if k != "RALPHD_DOCKER"}
    env["RALPHD_REGISTRY"] = str(registry)

    res = subprocess.run([str(RALPHCTL), "stop", fleet.run_id], env=env,
                         capture_output=True, text=True, timeout=scaled(180))
    assert res.returncode == 0, res.stdout + res.stderr
    assert not _exists(fleet.job), "stop left the job container behind"
    assert not _exists(fleet.sibling), "stop left the sibling behind"
    assert _running(fleet.kept), "stop removed a sibling labelled reap=no"
    assert _running(fleet.bystander), "stop reached another run's sibling"

    # `rm` reaps siblings created after the container went away, and the dir.
    late = fleet.add_sibling("late")
    res = subprocess.run([str(RALPHCTL), "rm", fleet.run_id, "--yes"], env=env,
                         capture_output=True, text=True, timeout=scaled(180))
    assert res.returncode == 0, res.stdout + res.stderr
    assert not _exists(late), "rm left a labeled sibling behind"
    assert not run_dir.exists()
    assert _running(fleet.kept), "rm removed a sibling labelled reap=no"
    assert _running(fleet.bystander), "rm reached another run's sibling"
