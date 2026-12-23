"""The background process of the run callbacks: one per user.

It serves every registration in the callbacks directory, whichever state
directory the run is in, and holds the process lock as long as it lives: a
second one that cannot get the lock exits 0. Every 2 s it looks at the records
(`callbacks_schedule.Scheduler`), which starts the calls that are due, each in
its own caller. Docker is asked about each run in a thread of that run's own
(`callbacks_launches.DockerWatch`), so a slow docker delays no call.

**It starts on demand:** `ensure_process` starts it, detached, when a
registration is live and the lock is free, and so does a command that could not
remove a deleted run's files. **It exits** when no registration is live and no
such file is left, deciding that and giving up its lock while it holds the
registry lock, so that nothing is registered in between. SIGTERM ends it at once
and touches no call: the callers are in sessions of their own.

**An upgrade:** when the file this module was loaded from is replaced, the
process replaces itself with the new code by running its own command line again.
It keeps the process lock meanwhile, so that no command starts a second one. It
always runs from the source files: bytecode cached for the old code can look
current.

Its log names times, registration and run ids, counts, exit codes and skipped
lines, and nothing here logs a command or the text of an event.

    python -m ralphd.cli.callbacks_process
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field


def _signature(path: str) -> tuple[int, int, int, int] | None:
    try:
        status = os.stat(path)
    except OSError:
        return None
    return status.st_dev, status.st_ino, status.st_mtime_ns, status.st_size


# of the file as it was loaded: taken before the imports below, which take long
# enough for an upgrade to replace it meanwhile
_LOADED = _signature(__file__)

from .callbacks_caller import (
    FROM_SOURCE,
    KILL_GRACE_S,
    PAUSES_S,
    TIME_LIMIT_S,
    call_environment,
    inbox_environment,
)
from .callbacks_launches import DOCKER_LIMIT_S, LOOK_GAP_S, DockerWatch
from .callbacks_payload import CALL_BYTES
from .callbacks_schedule import BURST_S, Scheduler, any_live
from .callbacks_store import ENV_DIR, FileLock, Run, Store

POLL_S = 2.0
PROBE_LIMIT_S = 60.0  # for the check that replaced code can be loaded


def _module_replaced() -> bool:
    """A file that is missing for the moment, as during an upgrade, is not yet
    replaced."""
    current = _signature(__file__)
    return current is not None and current != _LOADED


# -- starting it --------------------------------------------------------------

def process_environment(store: Store, environ: Mapping[str, str]) -> dict[str, str]:
    """The environment the process is started with: what a command may get, and
    the callbacks directory when `environ` names one, absolute because the
    process runs in `/`."""
    env = call_environment(environ)
    if environ.get(ENV_DIR):
        env[ENV_DIR] = str(store.root)
    return env


def process_command() -> list[str]:
    """The command line of the process, for `start_process` and for the service
    that `on-event install` defines."""
    return [sys.executable, *FROM_SOURCE, "-P", "-m", "ralphd.cli.callbacks_process"]


def start_process(store: Store) -> subprocess.Popen:
    """Start the process, detached: a session of its own, no terminal, `/` as
    its directory and no descriptor of the caller's."""
    return subprocess.Popen(
        process_command(),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, cwd="/", start_new_session=True,
        env=process_environment(store, os.environ))


@dataclass(frozen=True)
class ProcessState:
    """`running`, `restarted` (found down and started), `down` (with `error`) or
    `not needed` (every registration is idle)."""

    state: str
    error: str | None = None


def ensure_process(store: Store) -> ProcessState:
    """Start the process if a registration is live, or a deleted run's file is
    left, and nothing holds its lock."""
    if store.process_running():
        return ProcessState("running")
    if not any_live(store):
        return ProcessState("not needed")
    return _started(store)


def ensure_process_for_leftovers(store: Store) -> ProcessState:
    """Start the process if nothing holds its lock, without a look at what there
    is to do: a file was just found that cannot be removed, or not even read."""
    try:
        if store.process_running():
            return ProcessState("running")
    except OSError:
        pass  # a second process ends by itself
    return _started(store)


def _started(store: Store) -> ProcessState:
    try:
        start_process(store)
    except OSError as exc:
        return ProcessState("down", "the callback process cannot be started: "
                                    f"{exc.strerror or type(exc).__name__}")
    return ProcessState("restarted")


def process_state(store: Store, *, live: bool,
                  found: ProcessState | None) -> ProcessState:
    """What a command says of the process that serves some registrations.
    `live` is whether one of them is, `found` what the look before the command
    ran saw: a process it started is told as `restarted`. Otherwise the process
    is looked for again, and started if need be, since it may have ended before
    what the command has just registered."""
    if not live:
        return ProcessState("not needed")
    if found is not None and found.state == "restarted":
        return found
    try:
        return ensure_process(store)
    except OSError as exc:
        return ProcessState("down", "the callback process cannot be looked for: "
                                    f"{exc.strerror or type(exc).__name__}")


# -- docker -------------------------------------------------------------------

@dataclass
class _Watched:
    """One run whose thread asks docker."""

    env: dict[str, str]  # of the run's newest registration
    over: threading.Event = field(default_factory=threading.Event)


class _Watches:
    """One thread for each run that has a registration which is not idle. The
    next look at docker is `watch.gap` after the previous one returned."""

    def __init__(self, store: Store, watch: DockerWatch) -> None:
        self.store = store
        self.watch = watch
        self._runs: dict[Run, _Watched] = {}

    def follow(self, registrations: list[dict], idle: frozenset[str]) -> None:
        """Start and end threads so that they match `registrations`."""
        wanted: dict[Run, list[dict]] = {}
        for registration in registrations:
            state_dir, run_id = registration.get("stateDir"), registration.get("run")
            if (registration.get("id") not in idle
                    and isinstance(state_dir, str) and isinstance(run_id, str)):
                wanted.setdefault(Run(state_dir, run_id), []).append(registration)
        for run in [run for run in self._runs if run not in wanted]:
            self._runs.pop(run).over.set()
        for run, mine in wanted.items():
            env = inbox_environment(mine)
            if run in self._runs:
                self._runs[run].env = env
            else:
                watched = self._runs[run] = _Watched(env)
                threading.Thread(target=self._ask, args=(run, watched),
                                 daemon=True).start()

    def _ask(self, run: Run, watched: _Watched) -> None:
        while not watched.over.is_set():
            try:
                self.watch.look(run, watched.env)
            except Exception as exc:  # the thread goes on: the next look may work
                # the class only: a message could quote a file of the run
                self.store.log(f"run {run.run_id}: docker was not asked: "
                               f"{type(exc).__name__}")
            watched.over.wait(self.watch.gap)


# -- the process --------------------------------------------------------------

def _new_code_loads() -> bool:
    """Whether the replaced code can be imported, asked of a fresh interpreter:
    after an `exec` that cannot, nobody would be left to log it."""
    try:
        return subprocess.run(
            [sys.executable, *FROM_SOURCE, "-P", "-c",
             "import ralphd.cli.callbacks_process, ralphd.cli.main"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=PROBE_LIMIT_S).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _replace_self(store: Store, lock: FileLock) -> int:
    """Run the process's own command line again, with `FROM_SOURCE` added if it
    was started without. The new code gets the held process `lock`. Returns only
    on failure."""
    store.log("the module file was replaced, the process replaces itself")
    if not _new_code_loads():
        store.log("the new code cannot be started, the process ends")
        return 1
    added = () if sys.pycache_prefix == os.devnull else FROM_SOURCE
    try:
        lock.keep_over_exec()
        os.execv(sys.executable, [sys.orig_argv[0], *added, *sys.orig_argv[1:]])
    except OSError as exc:
        store.log(f"the new code cannot be started ({type(exc).__name__}), "
                  "the process ends")
    return 1


def serve(store: Store, lock: FileLock, scheduler: Scheduler, watches: _Watches, *,
          poll: float = POLL_S,
          before_exit: Callable[[], None] | None = None) -> int:
    """The looks, until no registration is live and no file of a deleted run is
    left: the process's exit status.
    `lock` is the held process lock. `before_exit` runs when a look found
    nothing live, before the registry lock is taken to make sure."""
    failed = None
    while True:
        if _module_replaced():
            return _replace_self(store, lock)
        try:
            look = scheduler.look()
            watches.follow(store.registrations(), look.idle)
            if not look.live:
                if before_exit is not None:
                    before_exit()
                with store.registry():
                    if not any_live(store):
                        store.log("the process ends: no registration is live")
                        # while the registry lock is held, so that whoever
                        # registers next finds this lock free
                        lock.release()
                        return 0
            failed = None
        except Exception as exc:  # a look that fails must not end the process
            if type(exc).__name__ != failed:  # once, not at every look
                failed = type(exc).__name__
                store.log(f"a look failed: {failed}")
        time.sleep(poll)


def main(*, poll: float = POLL_S, burst: float = BURST_S,
         limit: float = TIME_LIMIT_S, grace: float = KILL_GRACE_S,
         pauses: Sequence[float] = PAUSES_S, size: int = CALL_BYTES,
         gap: float = LOOK_GAP_S, docker_limit: float = DOCKER_LIMIT_S,
         before_exit: Callable[[], None] | None = None) -> int:
    """Be the background process. The timings are parameters for tests, not
    settings."""
    signal.signal(signal.SIGTERM, signal.SIG_DFL)  # at once, whatever it was
    store = Store()
    os.chdir("/")
    lock = store.try_lock_process()
    if lock is None:
        return 0
    # loaded here, before any thread asks docker with it
    from . import main as _cli  # noqa: F401

    store.log(f"the process started, pid {os.getpid()}")
    scheduler = Scheduler(store, burst=burst, limit=limit, grace=grace,
                          pauses=pauses, size=size)
    watches = _Watches(store, DockerWatch(store, gap=gap, limit=docker_limit))
    return serve(store, lock, scheduler, watches, poll=poll, before_exit=before_exit)


if __name__ == "__main__":
    sys.exit(main())
