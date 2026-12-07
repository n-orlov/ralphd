"""One docker test image shared by the test processes of one host.

The docker tier's module-scoped `test_image` fixture (in
`tests/test_docker_sibling_e2e.py`, imported by name into the other docker
modules) builds one tag and removes it at module teardown. Run serially, as
the Jenkins docker lane does, every module builds and removes it in turn.
Under xdist two modules on two workers would otherwise build, use and
remove that one tag at the same time: a teardown's `docker rmi` pulls the
image from under the other worker's containers, and lets the daemon
garbage-collect layers a concurrent build is still unpacking.

`acquire` and `release` make the image a shared resource instead. A state
file beside a lock file records the pids of the live processes using the
image. Under the lock, the first user builds and the last user removes.
A pid that is no longer alive (a worker killed mid-module) is dropped
whenever the state is read, so a crashed session never pins the image or
blocks a rebuild. A serial run has one user at a time, so it builds and
removes the image exactly as before.

`job_image_from_base` spares most of the build itself. CI builds the heavy
head of `container/Dockerfile` (system packages, node, the agents, the
browser, the pinned dependencies: `ralphd.testing.l2.images.job_base_recipe`)
once per architecture, tagged by those inputs alone, and a stage that runs the
docker tier names it in `RALPHD_TEST_JOB_BASE`. The first module on a node
pulls it (nothing at all once the node has it) and builds only the recipe's
tail on top (the copy of the checkout and the ralphd install), natively, into
a per-run tag the next modules of the run reuse; each module then tags that as
its own base. Teardown is unchanged: removing a module's tags leaves the
per-run image and the pulled base on the node; the CI tier script removes the
per-run tag when the shard ends. Without the variable every module builds the
whole recipe as before.

The tail pip-installs ralphd. `RALPHD_TEST_PIP_INDEX_URL` (the lane sets it from Prepare's one
decision about a site's dependency cache, `ci/deps_cache.py`) reaches that build as its
`PIP_INDEX_URL` build argument; unset or empty, the recipe's own default, the public index, is used.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from tests.event_wait import scaled

JOB_BASE_ENV = "RALPHD_TEST_JOB_BASE"
PIP_INDEX_ENV = "RALPHD_TEST_PIP_INDEX_URL"


def _ok(docker: str, *args: str, timeout: int = 60) -> bool:
    return subprocess.run([docker, *args], capture_output=True, timeout=scaled(timeout)).returncode == 0


def job_image_from_base(docker: str, tag: str, *, run_tag: str, repo: Path,
                        labels: list[str] | None = None) -> bool:
    """Make `tag` the job image built from the prebuilt base `RALPHD_TEST_JOB_BASE` names: the
    run's `run_tag` (`container/Dockerfile`'s tail over `repo`, on top of the base) is built
    once, under a lock, when this daemon lacks it, and `tag` is pointed at it. False (nothing
    done) when the variable is unset, so the caller builds the whole recipe itself. A base that
    cannot be pulled fails loudly: CI set it, and a silent fallback to a full build would hide a
    broken image pipeline behind a slow shard."""
    from ralphd.testing.l2.images import JOB_DOCKERFILE, deps_build_args, job_tail_recipe
    base = os.environ.get(JOB_BASE_ENV, "").strip()
    if not base:
        return False
    with _locked(state_path(run_tag)):
        if not _ok(docker, "image", "inspect", run_tag):
            if not _ok(docker, "image", "inspect", base):
                res = subprocess.run([docker, "pull", "-q", base], capture_output=True,
                                     text=True, timeout=scaled(1800))
                assert res.returncode == 0, (f"{JOB_BASE_ENV}={base} could not be pulled: "
                                             + res.stderr[-2000:])
            with tempfile.TemporaryDirectory(prefix="ralphd-job-tail-") as d:
                recipe = Path(d) / "Dockerfile"
                recipe.write_text(job_tail_recipe((repo / JOB_DOCKERFILE).read_text(), base))
                # the pip index CI chose, as the tail's PIP_INDEX_URL (only when set and declared)
                index = deps_build_args(d, {"CI_DEPS_PIP_INDEX_URL": os.environ.get(PIP_INDEX_ENV, "")})
                res = subprocess.run(
                    [docker, "build", "-q", "-f", str(recipe), *index, "-t", run_tag,
                     *(labels or []), str(repo)],
                    capture_output=True, text=True, timeout=scaled(1800))
            assert res.returncode == 0, (f"the job image's tail on {base}: "
                                         + res.stdout[-2000:] + res.stderr[-2000:])
    res = subprocess.run([docker, "tag", run_tag, tag], capture_output=True, text=True,
                         timeout=scaled(60))
    assert res.returncode == 0, f"docker tag {run_tag} {tag}: {res.stderr[-2000:]}"
    return True


def state_path(tag: str, root: Path | None = None) -> Path:
    """The state file for `tag`, in the shared temp directory by default."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", tag)
    base = root if root is not None else Path(tempfile.gettempdir())
    return base / f"ralphd-test-image-{safe}.json"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True   # exists but not ours to signal
    return True


@contextmanager
def _locked(state: Path) -> Iterator[None]:
    with open(state.with_suffix(".lock"), "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _live_users(state: Path) -> list[int]:
    try:
        pids = json.loads(state.read_text())
    except (OSError, ValueError):
        return []
    if not isinstance(pids, list):
        return []
    return [p for p in pids if isinstance(p, int) and _alive(p)]


def _write(state: Path, pids: list[int]) -> None:
    tmp = state.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(pids))
    tmp.replace(state)


def users(state: Path) -> list[int]:
    """The live pids currently registered as users of the image."""
    with _locked(state):
        return _live_users(state)


def acquire(state: Path, build: Callable[[], None],
            present: Callable[[], bool] = lambda: True,
            pid: int | None = None) -> None:
    """Register `pid` (default: this process) as a user, building first if
    there is no live user or `present()` says the image is gone (a stale
    state file whose pid was recycled). A failed build registers nothing."""
    pid = os.getpid() if pid is None else pid
    with _locked(state):
        live = _live_users(state)
        if not live or not present():
            build()
        if pid not in live:
            live.append(pid)
        _write(state, live)


def release(state: Path, remove: Callable[[], None], pid: int | None = None) -> None:
    """Drop `pid` (default: this process), removing the image when no live
    user is left."""
    pid = os.getpid() if pid is None else pid
    with _locked(state):
        live = [p for p in _live_users(state) if p != pid]
        if not live:
            remove()
        _write(state, live)
