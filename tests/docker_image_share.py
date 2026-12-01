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
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path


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
