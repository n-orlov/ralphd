"""The launcher (PRD P.5): the one process on a node that starts engines.

An engine is never the worker's child. The launcher keeps, under its run root:

* ``.launcher.lock``: held for the launcher's life, so a second launcher of the run root is refused
  ``launcher_locked``;
* ``.launcher/state/<sha256 of the assignment id>.json``: one durable record per assignment id
  (assignment, run, epoch, state, reason, confirmed). No record is the state ``none``.

The run dir of a run is ``<run root>/<run id>``.

A request for an assignment that already has a record answers with it: nothing spawns twice and a
recorded state is not decided again. From ``none``:

* ``start`` takes the run's lock. Taken: ``starting`` is durable, the lock is released and the
  engine is spawned [`starting_before_spawn`]. A payload the launcher cannot hand to an engine is
  ``refused`` under the lock. A lock another holds is ``ambiguous`` (``lock_held``).
* ``cancel`` and ``stop`` take the run's lock first [`probe_before_never_started`]: taken,
  ``cancelled``; not taken, ``ambiguous``.

A never-started decision (``cancelled``, ``refused``) holds the run's lock until its record is
durable [`lock_held_across_decision`]. It is written twice: unconfirmed, and, only once that write
is durable, confirmed. An unconfirmed record is no state, whichever launcher finds it: it reads as
``none``, and the next request decides again, taking the lock first. So what a write that failed or
was cut short leaves on disk never becomes a decision without the lock.

A state whose write fails is not the assignment's state, even when its file can be read: the request
is refused ``io_error``, the state before it stands, and the next request decides from there. A
launcher syncs the records it finds when it opens, before it answers with one. It can find, and
answers with, a record whose write failed: ``starting`` or ``ambiguous``, neither of which says the
run never starts, or a confirmed decision, whose unconfirmed write was durable under the lock.

A payload is one JSON object the codec decodes, whose launch argument fits in one argument of a
process.

Requests are handled one at a time, each to its end, the spawn included: that is the serialization
of a run's requests.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ralphd.dist.lock import RunLock, try_lock_file
from ralphd.dist.protocol import codec, engine_records, launcher_wire, seam
from ralphd.dist.protocol.clock import Clock
from ralphd.dist.protocol.durable import (
    REAL,
    Filesystem,
    UnreadableRecord,
    read_record,
    write_record,
)
from ralphd.dist.protocol.frames import one_of

LOCK_FILE = ".launcher.lock"
STATE_DIR = os.path.join(".launcher", "state")

# the states that say no engine of the assignment will ever start
NEVER_STARTED: tuple[str, ...] = ("cancelled", "refused")

# Linux's bound on one argument of a process, its final NUL included
MAX_ARGUMENT_BYTES = 128 * 1024

# why the launcher refuses to start, or refuses a request
REFUSAL_REASONS: tuple[str, ...] = (
    "launcher_locked",
    "bad_request",
    "bad_run",
    "assignment_mismatch",
    "marker_missing",
    "io_error",
)


def _bool(value: Any) -> bool:
    if not isinstance(value, bool):
        raise codec.CodecError("not_allowed_value", type(value).__name__)
    return value


RECORD_FIELDS: dict[str, codec.Field] = {
    "assignment": codec.STR,
    "run": codec.STR,
    "epoch": codec.POS,
    "state": one_of(launcher_wire.RECORDED_STATES),
    "reason": codec.nullable(codec.STR),
    "confirmed": codec.Field("bool", _bool),  # false only for a never-started decision not yet known to be durable
}


class LauncherRefused(Exception):
    """The launcher refuses to start, or refuses a request and changes no state."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


def spawn_engine(argv: Sequence[str]) -> subprocess.Popen[bytes]:
    """Start an engine process in its own session, so what signals the launcher's does not reach it."""
    return subprocess.Popen(
        list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, start_new_session=True
    )


def state_path(run_root: str | os.PathLike[str], assignment: str) -> str:
    name = hashlib.sha256(assignment.encode("utf-8")).hexdigest() + ".json"
    return os.path.join(os.fspath(run_root), STATE_DIR, name)


def _is_run_id(run: str) -> bool:
    """One directory name directly under the run root, none of the run root's own dot files."""
    return bool(run) and not run.startswith(".") and "/" not in run and "\0" not in run and len(
        run.encode("utf-8")
    ) <= 255


def _is_payload(payload: str) -> bool:
    try:
        return isinstance(codec.decode(payload), dict)
    except codec.CodecError:
        return False


class Launcher:
    def __init__(
        self,
        *,
        run_root: str | os.PathLike[str],
        engine_command: Sequence[str],
        launch_timeout: float,
        clock: Clock,
        fs: Filesystem = REAL,
        spawn: Callable[[Sequence[str]], Any] = spawn_engine,
    ) -> None:
        """`launch_timeout` seconds on `clock` bound a spawn's wait for its engine's identity."""
        self.run_root = os.path.abspath(run_root)
        self.engine_command = list(engine_command)
        self.launch_timeout = launch_timeout
        self.clock = clock
        self.fs = fs
        self.spawn = spawn
        self.children: dict[str, Any] = {}  # assignment id -> what `spawn` returned for it
        # assignment id -> its state still, where the write of a new one failed
        self._standing: dict[str, dict[str, Any] | None] = {}
        self._lock: RunLock | None = None

    def open(self) -> None:
        """Take the run root for this launcher: `LauncherRefused("launcher_locked")` when held."""
        self.fs.make_dir(self.run_root)
        lock = try_lock_file(os.path.join(self.run_root, LOCK_FILE))
        if lock is None:
            raise LauncherRefused("launcher_locked", self.run_root)
        try:
            states = os.path.join(self.run_root, STATE_DIR)
            self.fs.make_dir(states)
            parents = (os.path.dirname(states), self.run_root, os.path.dirname(self.run_root))
            for directory in (states, *parents):  # `states`: a record renamed but not yet synced
                self.fs.fsync_dir(directory)
        except BaseException:
            lock.release()
            raise
        self._standing.clear()
        self._lock = lock

    def close(self) -> None:
        """Give the run root up. Engines run on."""
        lock, self._lock = self._lock, None
        if lock is not None:
            lock.release()

    def handle(self, request: Any) -> dict[str, Any]:
        """The reply to one request (a line or a decoded object) of `launcher_wire`."""
        if self._lock is None:
            raise RuntimeError("the launcher is not open")
        try:
            return self._handle(launcher_wire.decode_request(request))
        except codec.CodecError:
            return {"ok": False, "reason": "bad_request"}
        except LauncherRefused as exc:
            return {"ok": False, "reason": exc.reason}
        except OSError:
            return {"ok": False, "reason": "io_error"}

    def _handle(self, request: Mapping[str, Any]) -> dict[str, Any]:
        verb, run, assignment = request["verb"], request["run"], request["assignment"]
        if not _is_run_id(run):
            raise LauncherRefused("bad_run", run)
        try:
            record = self._read(assignment)
        except UnreadableRecord:  # never defaulted, never written over
            return {"ok": True, "state": "unreadable", "reason": None}
        if record is not None:
            if record["run"] != run or request.get("epoch", record["epoch"]) != record["epoch"]:
                raise LauncherRefused("assignment_mismatch", assignment)
        elif verb != "query":
            about = {"assignment": assignment, "run": run, "epoch": request["epoch"]}
            if verb == "start":
                record = self._start(about, request["payload"])
            else:
                record = self._end_before_start(about)
        if record is None:
            return {"ok": True, "state": "none", "reason": None}
        return {"ok": True, "state": record["state"], "reason": record["reason"]}

    def _run_dir(self, run: str) -> str:
        return os.path.join(self.run_root, run)

    def _read(self, assignment: str) -> dict[str, Any] | None:
        if assignment in self._standing:
            return self._standing[assignment]
        path = state_path(self.run_root, assignment)
        record = read_record(path, RECORD_FIELDS, self.fs)
        if record is not None and record["assignment"] != assignment:
            raise UnreadableRecord(path, "other_assignment")
        if record is not None and not record["confirmed"]:
            if record["state"] not in NEVER_STARTED:
                raise UnreadableRecord(path, "unconfirmed_state", record["state"])
            return None
        return record

    def _write(
        self,
        about: Mapping[str, Any],
        state: str,
        reason: str | None = None,
        *,
        former: dict[str, Any] | None = None,
        confirmed: bool = True,
    ) -> dict[str, Any]:
        """Record a new state in place of `former`, which stands when the write fails."""
        assignment = about["assignment"]
        path = state_path(self.run_root, assignment)
        record = {**about, "state": state, "reason": reason, "confirmed": confirmed}
        try:
            write_record(path, record, self.fs)
        except OSError:
            # the new record may be in place and not durable: no request reads it, and it is taken
            # back for the next launcher, when the disk allows
            self._standing[assignment] = former
            with contextlib.suppress(OSError):
                if former is None:
                    self.fs.unlink(path)
                    self.fs.fsync_dir(os.path.dirname(path))
                else:
                    write_record(path, former, self.fs)
            raise
        self._standing.pop(assignment, None)
        return record

    def _marker(self) -> str:
        path = engine_records.run_root_marker_path(self.run_root)
        try:
            marker = read_record(path, engine_records.RUN_ROOT_MARKER_FIELDS, self.fs)
        except UnreadableRecord as exc:
            raise LauncherRefused("marker_missing", str(exc)) from None
        if marker is None:
            raise LauncherRefused("marker_missing", path)
        return marker["identity"]

    def _start(self, about: dict[str, Any], payload: str) -> dict[str, Any]:
        marker = self._marker()
        run_dir = self._run_dir(about["run"])
        lock = self.fs.lock(run_dir)
        if lock is None:
            return self._write(about, "ambiguous", "lock_held")
        try:
            argument = engine_records.launch_argument(
                run_dir=run_dir,
                assignment=about["assignment"],
                epoch=about["epoch"],
                marker=marker,
                payload=payload,
            )
            if not _is_payload(payload) or len(argument.encode("utf-8")) >= MAX_ARGUMENT_BYTES:
                return self._decide_never_started(lock, about, "refused", "invalid_payload")
            if seam.enabled("starting_before_spawn"):
                record = self._write(about, "starting")
                self.fs.unlock(lock)  # the engine takes it
                return self._spawn(about, argument, record) or record
            self.fs.unlock(lock)
            return self._spawn(about, argument, None) or self._write(about, "starting")
        finally:
            self.fs.unlock(lock)

    def _spawn(
        self, about: dict[str, Any], argument: str, former: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """Spawn the engine. The record to answer with when there is none, else ``None``."""
        try:
            child = self.spawn([*self.engine_command, argument])
        except OSError:
            return self._write(about, "ambiguous", "spawn_failed", former=former)
        self.children[about["assignment"]] = child
        return None

    def _end_before_start(self, about: dict[str, Any]) -> dict[str, Any]:
        run_dir = self._run_dir(about["run"])
        if not seam.enabled("probe_before_never_started"):
            return self._write(about, "cancelled")
        lock = self.fs.lock(run_dir)
        if lock is None:
            return self._write(about, "ambiguous", "lock_held")
        try:
            return self._decide_never_started(lock, about, "cancelled")
        finally:
            self.fs.unlock(lock)

    def _decide_never_started(
        self, lock: RunLock, about: dict[str, Any], state: str, reason: str | None = None
    ) -> dict[str, Any]:
        """Record that no engine of the assignment will ever start, under the run's lock."""
        if not seam.enabled("lock_held_across_decision"):
            self.fs.unlock(lock)
        self._write(about, state, reason, confirmed=False)  # durable before it can be taken for one
        return self._write(about, state, reason)
