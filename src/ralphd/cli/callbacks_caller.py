"""The caller: the small process that makes one call of one inbox.

`start_caller` starts it in a session of its own and hands it the call on stdin,
so that the death or restart of whoever started it neither stops the call nor
loses its result. The caller

1. takes the inbox's `flock`, or makes no call;
2. records an attempt found without a result as the failure `interrupted`;
3. makes no call unless the inbox's registrations and saved positions are still
   those the call was made up from, and no pause runs;
4. records the attempt, runs the command, saves the new positions or the failure
   itself, and unlocks explicitly.

**Launch locks.** A call that delivers a run's ending comes with that run's
launch lock, held shared since before the call was decided. The caller gets the
open lock from whoever starts it and releases it once the attempt is recorded and
the command's process is started, or when no call is made: no `resume` begins
between the decision and the call, and none waits for the command, which does not
inherit the lock.

**The command** is run by `/bin/sh` from the inbox's script file, so its text is
in no argument list. It gets the event data on stdin and nowhere else, the
user's home as its directory, only the variables of `ENV_NAMES` as they were
when its newest registration was made, and its output is discarded. It inherits
the open lock, so that no second call starts beside it should the caller die.

The inbox file is `{"positions": {registration id: position}, "attempt":
{"callId", "startedAt"} | null, "failure": {"since", "tries", "last",
"nextTryAt"} | null}`.

Nothing here logs a command or the text of an event.
"""

from __future__ import annotations

import contextlib
import json
import os
import pwd
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .callbacks_store import ENV_DIR, FileLock, InboxLock, Store, StoreError

# the variables a registration records, and a command is run with (PRD D.1)
ENV_NAMES = (
    "HOME", "USER", "LOGNAME", "SHELL", "PATH", "LANG", "LC_ALL", "LC_CTYPE",
    "TZ", "TMPDIR", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_STATE_HOME",
    "XDG_DATA_HOME", "RALPHD_DOCKER", "DOCKER_HOST", "DOCKER_CONTEXT",
    "DOCKER_CONFIG")
TIME_LIMIT_S = 120.0
KILL_GRACE_S = 10.0  # from SIGTERM to SIGKILL
_GROUP_POLL_S = 0.05
# after the first failure, the second and so on; the last one repeats
PAUSES_S = (30.0, 60.0, 120.0, 240.0, 480.0, 600.0)
# Options that make Python compile every module from its source, for whatever runs
# in the background. Cached bytecode counts as current when the source has the size
# and the second it was compiled at, which a file replaced by an upgrade can have too.
FROM_SOURCE = ("-B", "-X", f"pycache_prefix={os.devnull}")


def _now() -> datetime:
    return datetime.now(UTC)


def _format_time(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def call_environment(environ: Mapping[str, str]) -> dict[str, str]:
    """What of `environ` a registration records and a command gets."""
    return {name: environ[name] for name in ENV_NAMES if name in environ}


def inbox_environment(registrations: Sequence[dict[str, Any]]) -> dict[str, str]:
    """The environment of an inbox: that of its newest registration."""
    newest = max(registrations,
                 key=lambda r: (str(r.get("createdAt", "")), str(r["id"])))
    env = newest.get("env")
    if not isinstance(env, dict):
        return {}
    return {name: value for name, value in call_environment(env).items()
            if isinstance(value, str)}


@dataclass(frozen=True)
class Call:
    """One call of one inbox, as it was made up."""

    command: str
    id: str
    payload: str  # what the command reads on stdin
    # by registration id, for every registration of the inbox: the saved
    # position the call was made up from (None when none is saved), and the one
    # a success saves
    positions: dict[str, tuple[dict | None, dict]]
    # the launch locks, held shared, of the runs whose ending the call delivers
    holds: list[FileLock] = field(default_factory=list, compare=False)

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> Call:
        """The call `start_caller` wrote, in the process it started."""
        positions = {key: (pair[0], pair[1])
                     for key, pair in record["positions"].items()}
        holds = []
        for fd in record.get("holds", ()):
            os.set_inheritable(fd, False)  # not for the command
            holds.append(FileLock(fd))
        return cls(record["command"], record["id"], record["payload"], positions,
                   holds)

    def release(self) -> None:
        """Give up the launch locks: the call is made, or will not be."""
        for hold in self.holds:
            hold.release()


# -- the inbox file -----------------------------------------------------------

def failure_after(previous: dict | None, last: str, *, now: datetime,
                  pauses: Sequence[float] = PAUSES_S) -> dict[str, Any]:
    """The failure record after one more failure, `last` being `exit <n>`,
    `signal <n>`, `timeout`, `interrupted` or `not started`."""
    tries = previous["tries"] + 1 if previous else 1
    pause = pauses[min(tries, len(pauses)) - 1]
    return {"since": previous["since"] if previous else _format_time(now),
            "tries": tries, "last": last,
            "nextTryAt": _format_time(now + timedelta(seconds=pause))}


def paused(failure: dict | None, now: datetime) -> bool:
    """Whether the pause after a failure still runs."""
    if not failure:
        return False
    try:
        return now < datetime.fromisoformat(failure["nextTryAt"])
    except (KeyError, TypeError, ValueError):
        return False


def settle_interrupted(lock: InboxLock, *, now: datetime,
                       pauses: Sequence[float] = PAUSES_S) -> dict[str, Any]:
    """The inbox file, read under its lock. An attempt it holds has no result,
    since its caller would still hold the lock: record it as `interrupted`."""
    record = {"positions": {}, "attempt": None, "failure": None,
              **(lock.read() or {})}
    if record["attempt"] is not None:
        record["failure"] = failure_after(record["failure"], "interrupted",
                                          now=now, pauses=pauses)
        record["attempt"] = None
        lock.write(record)
    return record


def _current(store: Store, call: Call, positions: Mapping[str, dict]
             ) -> list[dict[str, Any]] | None:
    """The inbox's registrations, if they and their saved positions are still
    those the call was made up from."""
    mine = [r for r in store.registrations() if r.get("command") == call.command]
    if not mine or {r["id"] for r in mine} != set(call.positions):
        return None
    if any(positions.get(key) != made_from
           for key, (made_from, _) in call.positions.items()):
        return None
    return mine


# -- the command --------------------------------------------------------------

def _signal_group(group: int, signum: int) -> None:
    # OSError: nothing is left in the group, or nothing we may signal
    with contextlib.suppress(OSError):
        os.killpg(group, signum)


def _wait_for_group(shell: subprocess.Popen, seconds: float) -> None:
    """Wait until the shell and all of its process group have ended, for at most
    `seconds`. The shell alone does not count: a child may still clean up."""
    deadline = time.monotonic() + seconds
    while (left := deadline - time.monotonic()) > 0:
        if shell.poll() is not None:
            try:
                os.killpg(shell.pid, 0)
            except OSError:  # as in _signal_group
                return
        time.sleep(min(_GROUP_POLL_S, left))


def run_command(script: Path, env: Mapping[str, str], payload: bytes,
                lock_fd: int, *, limit: float = TIME_LIMIT_S,
                grace: float = KILL_GRACE_S,
                started: Callable[[], None] | None = None) -> str | None:
    """Run the script once: None for exit code 0, else how it failed. The call
    ends when the shell ends, and what is left of its process group is killed.
    At the time limit the whole group gets SIGTERM and has `grace` to end, also
    when the shell ends before the rest of it. `started` is called once the
    shell runs."""
    try:
        home = env.get("HOME") or pwd.getpwuid(os.getuid()).pw_dir
        # a file without a name, not a pipe: the command can read all of it
        # whenever it likes, also after the caller has died
        with tempfile.TemporaryFile(dir=script.parent) as stdin:
            stdin.write(payload)
            stdin.seek(0)
            shell = subprocess.Popen(
                ["/bin/sh", str(script)], stdin=stdin, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, cwd=home, env=dict(env),
                pass_fds=(lock_fd,), start_new_session=True)
    except (OSError, ValueError, KeyError):
        return "not started"
    timed_out = False
    try:
        if started is not None:
            started()
        try:
            shell.wait(limit)
        except subprocess.TimeoutExpired:
            timed_out = True
            _signal_group(shell.pid, signal.SIGTERM)
            _wait_for_group(shell, grace)
    finally:
        _signal_group(shell.pid, signal.SIGKILL)
        shell.wait()
    if timed_out:
        return "timeout"
    if shell.returncode < 0:
        return f"signal {-shell.returncode}"
    return f"exit {shell.returncode}" if shell.returncode else None


# -- the call -----------------------------------------------------------------

def make_call(store: Store, call: Call, *, limit: float = TIME_LIMIT_S,
              grace: float = KILL_GRACE_S, pauses: Sequence[float] = PAUSES_S,
              clock: Callable[[], datetime] = _now,
              after_command: Callable[[], None] | None = None) -> str | None:
    """Make the call if it is still due. None when no call was made (another
    holds the inbox, the call is out of date or a pause runs), else `ok` or how
    it failed. `after_command` runs between the command's end and the save.
    The call's launch locks are released as soon as the command runs, or when it
    does not."""
    try:
        return _make_call(store, call, limit=limit, grace=grace, pauses=pauses,
                          clock=clock, after_command=after_command)
    finally:
        call.release()


def _make_call(store: Store, call: Call, *, limit: float, grace: float,
               pauses: Sequence[float], clock: Callable[[], datetime],
               after_command: Callable[[], None] | None) -> str | None:
    lock = store.try_lock_inbox(call.command)
    if lock is None:
        return None
    with lock:  # leaving unlocks, also for a child that still has the file open
        record = settle_interrupted(lock, now=clock(), pauses=pauses)
        mine = _current(store, call, record["positions"])
        if mine is None or paused(record["failure"], clock()):
            return None
        record["attempt"] = {"callId": call.id, "startedAt": _format_time(clock())}
        lock.write(record)
        try:
            script = lock.write_script()
        except (OSError, StoreError):
            last = "not started"
        else:
            last = run_command(script, inbox_environment(mine),
                               call.payload.encode("utf-8"), lock.fileno(),
                               limit=limit, grace=grace, started=call.release)
        if after_command is not None:
            after_command()
        _save(store, lock, record, call, last, now=clock(), pauses=pauses)
    if last is not None:
        store.log(f"call {call.id} of {' '.join(sorted(call.positions))} "
                  f"failed: {last}")
    return last or "ok"


def _save(store: Store, lock: InboxLock, record: dict[str, Any], call: Call,
          last: str | None, *, now: datetime, pauses: Sequence[float]) -> None:
    record["attempt"] = None
    if last is None:
        record["failure"] = None
        # of registrations that still exist, by id: one that was removed and
        # made again during the call keeps its own position
        positions = {**record["positions"],
                     **{key: after for key, (_, after) in call.positions.items()}}
        record["positions"] = {key: value for key, value in positions.items()
                               if store.registration(key) is not None}
    else:
        record["failure"] = failure_after(record["failure"], last, now=now,
                                          pauses=pauses)
    lock.write(record)


# -- the process --------------------------------------------------------------

def caller_environment(environ: Mapping[str, str]) -> dict[str, str]:
    """The environment of a caller: what a command may get, and where the
    callbacks directory is."""
    env = call_environment(environ)
    if environ.get(ENV_DIR):
        env[ENV_DIR] = environ[ENV_DIR]
    return env


def start_caller(call: Call, *, limit: float = TIME_LIMIT_S,
                 grace: float = KILL_GRACE_S, pauses: Sequence[float] = PAUSES_S,
                 env: Mapping[str, str] | None = None) -> subprocess.Popen:
    """Start the caller of `call` in a session of its own. The command goes to
    it on stdin, never as an argument. Whoever starts it reaps it. The call's
    launch locks are the caller's from here on, also when it cannot be started,
    which frees them."""
    fds = [hold.fileno() for hold in call.holds]
    request = {"command": call.command, "id": call.id, "payload": call.payload,
               "positions": call.positions, "holds": fds, "limit": limit,
               "grace": grace, "pauses": list(pauses)}
    try:
        caller = subprocess.Popen(
            [sys.executable, *FROM_SOURCE, "-P", "-m",
             "ralphd.cli.callbacks_caller"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, cwd="/", start_new_session=True,
            pass_fds=fds,
            env=caller_environment(os.environ) if env is None else dict(env))
    finally:
        for hold in call.holds:
            hold.hand_over()
    # one that died before it read makes no call, and the next look tries again
    with contextlib.suppress(BrokenPipeError), caller.stdin as stdin:
        stdin.write(json.dumps(request).encode("ascii"))
    return caller


def main() -> int:
    """Read one call from stdin and make it."""
    store = Store()
    try:
        request = json.load(sys.stdin.buffer)
        make_call(store, Call.from_json(request), limit=request["limit"],
                  grace=request["grace"], pauses=request["pauses"])
    except (OSError, StoreError, ValueError, KeyError, TypeError) as exc:
        # the class only: the message could quote the request
        store.log(f"the caller failed: {type(exc).__name__}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
