"""The launcher (PRD P.5): the one process on a node that starts engines.

An engine is never the worker's child. The launcher keeps, under its run root:

* ``.launcher.lock``: held for the launcher's life, so a second launcher of the run root is refused
  ``launcher_locked``;
* ``.launcher/generation.json``: how many launchers have opened the run root;
* ``.launcher/state/<sha256 of the assignment id>.json``: one durable record per assignment id
  (assignment, run, epoch, state, reason, confirmed and, of an ``exited`` one, outcome, evidence and
  mark). No record is the state ``none``;
* ``.launcher/effects/<sha256 of the assignment id>/<sha256 of the command id>.json``: what a
  ``cancel`` or ``stop`` did (assignment, run, epoch, command, effect, acting).

The run dir of a run is ``<run root>/<run id>``. A run root `open` creates is closed to group and
others, and ``python -m ralphd.dist.launcher`` refuses one that is not (``ralphd.dist.protocol.private``).

The run root holds a format mark (``ralphd.dist.protocol.upgrade``). Of b1's `open` refuses
``upgrade_needs_drain`` while a recorded state is ``starting``, ``live`` or ``ambiguous``, changing
nothing, and else gives it this format's, before the generation goes up. An effect without its end is no
cause. A run root without a mark is a1's and refused, as are a newer and an unreadable one.

A launcher starts before it answers anything (`open`): the generation goes up by one, its queue of
requests and children is empty, and it reconciles what the launchers before it left
[`launcher_start_reconcile`], under its own run root alone [`launcher_scoped`]. A ``starting`` or ``live`` assignment is ``live`` when the process of its
own identity record holds the run's lock (`process_holds_lock`: that it runs is not enough),
``exited`` (``record``) when the launcher can take the lock and the id's exit record is there, and
otherwise ``ambiguous``. A ``begin`` alone at ``none``, which acted on nothing, has its never-started
decision made under the lock: taken, ``cancelled``; not taken, ``ambiguous``. A record that cannot be
read, or not be made durable, is left as it is, and is settled at the first use that can. A write or a
lock that fails stops the start, and so does a failed sync of a directory that all records share.

With `numbered_starts`, which no process of the product passes yet, a start belongs to a request of
the worker (PRD P.5.7, P.5.9) and takes two steps; a ``start`` without a number is ``bad_request``.
Each step compares the request's number with the assignment's permit in the authority directory, once
everything else it needs is read, and so does the answer, as the last thing before it is given: a
request that is not the current one ends there, with no step, no record and no answer, and what waits
for it is let go [``request_bound``]. ``start`` writes ``starting``, with the number and the
stop timeout, sends ``SIGKILL`` to each engine of a lower epoch of the run, and is armed once none is
there: its own lower children are ended and the run's lock can be taken. Nothing waits for that. Until
then `poll` looks. A signal is sent under the authority lock, where the permit is compared, once the
process it goes to is identified. Only a signal that was sent starts the stop timeout: until one was, each
look tries to send it, and a stop timeout after one the request says ``predecessor_alive`` and is tried
again, the signal included, once per stop timeout. ``commit`` starts the engine of an armed request, once. A
``start`` with a newer number takes over a ``starting`` record that has no engine of this launcher.
What is armed or waited for is kept in memory alone.

The spawn of a numbered start holds the authority lock from its last check until process creation has
returned, so a refusal is stored before the check, or after the process exists (P.5.11, P.6). The permit is
the request's and ``committed``, and nothing in the authority directory bars the assignment
[``spawn_checks_refusals``]; the permit is written ``consumed``, and only then is the process created
[``permit_consumed_once``]. One that bars ends the request as a replaced one ends. A creation that fails
ends the assignment ``refused`` (``spawn_failed``), and so does a consumed permit whose write failed, once
it reads as written: this launcher made no process of it.

A request for an assignment that already has a record answers with it: nothing spawns twice and a
recorded state is not decided again. From ``none``:

* ``start`` takes the run's lock. Taken: ``starting`` is durable, the lock is released and the
  engine is spawned [`starting_before_spawn`]. A payload the launcher cannot hand to an engine is
  ``refused`` under the lock. A lock another holds is ``ambiguous`` (``lock_held``).
* ``cancel`` and ``stop`` take the run's lock first [`probe_before_never_started`]: taken,
  ``cancelled``; not taken, ``ambiguous``.

A ``cancel`` or ``stop`` has one effect per command id, durable before the reply
[`abort_effect_per_id`]; the one exception is a signal that was sent and could not be recorded, because a
read or a write failed: it is kept in memory as sent, is not sent again for that, and is written as soon as
it can be. An id that acts writes ``begin`` before it does and its effect after: ``cancelled``
for a never-started decision, ``signalled`` for a signal sent, ``uncertain`` when neither is shown. The
first such id is the assignment's only acting id. Every later id is ``none``, naming it, as is an id that finds the assignment already ended (naming nobody). At ``starting``
nothing is acted on: ``not_acted``, with no ``begin``; a numbered start that has no process is instead
cancelled for good, once the run's lock is to be had. An id has one effect
[`retry_keeps_command_id`]: a retry reads its record and repeats it. A ``begin`` without its effect (a
crash between) is no stop [`unfinished_stop_goes_on`]: while the identity-matched engine lives it is
signalled again under the same id, and else it is ``uncertain``; at ``none``, where nothing was acted
on, the decision is finished under the lock. A launcher that starts sends the signal again to each
``live`` engine that an earlier one had set out to stop.

A ``cancel`` or ``stop`` of a fenced copy says ``stop_timeout_seconds``, which the id's record keeps; the
first one recorded of an assignment is kept for every later order. The engine is sent `KILL_SIGNAL` that
long after the order, through its handle or the identity match, and so once per stop timeout until its end
is seen. A launcher that starts counts anew from its start. An order without one, an abort's or one whose
sender has none to say, sends `END_SIGNAL` only.

A ``live`` engine is sent a signal through a pidfd of the identity record's pid, once that
process is seen to have the identity's start time [`pidfd_signal`]: a pid another process now holds
is never signalled.

A never-started decision (``cancelled``, ``refused``) holds the run's lock until its record is
durable [`lock_held_across_decision`]. It is written twice: unconfirmed, and, only once that write
is durable, confirmed. An unconfirmed record is no state, whichever launcher finds it: it reads as
``none``, and the next request decides again, taking the lock first. So what a write that failed or
was cut short leaves on disk never becomes a decision without the lock.

A state whose write fails is not the assignment's state, even when its file can be read: the request
is refused ``io_error``, the state before it stands, and the next request decides from there. What an
earlier launcher left is made durable before any fact is taken from it: a record is read whole, then its
file and its directory are synced. While that fails nothing rests on the record, a signal and an answer
included: the use that needs it is ``io_error``, and the next one begins again. A launcher can find a record
whose write failed: ``starting``, which it then settles, ``ambiguous``, which does not say the run
never starts, or a confirmed decision, whose unconfirmed write was durable under the lock.

A payload is one JSON object the codec decodes, whose launch argument fits in one argument of a
process.

A ``starting`` assignment is ``live`` once the run dir's identity record matches the spawn: the
child's pid and start time, the assignment id, epoch and marker it was handed and its launch
argument. A child that ends before that is ``ambiguous`` (``identity_unmatched``)
[`unmatched_exit_ambiguous`] unless it exited with status 0, the id's exit record is there and the
launcher can take the run's lock. No match within the launch timeout is ``ambiguous``
(``launch_timeout``): what the launcher first sees once the timeout has passed, a match or an end,
is too late, since nothing shows it was there in time. The launcher kills nothing.

An end is ``exited`` with its evidence kind, and needs the run's lock taken by the launcher. Of a
``child`` of this launcher it needs the ``waitpid`` status: the outcome is the exit record's, or
with none ``failed``, or ``aborted`` for a death by signal that the launcher sent, or an effect record shows
it did [`signal_proves_abort`]. Of a ``live`` assignment the launcher did not spawn (an adopted
engine) it needs the exit record (``record``). Anything short of that is ``ambiguous``:
``lock_held``, ``no_exit_record``, ``identity_replaced`` (the identity record is no longer of the
matched engine's assignment, epoch and root), ``identity_unreadable`` or ``effect_unreadable``. An
adopted engine that is running and holds the lock stays ``live``.

The launcher looks at an engine when a request names its assignment, and `poll` looks at every
child. Requests and `poll` run one at a time, each to its end, the spawn included: that is the
serialization of a run's requests, and ``query`` reads the run's lock inside it
[`launcher_probe_serialized`], so it never reads the launcher's own lock of a decision as a holder.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import hashlib
import math
import os
import signal
import subprocess
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Any, NamedTuple

from ralphd.dist.lock import LockState, RunLock, process_holds_lock, read_lock, try_lock_file
from ralphd.dist.protocol import authority_dir, codec, engine_records, launcher_wire, private, seam, upgrade
from ralphd.dist.protocol.authority_dir import AUTHORITY_DIR, AuthorityDir, Held, Permit
from ralphd.dist.protocol.clock import Clock
from ralphd.dist.protocol.durable import (
    REAL,
    Filesystem,
    UnreadableRecord,
    is_absent,
    is_temporary,
    read_record,
    sync_file,
    write_record,
)
from ralphd.dist.protocol.frames import EXIT_EVIDENCE, object_of, one_of

LOCK_FILE = ".launcher.lock"
GENERATION_FILE = os.path.join(".launcher", "generation.json")
STATE_DIR = os.path.join(".launcher", "state")
EFFECTS_DIR = os.path.join(".launcher", "effects")

# seconds between the server's looks at the launcher's children
POLL_SECONDS = 0.05

GENERATION_FIELDS: dict[str, codec.Field] = {"generation": codec.POS}

# how far the effect record of one command id got
EFFECTS: tuple[str, ...] = ("begin", "cancelled", "signalled", "none", "uncertain", "not_acted")
EFFECT_FIELDS: dict[str, codec.Field] = {
    "assignment": codec.STR,
    "run": codec.STR,  # with the epoch, what a `begin` at `none` is finished from
    "epoch": codec.POS,
    "command": codec.STR,
    "effect": one_of(EFFECTS),
    "acting": codec.nullable(codec.STR),  # of `none`: the id that acts
}
# the effects of an id that wrote `begin`: the assignment's acting id
ACTING: tuple[str, ...] = ("begin", "cancelled", "signalled", "uncertain")

# what the record of an id that ordered the end of a fenced copy holds beside them (P.7.3): the seconds
# after which the engine is sent `KILL_SIGNAL`, and whether it was
ORDER_FIELDS: dict[str, codec.Field] = {"stop_timeout_seconds": codec.POS, "killed": codec.BOOL}

# what a `cancel` or `stop` sends a live engine, and what follows for a fenced copy that does not end
END_SIGNAL = signal.SIGTERM
KILL_SIGNAL = signal.SIGKILL

# the states that keep an a1 run root from being upgraded
_UNDRAINED: tuple[str, ...] = ("starting", "live", "ambiguous")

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
    "generation_unreadable",
    "io_error",
    "launcher_mismatch",
    upgrade.UNDRAINED,
    *upgrade.MARK_REFUSALS,
    private.NOT_PRIVATE,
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
    "outcome": codec.nullable(one_of(engine_records.OUTCOMES)),  # these three: of `exited` alone
    "evidence": codec.nullable(one_of(EXIT_EVIDENCE)),
    "mark": codec.nullable(object_of(engine_records.MARK_FIELDS)),
}

# what the record of a numbered start holds beside them, in every state it goes through
NUMBERED_FIELDS: dict[str, codec.Field] = {"number": codec.POS, "stop_timeout_seconds": codec.POS}

_ABOUT = ("assignment", "run", "epoch")
_EXIT = ("outcome", "evidence", "mark")


class LauncherRefused(Exception):
    """The launcher refuses to start, or refuses a request and changes no state."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


class NotCurrent(Exception):
    """A numbered request is not the current one of its assignment: it ends, with no answer (P.5.7)."""


@contextlib.contextmanager
def _refusing() -> Iterator[None]:
    """What the format mark refuses inside is this launcher's refusal."""
    try:
        yield
    except upgrade.Refused as exc:
        raise LauncherRefused(exc.reason, exc.detail) from None


def spawn_engine(argv: Sequence[str]) -> subprocess.Popen[bytes]:
    """Start an engine process in its own session, so what signals the launcher's does not reach it."""
    return subprocess.Popen(
        list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, start_new_session=True
    )


class Child(NamedTuple):
    """An engine this launcher spawned and has not reaped."""

    process: Any  # what `spawn` returned: a `pid`, and `poll()` giving the `waitpid` status
    start_time: int | None
    marker: str
    argument: str
    deadline: float  # by which the launcher sees its match or its end, on the launcher's clock
    run: str
    epoch: int
    in_time: bool = False  # it did: a state whose write failed is still written after the deadline


@dataclasses.dataclass
class Start:
    """A numbered start that has no engine yet: waiting for a lower epoch to be gone, or armed."""

    about: dict[str, Any]  # `_ABOUT` and `NUMBERED_FIELDS`
    payload: str
    history: bool
    # of the next try, on the launcher's clock: a stop timeout after the last signal that was sent, or after
    # the last try once ``predecessor_alive``; ``None`` while no signal was sent, so each `poll` tries
    due: float | None = None
    not_before: float = -math.inf  # after something that could not be read: no `poll` looks before
    compare: float = -math.inf  # of the next comparison of the permit at a try that sent no signal
    look: bool = False  # the next `poll` looks, after a signal
    alive: bool = False  # ``predecessor_alive``
    armed: bool = False
    consuming: bool = False  # the launcher set out to write the permit ``consumed`` and made no process
    failed: bool = False  # it will make none: the end ``refused`` is still to be recorded


@dataclasses.dataclass
class Stopping:
    """An engine that a `cancel` or `stop` is still to end: kept in memory, and made anew from the effect
    records at a launcher's start."""

    again: bool = False  # `END_SIGNAL` is still to be sent again, for a stop of an earlier launcher
    timeout: int | None = None  # of a fenced copy
    due: float = math.inf  # of `KILL_SIGNAL`, on the launcher's clock


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def state_path(run_root: str | os.PathLike[str], assignment: str) -> str:
    return os.path.join(os.fspath(run_root), STATE_DIR, _digest(assignment) + ".json")


def effect_path(run_root: str | os.PathLike[str], assignment: str, command: str) -> str:
    name = _digest(command) + ".json"
    return os.path.join(os.fspath(run_root), EFFECTS_DIR, _digest(assignment), name)


def _record_at(path: str, fs: Filesystem) -> dict[str, Any] | None:
    """The state record at `path`, with the members of a numbered start where it has them."""
    record = read_record(path, None, fs)
    if record is None:
        return None
    fields = {**RECORD_FIELDS, **NUMBERED_FIELDS} if "number" in record else RECORD_FIELDS
    try:
        return codec.decode_object(record, fields)
    except codec.CodecError as exc:
        raise UnreadableRecord(path, exc.reason, exc.detail) from None


def _effect_at(path: str, fs: Filesystem) -> dict[str, Any] | None:
    """The effect record at `path`, with the members of a fenced copy's order where it has them."""
    record = read_record(path, None, fs)
    if record is None:
        return None
    fields = {**EFFECT_FIELDS, **ORDER_FIELDS} if "stop_timeout_seconds" in record else EFFECT_FIELDS
    try:
        return codec.decode_object(record, fields)
    except codec.CodecError as exc:
        raise UnreadableRecord(path, exc.reason, exc.detail) from None


def _is_of(identity: Mapping[str, Any], record: Mapping[str, Any], marker: str) -> bool:
    """Whether the identity record is of the record's assignment, on this run root."""
    return (identity["assignment"], identity["epoch"], identity["marker"]) == (
        record["assignment"], record["epoch"], marker,
    )


def _exit_record(
    identity: Mapping[str, Any] | None, record: Mapping[str, Any], marker: str
) -> Mapping[str, Any] | None:
    if identity is None or not _is_of(identity, record, marker):
        return None
    ended = identity["exit"]
    return ended if ended is not None and ended["assignment"] == record["assignment"] else None


def _records_of(directory: str) -> list[str]:
    """The record files of one of the launcher's directories, leftovers of a cut-off write aside."""
    with os.scandir(directory) as entries:
        return sorted(entry.path for entry in entries if not is_temporary(entry.name))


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
        format_mark: int = upgrade.FORMAT,
        numbered_starts: bool = False,
    ) -> None:
        """`launch_timeout` seconds on `clock` bound a spawn's wait for its engine's identity.
        `format_mark` is the format of the run root's mark that the launcher is of. With
        `numbered_starts` a start is armed and then committed."""
        self.run_root = os.path.abspath(run_root)
        self.engine_command = list(engine_command)
        self.launch_timeout = launch_timeout
        self.clock = clock
        self.fs = fs
        self.spawn = spawn
        self.format_mark = format_mark
        self.numbered_starts = numbered_starts
        self.authority = AuthorityDir(self.run_root, fs=fs)
        self.starts: dict[str, Start] = {}  # by assignment id
        self.generation = 0  # of the last `open`
        self.children: dict[str, Child] = {}  # by assignment id
        self.serial = threading.Lock()  # held by each request and each `poll`, to its end
        # assignment id -> its state still, where the write of a new one failed
        self._standing: dict[str, dict[str, Any] | None] = {}
        # effect record path -> the record still, likewise
        self._standing_effects: dict[str, dict[str, Any] | None] = {}
        # effect record path -> a record of a signal that was sent, which is still to be written (P.7.4)
        self._unwritten: dict[str, dict[str, Any]] = {}
        self.stopping: dict[str, Stopping] = {}  # by assignment id
        # assignments whose engine this launcher signalled for a `cancel` or `stop`, and whether with
        # `KILL_SIGNAL`: it happened, whatever can be read or written since (P.7.4)
        self._sent: dict[str, bool] = {}
        self._unsaid: set[str] = set()  # those whose effect records were not read since the signal
        # effect directories whose stop is still to be taken up, and when each is looked at next
        self._untaken: dict[str, float] = {}
        # what the launchers before this one left and this one has not yet made durable: paths of state
        # records, and effect directories. No fact is taken from one before it is (`_confirm`)
        self._owed: set[str] = set()
        self._unsettled: set[str] = set()  # paths of state records that the start could not settle
        self._lock: RunLock | None = None

    def open(self) -> None:
        """Take the run root for this launcher and reconcile what the launchers before it left.

        `LauncherRefused("launcher_locked")` when another holds the run root. An `OSError` leaves the
        launcher closed.
        """
        self._find_run_root()
        lock, unmarked = self._taken()
        try:
            if unmarked:
                upgrade.write_mark(self._mark_path(), self.fs, value=self.format_mark)
            states = os.path.join(self.run_root, STATE_DIR)
            effects = os.path.join(self.run_root, EFFECTS_DIR)
            self.fs.make_dir(states)
            self.fs.make_dir(effects)
            self.fs.make_dir(os.path.join(self.run_root, AUTHORITY_DIR), 0o700)  # closed (P.6)
            with os.scandir(effects) as entries:
                of_assignments = [entry.path for entry in entries if entry.is_dir()]
            owed = {*_records_of(states), *of_assignments}
            parents = (os.path.dirname(states), self.run_root, os.path.dirname(self.run_root))
            for directory in (states, effects, *parents):  # what these do not name is durably absent
                self.fs.fsync_dir(directory)
            self._bump_generation()
            self.children.clear()
            self.starts.clear()
            self._standing.clear()
            self._standing_effects.clear()
            self._unwritten.clear()
            self.stopping.clear()
            self._sent.clear()
            self._unsaid.clear()
            self._untaken.clear()
            self._unsettled.clear()
            self._owed = owed
            if seam.enabled("launcher_start_reconcile"):
                self._reconcile()
            else:  # disabled: an engine of an earlier launcher is taken to have died with it
                for path in _records_of(states):
                    self._settle_row(path, looked_at=False)
            self._carry_stops()  # the stops that an earlier launcher left unfinished
        except BaseException:
            lock.release()
            raise
        self._lock = lock

    def close(self) -> None:
        """Give the run root up. Engines run on."""
        lock, self._lock = self._lock, None
        if lock is not None:
            lock.release()

    def handle(self, request: Any) -> dict[str, Any] | None:
        """The reply to one request (a line or a decoded object) of `launcher_wire`; ``None``, for no
        answer, where it is not the current one of its assignment, or is replaced while it is handled."""
        if self._lock is None:
            raise RuntimeError("the launcher is not open")
        try:
            decoded = launcher_wire.decode_request(request)
            if decoded["verb"] == "query" and not seam.enabled("launcher_probe_serialized"):
                return self._handle(decoded)
            with self.serial:
                return self._handle(decoded)
        except codec.CodecError:
            return {"ok": False, "reason": "bad_request"}
        except NotCurrent:
            return None
        except LauncherRefused as exc:
            return {"ok": False, "reason": exc.reason}
        except (OSError, UnreadableRecord):  # of a permit that was not read: nothing is decided
            return {"ok": False, "reason": "io_error"}

    def poll(self) -> None:
        """Look at every child once: match its identity, apply the launch timeout, reap it. Then go on
        with each numbered start that waits for a lower epoch, or for its end after a spawn that made no
        process.

        One whose record cannot be read or written now is left for the next look; such a start is looked
        at again once per stop timeout.
        """
        with self.serial:
            for assignment in list(self.children):
                try:
                    record = self._read(assignment)
                    if record is not None:
                        self._observe(record)
                except (OSError, UnreadableRecord):
                    continue
            for assignment, start in list(self.starts.items()):
                try:
                    if start.consuming:
                        if self.clock.monotonic() >= start.not_before:
                            self._settle_consuming(start)
                    elif not start.armed:
                        self._go_on(start)
                except NotCurrent:  # let go
                    continue
                except (OSError, UnreadableRecord, LauncherRefused):
                    start.look = False
                    start.not_before = self.clock.monotonic() + start.about["stop_timeout_seconds"]
            self._write_sent()
            self._carry_stops()

    def _root(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Say which run root this is; a worker of another one is refused [``run_root_binding``]."""
        mine = {**engine_records.run_root_place(self.run_root), "marker": self._marker()}
        if seam.enabled("run_root_binding") and any(request[name] != value for name, value in mine.items()):
            raise LauncherRefused("launcher_mismatch", self.run_root)
        return {"ok": True, **mine}

    def _handle(self, request: Mapping[str, Any]) -> dict[str, Any]:
        if request["verb"] == "root":
            return self._root(request)
        verb, run, assignment = request["verb"], request["run"], request["assignment"]
        if not engine_records.is_run_id(run):
            raise LauncherRefused("bad_run", run)
        if verb == "commit" or (verb == "start" and "number" in request):
            if not self.numbered_starts:
                raise LauncherRefused("bad_request", verb)
            return self._numbered(request)
        if verb == "start" and self.numbered_starts:
            raise LauncherRefused("bad_request", "a start without a number")
        ends = verb in ("cancel", "stop")
        effect = acting = None
        try:
            record = self._read(assignment)
        except UnreadableRecord:  # never defaulted, never written over
            reply = self._reply(verb, run, None, state="unreadable")
        else:
            if record is not None:
                if record["run"] != run or request.get("epoch", record["epoch"]) != record["epoch"]:
                    raise LauncherRefused("assignment_mismatch", assignment)
                record = self._observe(record)
            if verb == "start" and record is None:
                about = {"assignment": assignment, "run": run, "epoch": request["epoch"]}
                record = self._start(about, request["payload"], history=request.get("history", False))
            elif ends:
                about = {"assignment": assignment, "run": run, "epoch": request["epoch"]}
                record, effect, acting = self._end(
                    about, record, request["command"], request.get("stop_timeout_seconds")
                )
            reply = self._reply(verb, run, record)
        if ends:
            reply.update(effect=effect, acting=acting)
        return reply

    def _reply(
        self, verb: str, run: str, record: Mapping[str, Any] | None, *, state: str = "none"
    ) -> dict[str, Any]:
        state = state if record is None else record["state"]
        reply = {"ok": True, "state": state, "reason": None if record is None else record["reason"]}
        if verb == "query" or state == "exited":
            reply.update({name: None if record is None else record[name] for name in _EXIT})
        if verb == "query":
            reply.update(self._read_run_lock(self._run_dir(run)))
        return reply

    def _read_run_lock(self, run_dir: str) -> dict[str, Any]:
        reading = read_lock(run_dir)
        if reading is LockState.HELD:
            identity = self._engine_on_lock(run_dir)
            if identity is not None:
                holder = {name: identity[name] for name in ("assignment", "epoch", "marker")}
                return {"lock": reading.value, "holder": holder}
            # its engine may have given it up between the two looks: a free lock, no foreign holder
            reading = read_lock(run_dir)
        return {"lock": reading.value, "holder": None}

    def _engine_on_lock(self, run_dir: str) -> dict[str, Any] | None:
        """The run dir's identity record, when the process it names holds the run's lock now.

        Ask it of a lock that reads held. A process on its way out is taken to hold it still: it shows
        no descriptor before the kernel has released the lock.
        """
        try:
            identity = self._identity(run_dir)
        except UnreadableRecord:
            return None
        if identity is None or not (
            process_holds_lock(identity["pid"], run_dir) or engine_records.proc_exiting(identity["pid"])
        ):
            return None
        # asked last: with the identity's start time still, the pid was that process's all along
        return identity if engine_records.proc_running(identity["pid"], identity["start_time"]) else None

    # ---- launcher start ------------------------------------------------------------------------

    def _find_run_root(self) -> None:
        """Make the run root where there is none. At the format whose value is read it is made with its
        mark."""
        with _refusing():
            upgrade.make_marked(self.run_root, self.format_mark, self.fs)

    def _taken(self) -> tuple[RunLock, bool]:
        """The run root's lock, and whether the run root still needs its mark. It is judged under the
        lock. One without the lock's file is judged first, so that a refusal makes nothing there; then
        the file gets its name with its lock already held, and only where no launcher has made one since:
        else all of it is judged anew."""
        path = os.path.join(self.run_root, LOCK_FILE)
        while is_absent(path, self.fs):
            unmarked = self._require_format()
            lock = self._new_lock(path)
            if lock is not None:
                return lock, unmarked
        lock = try_lock_file(path)
        if lock is None:
            raise LauncherRefused("launcher_locked", self.run_root)
        try:
            return lock, self._require_format()
        except BaseException:
            lock.release()
            raise

    def _new_lock(self, path: str) -> RunLock | None:
        """The held lock of the new file at `path`; ``None``, with nothing left of this try, where
        another launcher made that file first."""
        fd, temporary = self.fs.create_temp(self.run_root, LOCK_FILE)
        lock = RunLock(path, fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # nobody else has it open
            self.fs.rename_new(temporary, path)
        except BaseException as exc:
            lock.release()
            with contextlib.suppress(OSError):
                self.fs.unlink(temporary)
            if isinstance(exc, FileExistsError):
                return None
            raise
        return lock

    def _mark_path(self) -> str:
        return os.path.join(self.run_root, upgrade.RUN_ROOT_MARK)

    def _require_format(self) -> bool:
        """Whether the run root still needs its format mark, for a launcher that may keep it; else its
        refusal. Nothing is changed (C.8, B.5)."""
        with _refusing():
            return upgrade.judge(self._mark_path(), self.format_mark, self._undrained, self.fs)

    def _undrained(self) -> list[str]:
        """What keeps an unmarked or b1's run root from being upgraded: each state that is ``starting``,
        ``live`` or ``ambiguous``, or cannot be read. A listing that fails is
        a cause too, and so is a failed sync of the states that read as settled: nothing shows that the
        run root is drained, or that it stays so."""
        states = os.path.join(self.run_root, STATE_DIR)
        try:
            try:
                found = _records_of(states)
            except FileNotFoundError:
                if os.path.islink(states):
                    raise
                found = []
        except OSError as exc:
            return [f"the state records cannot be listed: {exc}"]
        causes = []
        for one in found:
            try:
                row = _record_at(one, self.fs)
            except UnreadableRecord as exc:
                causes.append(f"a state record cannot be read: {exc}")
                continue
            if row is not None and row["state"] in _UNDRAINED:
                causes.append(upgrade.cause(row["assignment"], row["run"], row["state"]))
        if found and not causes:
            try:
                self.fs.fsync_dir(states)  # a state renamed but not yet synced when its writer died
            except OSError as exc:
                causes.append(f"the state records cannot be made durable: {exc}")
        return causes

    def _bump_generation(self) -> None:
        path = os.path.join(self.run_root, GENERATION_FILE)
        try:
            record = read_record(path, GENERATION_FIELDS, self.fs)
        except UnreadableRecord as exc:
            raise LauncherRefused("generation_unreadable", str(exc)) from None
        self.generation = 1 if record is None else record["generation"] + 1
        write_record(path, {"generation": self.generation}, self.fs)

    def _reconcile(self) -> None:
        """Settle what the launchers before this one left under its run root, and nothing else: what a
        launcher of another node keeps is that launcher's alone [``launcher_scoped``]."""
        self._reconcile_run_root()
        if seam.enabled("launcher_scoped"):
            return
        # disabled, a start settles what every launcher beside this run root keeps too
        with os.scandir(os.path.dirname(self.run_root)) as entries:
            beside = [one.path for one in entries if os.path.isdir(os.path.join(one.path, STATE_DIR))]
        for run_root in beside:
            if run_root != self.run_root:
                Launcher(
                    run_root=run_root,
                    engine_command=self.engine_command,
                    launch_timeout=self.launch_timeout,
                    clock=self.clock,
                    fs=self.fs,
                )._reconcile_run_root()

    def _reconcile_run_root(self) -> None:
        """Settle every `starting` and `live` row, and finish every `begin` alone at `none`."""
        for path in _records_of(os.path.join(self.run_root, STATE_DIR)):
            self._settle_row(path)
        for directory in _records_of(os.path.join(self.run_root, EFFECTS_DIR)):
            self._finish_begin(directory)
            self._untaken[directory] = -math.inf  # what is left to stop: `_carry_stops`

    def _settle_row(self, path: str, *, looked_at: bool = True) -> None:
        try:
            row = _record_at(path, self.fs)
            if row is None or path != state_path(self.run_root, row["assignment"]):
                return
            record = self._read(row["assignment"])
        except (OSError, UnreadableRecord):  # never written over; settled once it can be read and synced
            self._unsettled.add(path)
            return
        if record is not None and record["state"] in ("starting", "live") and engine_records.is_run_id(record["run"]):
            if looked_at:
                self._observe_adopted(record)
            else:
                self._write_exit(record, "failed", "record", None)

    def _effects_in(self, directory: str) -> tuple[str, dict[str, dict[str, Any]]] | None:
        """The assignment id and effect records of `directory`; ``None`` where it holds none of it."""
        paths = _records_of(directory)
        first = _effect_at(paths[0], self.fs) if paths else None
        if first is None:
            return None
        assignment = first["assignment"]
        if directory != os.path.dirname(effect_path(self.run_root, assignment, "")):
            return None
        return assignment, self._effects(assignment)

    def _finish_begin(self, directory: str) -> None:
        """The never-started decision of the assignment of `directory` that a `begin` alone left open. What
        cannot be read or made durable now is left to `_carry_stops`."""
        try:
            found = self._effects_in(directory)
            if found is None:
                return
            assignment, effects = found
            if self._read(assignment) is not None:
                return  # not at `none`
        except (OSError, UnreadableRecord):  # nothing is known to be undone: nothing is decided
            return
        self._finish(effects)

    def _finish(self, effects: Mapping[str, dict[str, Any]]) -> None:
        """The never-started decision of a `begin` among the `effects` of an assignment at `none`."""
        for one in effects.values():
            if one["effect"] == "begin" and engine_records.is_run_id(one["run"]):
                self._never_start({name: one[name] for name in _ABOUT}, one)
                return

    def _take_up_stop(self, directory: str) -> None:
        """What a `cancel` or `stop` of an earlier launcher left to be done to the `live` engine of the
        assignment of `directory`. A ``begin`` without its ``signalled`` is no stop, and one whose engine
        lives has not ended it: the engine is signalled again under the same id
        [``unfinished_stop_goes_on``], unless this launcher did so already for a request. A fenced copy is
        killed a stop timeout from now."""
        found = self._effects_in(directory)
        if found is None:
            return
        assignment, effects = found
        record = self._read(assignment)
        if record is None:
            self._finish(effects)  # which the start could not read
            return
        if self._observe(record)["state"] != "live":
            return
        acting = any(one["effect"] in ("begin", "signalled") for one in effects.values())
        if acting and assignment not in self._sent and seam.enabled("unfinished_stop_goes_on"):
            self.stopping.setdefault(assignment, Stopping()).again = True
        for one in effects.values():
            if "stop_timeout_seconds" in one:
                self._fence(assignment, one["stop_timeout_seconds"])

    def _fence(self, assignment: str, timeout: int) -> None:
        """The copy of `assignment` is fenced: it is killed `timeout` seconds after it was first ordered to
        end with a stop time. Ordered again, whatever time that order says, it is killed neither sooner
        nor later for it."""
        stopping = self.stopping.setdefault(assignment, Stopping())
        if stopping.timeout is None:
            stopping.timeout, stopping.due = timeout, self.clock.monotonic() + timeout

    def _carry_stops(self) -> None:
        """Take up what an earlier launcher left to be stopped, and go on with each stop that has something
        left to do. What cannot be read stays to be taken up, and is looked at again once per default stop
        timeout; a stop that cannot be looked at now is left for the next look."""
        for directory, since in list(self._untaken.items()):
            if since > -math.inf and self.clock.monotonic() < since:
                continue
            try:
                self._take_up_stop(directory)
            except (OSError, UnreadableRecord):
                self._untaken[directory] = self.clock.monotonic() + launcher_wire.STOP_TIMEOUT_DEFAULT
            else:
                del self._untaken[directory]
        for assignment, stopping in list(self.stopping.items()):
            try:
                self._carry_stop(assignment, stopping)
            except (OSError, UnreadableRecord, LauncherRefused):
                continue

    def _carry_stop(self, assignment: str, stopping: Stopping) -> None:
        record = self._read(assignment)
        if record is not None:
            record = self._observe(record)
        if record is None or record["state"] not in ("starting", "live"):
            del self.stopping[assignment]  # ended, or nothing this launcher signals
            return
        if record["state"] != "live":
            return
        now = self.clock.monotonic()
        kill = now >= stopping.due
        if not (kill or stopping.again):
            return
        if kill:
            stopping.due = now + stopping.timeout  # once per stop timeout, until the end is seen
        if self._stop(record, kill=kill):
            self._unsaid.add(assignment)
            self._write_sent()

    # ---- what became of an engine -------------------------------------------------------------

    def _identity(self, run_dir: str) -> dict[str, Any] | None:
        path = engine_records.identity_path(run_dir)
        return read_record(path, engine_records.IDENTITY_FIELDS, self.fs)

    def _observe(self, record: dict[str, Any]) -> dict[str, Any]:
        """The record after a look at its engine, a new state written when there is one."""
        assignment, state = record["assignment"], record["state"]
        child = self.children.get(assignment)
        if state not in ("starting", "live"):
            if child is not None and child.process.poll() is not None:
                del self.children[assignment]  # reaped
            return record
        if child is None:
            # an earlier launcher's engine; its `starting` was settled when this one started, if it could be
            unsettled = state_path(self.run_root, assignment) in self._unsettled
            return self._observe_adopted(record) if state == "live" or unsettled else record
        # the status first: an ended child writes no more, so the records read after it are final
        status = child.process.poll()
        if status is None:
            return self._match(record, child) if state == "starting" else record
        if state == "starting" and not self._in_time(assignment, child):
            record = self._write(record, "ambiguous", "launch_timeout", former=record)
        elif state == "starting" and seam.enabled("unmatched_exit_ambiguous"):
            record = self._unmatched_exit(record, child, status)
        else:
            record = self._child_exit(record, child, status)
        del self.children[assignment]
        return record

    def _in_time(self, assignment: str, child: Child) -> bool:
        """Whether the match or end just seen is within the launch timeout, or was at an earlier look.

        Asked after the look, so what it saw was there before the clock was read.
        """
        if child.in_time:
            return True
        if self.clock.monotonic() >= child.deadline:
            return False
        self.children[assignment] = child._replace(in_time=True)
        return True

    def _match(self, record: dict[str, Any], child: Child) -> dict[str, Any]:
        try:
            identity = self._identity(self._run_dir(record["run"]))
        except UnreadableRecord:
            identity = None
        if (
            identity is not None
            and _is_of(identity, record, child.marker)
            and (identity["pid"], identity["start_time"]) == (child.process.pid, child.start_time)
            and identity["argv"][-1:] == [child.argument]
            and self._in_time(record["assignment"], child)
        ):
            return self._write(record, "live", former=record)
        if self.clock.monotonic() >= child.deadline:
            return self._write(record, "ambiguous", "launch_timeout", former=record)
        return record

    def _unmatched_exit(self, record: dict[str, Any], child: Child, status: int) -> dict[str, Any]:
        """A child ended before it was matched: `exited` only if the run is shown completed."""
        run_dir = self._run_dir(record["run"])
        lock = self.fs.lock(run_dir)
        try:
            ended = None
            if lock is not None and status == 0:
                try:
                    ended = _exit_record(self._identity(run_dir), record, child.marker)
                except UnreadableRecord:
                    ended = None
            if ended is None:
                return self._write(record, "ambiguous", "identity_unmatched", former=record)
            return self._write_exit(record, ended["outcome"], "child", ended["mark"])
        finally:
            if lock is not None:
                self.fs.unlock(lock)

    def _child_exit(self, record: dict[str, Any], child: Child, status: int) -> dict[str, Any]:
        run_dir = self._run_dir(record["run"])
        lock = self.fs.lock(run_dir)
        if lock is None:
            return self._write(record, "ambiguous", "lock_held", former=record)
        try:
            try:
                identity = self._identity(run_dir)
            except UnreadableRecord:
                return self._write(record, "ambiguous", "identity_unreadable", former=record)
            matched = record["state"] == "live"
            if matched and identity is not None and not _is_of(identity, record, child.marker):
                return self._write(record, "ambiguous", "identity_replaced", former=record)
            ended = _exit_record(identity, record, child.marker)
            if ended is not None:
                return self._write_exit(record, ended["outcome"], "child", ended["mark"])
            outcome = "failed"
            if status < 0:  # death by signal
                try:
                    if self._signalled(record["assignment"]) and seam.enabled("signal_proves_abort"):
                        outcome = "aborted"
                except UnreadableRecord:
                    return self._write(record, "ambiguous", "effect_unreadable", former=record)
            return self._write_exit(record, outcome, "child", None)
        finally:
            self.fs.unlock(lock)

    def _observe_adopted(self, record: dict[str, Any]) -> dict[str, Any]:
        run_dir = self._run_dir(record["run"])
        try:
            marker = self._marker()
        except LauncherRefused:
            marker = None  # no identity record is known to be of this run root
        lock = self.fs.lock(run_dir)
        if lock is None:
            holder = self._engine_on_lock(run_dir)
            if holder is not None and marker is not None and _is_of(holder, record, marker):
                # its own engine holds the lock: it runs on, `live`
                if record["state"] == "live":
                    return record
                return self._write(record, "live", former=record)
            # it may have ended between the two looks, its exit record written: only a lock that is
            # still not to be had is another's
            lock = self.fs.lock(run_dir)
            if lock is None:
                return self._write(record, "ambiguous", "lock_held", former=record)
        try:
            try:
                identity = self._identity(run_dir)
            except UnreadableRecord:
                return self._write(record, "ambiguous", "identity_unreadable", former=record)
            ended = None if marker is None else _exit_record(identity, record, marker)
            if ended is None:
                return self._write(record, "ambiguous", "no_exit_record", former=record)
            return self._write_exit(record, ended["outcome"], "record", ended["mark"])
        finally:
            self.fs.unlock(lock)

    def _signalled(self, assignment: str) -> bool:
        """Whether the launcher signalled the assignment's engine: it did, or an effect record shows that
        one did."""
        return assignment in self._sent or any(
            one["effect"] == "signalled" or one.get("killed") for one in self._effects(assignment).values()
        )

    # ---- cancel and stop -----------------------------------------------------------------------

    def _end(
        self, about: dict[str, Any], record: dict[str, Any] | None, command: str, timeout: int | None
    ) -> tuple[dict[str, Any] | None, str, str | None]:
        """A `cancel` or `stop`, with the stop `timeout` of one for a fenced copy: the assignment's record
        after it, and the id's effect and acting id."""
        assignment = about["assignment"]
        self._write_sent()
        order = None if timeout is None else {"stop_timeout_seconds": timeout, "killed": False}
        try:
            effects = self._effects(assignment)
        except UnreadableRecord as exc:  # any id may have acted: nothing is done, nothing written over
            if exc.reason == "io_error" and assignment in self._sent:
                raise  # no `uncertain` of an engine that was signalled: asked again, what was sent is told
            return record, "uncertain", None
        if any((one["run"], one["epoch"]) != (about["run"], about["epoch"]) for one in effects.values()):
            raise LauncherRefused("assignment_mismatch", assignment)  # at `none` only these say so
        state = "none" if record is None else record["state"]
        if timeout is not None:  # the stop time first recorded of the assignment is the one it keeps
            kept = (one["stop_timeout_seconds"] for one in effects.values() if "stop_timeout_seconds" in one)
            timeout = next(kept, timeout)
            order = {**order, "stop_timeout_seconds": timeout}
        own = effects.get(command)
        if own is not None and seam.enabled("retry_keeps_command_id"):
            if own["effect"] == "begin":
                if state == "none":  # it acted on nothing: its decision is still to be made
                    return self._never_start(about, own)
                if state == "starting" and self._waits(record):  # no process: likewise
                    cancelled = self._cancel_waiting(record, about, command, own)
                    return (*cancelled, None) if cancelled else (record, "not_acted", None)
                # unfinished: the engine that lives is signalled again; of any other, nothing is shown
                sent = state == "live" and seam.enabled("unfinished_stop_goes_on") and self._stop(record)
                own = self._write_effect(about, command, "signalled" if sent else "uncertain", former=own)
            if order is not None and state in ("starting", "live"):
                if "stop_timeout_seconds" not in own:  # the copy was fenced after the id was first given
                    own = self._write_effect(
                        about, command, own["effect"], acting=own["acting"], former=own, order=order
                    )
                self._fence(assignment, timeout)
            return record, own["effect"], own["acting"]
        acting = next(
            (other for other, one in effects.items() if other != command and one["effect"] in ACTING), None
        )
        former = own
        if acting is not None and seam.enabled("abort_effect_per_id"):
            effect = "none"
        elif state == "starting" and (cancelled := self._cancel_waiting(record, about, command, own)):
            return (*cancelled, None)
        elif state == "starting":
            effect = "not_acted"
        elif state == "none":
            return self._never_start(about, self._write_effect(about, command, "begin", former=own))
        elif state == "live":
            former = self._write_effect(about, command, "begin", former=own, order=order)
            if order is not None:
                self._fence(assignment, timeout)  # also where the first signal is not to be sent
            effect = "signalled" if self._stop(record) else "uncertain"
        else:
            effect = "none"
        named = acting if effect == "none" else None
        written = self._write_effect(about, command, effect, acting=named, former=former, order=order)
        if order is not None and state in ("starting", "live"):
            self._fence(assignment, timeout)
        return record, written["effect"], written["acting"]

    def _cancel_waiting(
        self, record: dict[str, Any], about: dict[str, Any], command: str, own: dict[str, Any] | None
    ) -> tuple[dict[str, Any], str] | None:
        """Cancel for good a numbered start that this launcher made no process of (P.7.3), under the run's
        lock; the record and the id's effect after it. ``None``, with nothing done, for any other record
        at ``starting``, and while the run's lock is another's."""
        start = self.starts.get(about["assignment"])
        if not self._waits(record) or (start is not None and start.consuming):
            return None
        lock = self.fs.lock(self._run_dir(record["run"]))
        if lock is None:
            return None
        try:
            begin = self._write_effect(about, command, "begin", former=own)
            record = self._decide_never_started(lock, record, "cancelled", former=record)
        finally:
            self.fs.unlock(lock)
        self.starts.pop(about["assignment"], None)
        self._write_effect(about, command, "cancelled", former=begin)
        return record, "cancelled"

    def _never_start(
        self, about: dict[str, Any], begin: dict[str, Any]
    ) -> tuple[dict[str, Any], str, None]:
        """The never-started decision of an id whose `begin` stands."""
        record = self._end_before_start(about)
        effect = "cancelled" if record["state"] == "cancelled" else "uncertain"
        self._write_effect(about, begin["command"], effect, former=begin)
        return record, effect, None

    def _stop(self, record: Mapping[str, Any], *, kill: bool = False) -> bool:
        """Send the live engine `END_SIGNAL`, or `KILL_SIGNAL` to `kill` it; whether it was sent, which is
        kept in memory before anything else can fail: no fault after it makes it undone, or sends the
        `END_SIGNAL` again."""
        if not (self._kill(record) if kill else self._signal(record)):
            return False
        assignment = record["assignment"]
        self._sent[assignment] = kill or self._sent.get(assignment, False)
        if assignment in self.stopping:
            self.stopping[assignment].again = False
        return True

    def _kill(self, record: Mapping[str, Any]) -> bool:
        """Send the live engine of a fenced copy `KILL_SIGNAL`: a child of this launcher through its
        handle, and any other as `_signal` does."""
        child = self.children.get(record["assignment"])
        if child is None:
            return self._signal(record, KILL_SIGNAL)
        return self._send(child.process.pid, child.start_time, KILL_SIGNAL)

    def _signal(self, record: Mapping[str, Any], number: int = END_SIGNAL) -> bool:
        """Send the live engine the signal `number`; false when its process is not shown to be the
        engine's."""
        child = self.children.get(record["assignment"])
        try:
            marker = child.marker if child is not None else self._marker()
            identity = self._identity(self._run_dir(record["run"]))
        except (LauncherRefused, UnreadableRecord):
            return False
        if identity is None or not _is_of(identity, record, marker):
            return False
        pid = identity["pid"]
        if child is not None and pid != child.process.pid:
            return False  # not the process this launcher started
        return self._send(pid, identity["start_time"], number)

    def _send(
        self,
        pid: int,
        start_time: int | None,
        number: int,
        hold: Callable[[], contextlib.AbstractContextManager[Any]] = contextlib.nullcontext,
    ) -> bool:
        """Send the signal `number` to the process `pid`, if it is still the one of `start_time`; whether
        it was sent. `hold` is entered once the process is identified and is left after the signal's
        syscall; what it raises leaves the signal unsent."""
        handle = None
        try:
            if seam.enabled("pidfd_signal"):
                try:
                    handle = os.pidfd_open(pid)
                    # read after the pidfd was opened: the same start time is the same process
                    if engine_records.proc_start_time(pid) != start_time:
                        return False
                except OSError:
                    return False
            with hold():
                try:
                    if handle is None:
                        os.kill(pid, number)
                    else:
                        signal.pidfd_send_signal(handle, number)
                except OSError:
                    return False
            return True
        finally:
            if handle is not None:
                os.close(handle)

    def _effects(self, assignment: str) -> dict[str, dict[str, Any]]:
        """The assignment's effect records by command id, with what this launcher sent since they were
        written (`_say_sent`); `UnreadableRecord` when one cannot be read, and `OSError` when what an
        earlier launcher left cannot be made durable."""
        directory = os.path.dirname(effect_path(self.run_root, assignment, ""))
        try:
            names = self.fs.list_dir(directory)
        except FileNotFoundError:
            return {}
        effects = {}
        for name in names:
            if is_temporary(name):
                continue
            path = os.path.join(directory, name)
            if path in self._standing_effects:
                effect = self._standing_effects[path]
                if effect is None:
                    continue
            else:
                effect = _effect_at(path, self.fs)
            if (
                effect is None
                or effect["assignment"] != assignment
                or name != os.path.basename(effect_path(self.run_root, assignment, effect["command"]))
            ):
                raise UnreadableRecord(path, "other_assignment")
            effects[effect["command"]] = effect
        if directory in self._owed:
            self._confirm(directory, *(effect_path(self.run_root, assignment, command) for command in effects))
            self._owed.discard(directory)
        if assignment in self._sent:
            self._say_sent(assignment, effects)
        return effects

    def _confirm(self, directory: str, *paths: str) -> None:
        """Make durable the records at `paths`, which were just read whole, and then the `directory` that
        has their names. Until that succeeds they may be what a failed write or sync of an earlier launcher
        left, which can still be lost: nothing rests on them, and the next use reads them again."""
        for path in paths:
            sync_file(path, self.fs)
        self.fs.fsync_dir(directory)

    def _write_effect(
        self,
        about: Mapping[str, Any],
        command: str,
        effect: str,
        *,
        acting: str | None = None,
        former: dict[str, Any] | None,
        order: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record the id's effect in place of `former`, which stands when the write fails, but for a
        record of a signal that was sent: an effect that happened is kept in memory as having happened,
        and written as soon as it can be (P.7.4). The order of a fenced copy's end is `order`, or what
        `former` holds of one."""
        path = effect_path(self.run_root, about["assignment"], command)
        directory = os.path.dirname(path)
        record = {name: about[name] for name in _ABOUT}
        record.update(command=command, effect=effect, acting=acting)
        record.update({name: former[name] for name in ORDER_FIELDS if former and name in former})
        record.update(order or {})
        sent = (effect == "signalled" and (former or {}).get("effect") != "signalled") or (
            record.get("killed", False) and not (former or {}).get("killed", False)
        )
        try:
            self.fs.make_dir(directory)
            self.fs.fsync_dir(os.path.dirname(directory))
            write_record(path, record, self.fs)
        except OSError:
            if sent:
                self._standing_effects[path] = self._unwritten[path] = record
                raise
            self._standing_effects[path] = former
            with contextlib.suppress(OSError):
                if former is None:
                    self.fs.unlink(path)
                    self.fs.fsync_dir(directory)
                else:
                    write_record(path, former, self.fs)
            raise
        self._standing_effects.pop(path, None)
        self._unwritten.pop(path, None)
        return record

    def _say_sent(self, assignment: str, effects: dict[str, dict[str, Any]]) -> None:
        """Say in `effects`, just read, that this launcher signalled the engine: an unfinished id
        `signalled`, and `killed` in each order of a fenced copy's end after the `KILL_SIGNAL`. What that
        changes stands in memory from here on, and `_write_sent` writes it."""
        for command, one in effects.items():
            said = dict(one)
            if one["effect"] == "begin":
                said["effect"] = "signalled"
            if self._sent[assignment] and "killed" in one:
                said["killed"] = True
            if said != one:
                path = effect_path(self.run_root, assignment, command)
                effects[command] = self._standing_effects[path] = self._unwritten[path] = said
        self._unsaid.discard(assignment)

    def _write_sent(self) -> None:
        """Write what is still to be written of signals that were sent. Where the effect records could not
        be read since the signal, they are read first."""
        for assignment in list(self._unsaid):
            with contextlib.suppress(OSError, UnreadableRecord):
                self._effects(assignment)
        for path, record in list(self._unwritten.items()):
            with contextlib.suppress(OSError):
                write_record(path, record, self.fs)
                del self._unwritten[path]
                del self._standing_effects[path]

    # ---- records -------------------------------------------------------------------------------

    def _run_dir(self, run: str) -> str:
        return os.path.join(self.run_root, run)

    def _read(self, assignment: str) -> dict[str, Any] | None:
        if assignment in self._standing:
            return self._standing[assignment]
        path = state_path(self.run_root, assignment)
        record = _record_at(path, self.fs)
        if record is not None and record["assignment"] != assignment:
            raise UnreadableRecord(path, "other_assignment")
        if record is not None and record["state"] == "exited" and None in (record["outcome"], record["evidence"]):
            raise UnreadableRecord(path, "exit_without_evidence")
        if record is not None and not record["confirmed"] and record["state"] not in NEVER_STARTED:
            raise UnreadableRecord(path, "unconfirmed_state", record["state"])
        if path in self._owed:
            self._confirm(os.path.dirname(path), *(() if record is None else (path,)))
            self._owed.discard(path)
        return record if record is not None and record["confirmed"] else None

    def _write(
        self,
        about: Mapping[str, Any],
        state: str,
        reason: str | None = None,
        *,
        former: dict[str, Any] | None = None,
        confirmed: bool = True,
        exit_: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record a new state in place of `former`, which stands when the write fails."""
        assignment = about["assignment"]
        path = state_path(self.run_root, assignment)
        record = {name: about[name] for name in _ABOUT}
        record.update({name: about[name] for name in NUMBERED_FIELDS if name in about})
        record.update(state=state, reason=reason, confirmed=confirmed)
        record.update(exit_ or dict.fromkeys(_EXIT))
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
        self._unsettled.discard(path)
        return record

    def _write_exit(
        self, former: dict[str, Any], outcome: str, evidence: str, mark: Mapping[str, Any] | None
    ) -> dict[str, Any]:
        ended = {"outcome": outcome, "evidence": evidence, "mark": mark}
        return self._write(former, "exited", former=former, exit_=ended)

    def _marker(self) -> str:
        path = engine_records.run_root_marker_path(self.run_root)
        try:
            marker = read_record(path, engine_records.RUN_ROOT_MARKER_FIELDS, self.fs)
        except UnreadableRecord as exc:
            raise LauncherRefused("marker_missing", str(exc)) from None
        if marker is None:
            raise LauncherRefused("marker_missing", path)
        return marker["identity"]

    def _start(self, about: dict[str, Any], payload: str, *, history: bool) -> dict[str, Any]:
        marker = self._marker()
        run_dir = self._run_dir(about["run"])
        lock = self.fs.lock(run_dir)
        if lock is None:
            return self._write(about, "ambiguous", "lock_held")
        try:
            argument = self._argument(about, marker, payload, history)
            if not _is_payload(payload) or len(argument.encode("utf-8")) >= MAX_ARGUMENT_BYTES:
                return self._decide_never_started(lock, about, "refused", "invalid_payload")
            if seam.enabled("starting_before_spawn"):
                record = self._write(about, "starting")
                self.fs.unlock(lock)  # the engine takes it
                return self._spawn(about, argument, marker, record) or record
            self.fs.unlock(lock)
            return self._spawn(about, argument, marker, None) or self._write(about, "starting")
        finally:
            self.fs.unlock(lock)

    def _spawn(
        self, about: dict[str, Any], argument: str, marker: str, former: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """Spawn the engine. The record to answer with when there is none, else ``None``."""
        try:
            process = self.spawn([*self.engine_command, argument])
        except OSError:
            return self._write(about, "ambiguous", "spawn_failed", former=former)
        self._keep_child(about, process, argument, marker)
        return None

    def _keep_child(self, about: Mapping[str, Any], process: Any, argument: str, marker: str) -> None:
        # unreaped, so the pid is still this child's
        start_time = engine_records.proc_start_time(process.pid)
        deadline = self.clock.monotonic() + self.launch_timeout
        self.children[about["assignment"]] = Child(
            process, start_time, marker, argument, deadline, about["run"], about["epoch"]
        )

    # ---- numbered starts (P.5.7, P.5.9) ----------------------------------------------------------

    def _numbered(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """The answer to a numbered `start` or a `commit`, which a refusal and a failure are too:
        `NotCurrent` where the request is not the current one when all of that is known."""
        about = {name: request[name] for name in (*_ABOUT, "number")}
        self._require_current(about)  # as it is taken from the queue
        try:
            reply = self._carry_out(request, about)
        except (OSError, UnreadableRecord, LauncherRefused):
            self._require_current(about)
            raise
        self._require_current(about)
        return reply

    def _carry_out(self, request: Mapping[str, Any], about: dict[str, Any]) -> dict[str, Any]:
        verb, assignment = request["verb"], request["assignment"]
        try:
            record = self._read(assignment)
        except UnreadableRecord:
            return {"ok": True, "state": "unreadable", "reason": None, "number": about["number"], "armed": False}
        if record is not None:
            if (record["run"], record["epoch"]) != (about["run"], about["epoch"]):
                raise LauncherRefused("assignment_mismatch", assignment)
            record = self._observe(record)
        if verb == "start":
            about["stop_timeout_seconds"] = request["stop_timeout_seconds"]
            record = self._arm(record, about, request["payload"], history=request.get("history", False))
        else:
            record = self._commit(record, about)
        return self._start_reply(record, about)

    def _start_reply(self, record: Mapping[str, Any] | None, about: Mapping[str, Any]) -> dict[str, Any]:
        start = self.starts.get(about["assignment"])
        mine = start is not None and start.about["number"] == about["number"]
        reply = self._reply("start", about["run"], record)
        waiting = mine and reply["state"] == "starting"
        if waiting and start.alive:
            reply["reason"] = "predecessor_alive"
        reply.update(number=about["number"], armed=waiting and start.armed)
        return reply

    def _require_current(self, about: Mapping[str, Any]) -> Permit:
        """Immediately before a step of a request, with nothing left to read for it: the assignment's
        permit, where the request of `about` is the current one (`_while_current`)."""
        with self._while_current(about) as (_, permit):
            return permit

    @contextlib.contextmanager
    def _while_current(self, about: Mapping[str, Any]) -> Iterator[tuple[Held, Permit]]:
        """The authority directory and the assignment's permit, where the request of `about` is the current
        one (P.5.7) [``request_bound``], with the authority lock held while the block runs: no worker
        replaces the permit or stores a refusal meanwhile. Else `NotCurrent`: the request ends there, and what waited for it is let go.
        `UnreadableRecord` where the permit was not read."""
        with self.authority.locked() as held:
            permit = held.permit(about["run"], about["epoch"], about["assignment"])
            if (
                permit is not None
                and permit.state != "revoked"
                and (permit.number == about["number"] or not seam.enabled("request_bound"))
            ):
                yield held, permit
                return
        start = self.starts.get(about["assignment"])
        if start is not None and start.about["number"] == about["number"]:
            del self.starts[about["assignment"]]
        raise NotCurrent(about["assignment"])

    def _waits(self, record: Mapping[str, Any]) -> bool:
        """Whether the record is of a numbered start that has no engine of this launcher."""
        return record["state"] == "starting" and "number" in record and record["assignment"] not in self.children

    def _arm(
        self, record: dict[str, Any] | None, about: dict[str, Any], payload: str, *, history: bool
    ) -> dict[str, Any] | None:
        """A numbered `start`: the record after it."""
        self._marker()  # refuses where no engine could be told its run root
        if record is not None and not self._waits(record):
            return record
        assignment = about["assignment"]
        if record is None or record["number"] != about["number"]:  # a new one, or one that takes over
            self._require_current(about)  # before `starting`
            record = self._write(about, "starting", former=record)
            self.starts.pop(assignment, None)  # lets go whatever waited for the older
        start = self.starts.get(assignment)
        if start is None:
            start = self.starts[assignment] = Start(about, payload, history)
            self._kill_lower(start)
            self._ready(start)
        return self._read(assignment)

    def _go_on(self, start: Start) -> None:
        """A look of `poll` at a start that is not armed."""
        now = self.clock.monotonic()
        expired = start.due is not None and now >= start.due
        if now < start.not_before or (start.alive and not (expired or start.look)):
            return
        start.look = False
        if self._ready(start):
            return
        if expired:
            # not gone a stop timeout after a signal: said, and tried again once per stop timeout
            start.alive, start.due = True, now + start.about["stop_timeout_seconds"]
        elif start.due is not None:
            return
        self._kill_lower(start)

    def _kill_lower(self, start: Start) -> None:
        """Send ``SIGKILL`` to each engine of a lower epoch of the run: a child of this launcher, or
        the identified holder of the run's lock. The stop timeout runs from the last one that was sent;
        one that was not sent leaves it as it was. Each signal is sent only while the request is the
        current one: `NotCurrent` where it is not, and no more is sent. A try that sends none compares
        too, once per stop timeout, so a request that was refused or replaced waits no longer."""
        run, epoch = start.about["run"], start.about["epoch"]
        marker = self._marker()
        lower = {
            child.process.pid: child.start_time
            for child in self.children.values()
            if child.run == run and child.epoch < epoch and child.process.poll() is None
        }
        holder = self._engine_on_lock(self._run_dir(run))
        if holder is not None and holder["marker"] == marker and holder["epoch"] < epoch:
            lower[holder["pid"]] = holder["start_time"]
        sent = False
        for pid, start_time in lower.items():
            # compared before it kills each lower epoch, the authority lock held until the signal is sent
            if self._send(pid, start_time, signal.SIGKILL, lambda: self._while_current(start.about)):
                start.due = self.clock.monotonic() + start.about["stop_timeout_seconds"]
                start.look = sent = True
        if not sent and self.clock.monotonic() >= start.compare:
            start.compare = self.clock.monotonic() + start.about["stop_timeout_seconds"]
            self._require_current(start.about)

    def _ready(self, start: Start) -> bool:
        """Arm the start if no engine of a lower epoch is there: no lower child of this launcher runs,
        and the run's lock is to be had. Whether nothing is left to wait for; `NotCurrent` where the
        request is not the current one any more."""
        about = start.about
        assignment, run = about["assignment"], about["run"]
        if any(
            child.run == run and child.epoch < about["epoch"] and child.process.poll() is None
            for child in self.children.values()
        ):
            return False
        lock = self.fs.lock(self._run_dir(run))
        if lock is None:
            return False
        try:
            record = self._read(assignment)
            if record is None or not self._waits(record):  # decided meanwhile
                del self.starts[assignment]
                return True
            argument = self._argument(about, self._marker(), start.payload, start.history)
            if not _is_payload(start.payload) or len(argument.encode("utf-8")) >= MAX_ARGUMENT_BYTES:
                self._decide_never_started(
                    lock, record, "refused", "invalid_payload", before=lambda: self._require_current(about)
                )
                del self.starts[assignment]
                return True
            self._require_current(about)  # when it arms
            start.armed, start.alive = True, False
            return True
        finally:
            self.fs.unlock(lock)

    def _commit(self, record: dict[str, Any] | None, about: Mapping[str, Any]) -> dict[str, Any] | None:
        """A `commit`: start the engine of the request, if it is armed and its permit committed (P.5.11).

        The authority lock is held from the last check until process creation has returned. `NotCurrent`
        where something bars the assignment, as for a revoked permit: the one write that took a refusal
        says so before the permit does. `UnreadableRecord` where what could bar it was not read, and
        `OSError` where the permit was not written: nothing is started, and the start stays armed.
        """
        assignment = about["assignment"]
        start = self.starts.get(assignment)
        if start is None or start.about["number"] != about["number"] or not start.armed:
            return record
        if start.consuming:  # a write of the permit failed: what it left comes first
            record = self._settle_consuming(start)
            if not start.armed:
                return record
        if record is None or not self._waits(record):
            return record
        marker = self._marker()
        argument = self._argument(record, marker, start.payload, start.history)
        # no run's lock and no answer is waited for inside
        with self._while_current(about) as (held, permit):  # at the spawn
            if permit.state != "committed":
                return record
            if seam.enabled("spawn_checks_refusals") and held.bar(about["run"], about["epoch"], assignment):
                del self.starts[assignment]
                raise NotCurrent(assignment)
            start.consuming = True
            if seam.enabled("permit_consumed_once"):  # durable before there is a process
                consumed = {name: about[name] for name in (*_ABOUT, "number")}
                held.write(authority_dir.PERMIT, {**consumed, "state": "consumed", "reason": None})
            try:
                process = self.spawn([*self.engine_command, argument])
            except OSError:
                start.armed, start.failed = False, True
            else:
                del self.starts[assignment]  # a second `commit` finds nothing armed
                self._keep_child(record, process, argument, marker)
                return record
        return self._end_failed(start)

    def _settle_consuming(self, start: Start) -> dict[str, Any] | None:
        """The record of a start whose permit this launcher set out to write ``consumed`` and for which it
        made no process. Where the permit reads as it was, the write never happened and the start stays as
        it is. Where it reads ``consumed``, which the reading has made durable, no process can be made of it
        any more and the assignment ends."""
        if not start.failed:
            if self._require_current(start.about).state != "consumed":
                start.consuming = False
                return self._read(start.about["assignment"])
            start.armed, start.failed = False, True
        return self._end_failed(start)

    def _end_failed(self, start: Start) -> dict[str, Any] | None:
        """Record a1's ``refused`` end of an assignment whose process was not created (P.5.11), under the
        run's lock, which is not waited for: while another holds it, a later look tries again."""
        assignment = start.about["assignment"]
        record = self._read(assignment)
        if record is None or not self._waits(record):  # decided meanwhile
            del self.starts[assignment]
            return record
        lock = self.fs.lock(self._run_dir(record["run"]))
        if lock is None:
            return record
        try:
            record = self._decide_never_started(lock, record, "refused", "spawn_failed", former=record)
        finally:
            self.fs.unlock(lock)
        del self.starts[assignment]
        return record

    def _argument(self, about: Mapping[str, Any], marker: str, payload: str, history: bool) -> str:
        return engine_records.launch_argument(
            run_dir=self._run_dir(about["run"]),
            assignment=about["assignment"],
            epoch=about["epoch"],
            marker=marker,
            payload=payload,
            history=history,
        )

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
        self,
        lock: RunLock,
        about: dict[str, Any],
        state: str,
        reason: str | None = None,
        *,
        before: Callable[[], Any] = lambda: None,
        former: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record that no engine of the assignment will ever start, under the run's lock. `before` is
        called before each of the two writes, and what it raises leaves the decision unmade. `former` is
        the record that stands when a write fails."""
        if not seam.enabled("lock_held_across_decision"):
            self.fs.unlock(lock)
        before()
        # durable before it can be taken for one
        self._write(about, state, reason, confirmed=False, former=former)
        before()
        return self._write(about, state, reason, former=former)
