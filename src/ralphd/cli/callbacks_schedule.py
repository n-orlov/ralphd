"""Which calls are due: what each look of the background process does.

`Scheduler.look` reads every registration first and then starts the calls that
are due, one per inbox, each in its own caller (`callbacks_caller`):

- **A burst is one call:** 45 s after the earliest waiting event's time,
  everything that waits goes out. A `run_ended` goes at once, with everything
  that waits. So a backlog, as after time offline, is one call.
- **After a failure** nothing goes out until the pause the caller recorded is
  over, and then everything that waits does.
- While an inbox's call is under way its events wait.

The pause, the attempt and the positions are in the inbox file, which only the
caller writes and only a successful call moves the positions, so a new process
goes on where the old one stopped. A registration's waiting events are those
after its saved position, or after its `start` position before the first
success; `park`, the open park a registration began with, waits until then.

While a `start` or `resume` holds a run's launch lock, no ending of that run is
looked for: `resume` notes one just before its `docker run` and takes it back
when that fails. The run's other events go out, and an ending that is still
there once the lock is free is found then.

A registration is **idle** when the run's latest launch has ended and nothing of
it waits. The files of a deleted run are removed here.

Nothing here logs a command or the text of an event.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from .callbacks_caller import (
    KILL_GRACE_S,
    PAUSES_S,
    TIME_LIMIT_S,
    Call,
    paused,
    start_caller,
)
from .callbacks_payload import CALL_BYTES, build_call
from .callbacks_reader import Position, Reading, Wakeup, read_run
from .callbacks_store import Run, Store, StoreError

BURST_S = 45.0


def _now() -> datetime:
    return datetime.now(UTC)


def read_registration(store: Store, registration: dict[str, Any],
                      saved: dict | None, *, now: datetime,
                      first_seen: dict[str, str] | None = None,
                      first_line: str | None = None
                      ) -> tuple[list[Wakeup], Reading]:
    """What of one registration waits, and the reading it comes from. `saved` is
    its position in the inbox file, None before the first successful call;
    `first_line` is the hash of the record's first line as seen before, for a
    position that does not hold one yet. While the run's launch lock is held the
    reading holds no ending, covers none and says that the latest launch goes on."""
    run = Run(registration["stateDir"], registration["run"])
    start = Position.from_json(registration["start"])
    position = start if saved is None else Position.from_json(saved)
    if position.first is None and first_line is not None:
        position = replace(position, first=first_line)
    # the run file and the record are read as one: no launch begins in between
    with store.settled_run_file(run) as record:
        # without a launch no ending is found, and none counts as covered
        reading = read_run(run, position,
                           launches=record["launches"] if record else (),
                           start=start, now=now, first_seen=first_seen)
    events = reading.events
    park = registration.get("park")
    if saved is None and park and not reading.deleted:
        # its line lies before the start position, so it is the run's first
        events = [Wakeup(park["id"], park["time"], "input_needed",
                         park["reason"]), *events]
    return events, reading


def _start_is_open(store: Store, registration: dict[str, Any]) -> bool:
    """Whether the endings that the start position covers may yet be one fewer.
    A registration made while a `resume` is in `docker run` covers the ending of
    the launch before, and a `resume` that fails takes that back. It does so in
    `start`, which a saved position would replace, so nothing is called for the
    registration until then. True also for one read before it was taken back."""
    covered = Position.from_json(registration["start"]).endings
    if covered == 0:
        return False
    run = Run(registration["stateDir"], registration["run"])
    held = store.launch_lock_held(run)  # first: once free, the file is final
    record = store.run_file(run)
    return record is not None and covered >= len(record["launches"]) - held


def standing(store: Store, registration: dict[str, Any], *,
             now: datetime | None = None) -> tuple[bool, int]:
    """Whether a registration is live and how many of its events wait. One that
    cannot be read is live, with none counted. The files of a deleted run count
    as live: they are still to be removed. It only reads."""
    try:
        saved = (store.inbox(registration["command"]) or {}).get("positions", {})
        events, reading = read_registration(
            store, registration, saved.get(registration["id"]), now=now or _now())
    except (KeyError, TypeError, ValueError, OSError):
        return True, 0
    return reading.deleted or bool(events) or not reading.latest_ended, len(events)


def any_live(store: Store, *, now: datetime | None = None) -> bool:
    """Whether some registration is not idle, or cannot be read."""
    return any(standing(store, registration, now=now)[0]
               for registration in store.registrations()
               # as in `Scheduler.look`
               if isinstance(registration.get("command"), str))


@dataclass(frozen=True)
class Look:
    """What one look found and did."""

    started: list[Call]
    idle: frozenset[str]  # ids of the idle registrations
    live: bool            # whether any registration is not idle


@dataclass
class _Inbox:
    command: str
    busy: bool
    failure: dict | None
    positions: dict[str, tuple[dict | None, dict | None]]
    runs: dict[Run, dict[str, Wakeup]]  # by event id, in the record's order


class Scheduler:
    """The looks of one process. `start(call)` begins a call and returns
    something with `poll()`, None while the call is under way: the caller
    process, unless a test passes its own. `clock` tells the time."""

    def __init__(self, store: Store, *, burst: float = BURST_S,
                 limit: float = TIME_LIMIT_S, grace: float = KILL_GRACE_S,
                 pauses: Sequence[float] = PAUSES_S, size: int = CALL_BYTES,
                 clock: Callable[[], datetime] = _now,
                 start: Callable[[Call], Any] | None = None,
                 env: Mapping[str, str] | None = None) -> None:
        self.store = store
        self.burst = timedelta(seconds=burst)
        self.size = size
        self._clock = clock
        self._start = start or (lambda call: start_caller(
            call, limit=limit, grace=grace, pauses=pauses, env=env))
        self._callers: dict[str, Any] = {}  # by command, those under way
        # by event id, the time of an event whose own is of no use, while it waits
        self._first_seen: dict[str, str] = {}
        # by registration id: the record's first line, and the bad lines logged
        self._first_line: dict[str, str] = {}
        self._skipped: dict[str, int] = {}
        self._unreadable: set[str] = set()  # ids logged as such

    def look(self) -> Look:
        now = self._clock()
        # reaps the callers that have ended
        self._callers = {command: caller for command, caller in self._callers.items()
                         if caller.poll() is None}
        by_command: dict[str, list[dict]] = {}
        for registration in self.store.registrations():
            command = registration.get("command")
            if isinstance(command, str):
                by_command.setdefault(command, []).append(registration)
        idle: set[str] = set()
        gone: list[tuple[dict, dict | None, str | None]] = []
        live = False
        inboxes = []
        for command, registrations in by_command.items():
            busy = command in self._callers or not self._free(command)
            record = self.store.inbox(command) or {}
            inbox = _Inbox(command, busy, record.get("failure"), {}, {})
            saved = record.get("positions", {})
            for registration in registrations:
                key = registration["id"]
                try:
                    run = Run(registration["stateDir"], registration["run"])
                    events, reading = read_registration(
                        self.store, registration, saved.get(key), now=now,
                        first_seen=self._first_seen,
                        first_line=self._first_line.get(key))
                except (KeyError, TypeError, ValueError, OSError) as exc:
                    # the caller counts every registration of the inbox, so
                    # one that cannot be read must not hold the others back
                    if key not in self._unreadable:
                        self._unreadable.add(key)
                        self.store.log(f"{key} cannot be read: {type(exc).__name__}")
                    inbox.positions[key] = (saved.get(key), saved.get(key))
                    live = True
                    continue
                if reading.deleted:
                    gone.append((registration, saved.get(key),
                                 self._first_line.get(key)))
                    continue
                self._note(key, run, reading)
                if saved.get(key) is None and _start_is_open(self.store, registration):
                    inbox.positions[key] = (None, None)
                    live = True
                    continue
                inbox.positions[key] = (saved.get(key), reading.position.to_json())
                waiting = inbox.runs.setdefault(run, {})
                for wakeup in events:
                    waiting.setdefault(wakeup.id, wakeup)
                if reading.latest_ended and not events:
                    idle.add(key)
                else:
                    live = True
            inboxes.append(inbox)
        self._forget(inboxes)
        if gone:
            self._remove(gone)
        started = [call for inbox in inboxes
                   if (call := self._call(inbox, now)) is not None]
        return Look(started, frozenset(idle), live)

    def _call(self, inbox: _Inbox, now: datetime) -> Call | None:
        """Start the inbox's call if one is due."""
        runs = {run: list(events.values())
                for run, events in inbox.runs.items() if events}
        if not runs or inbox.busy or paused(inbox.failure, now):
            return None
        waiting = [wakeup for events in runs.values() for wakeup in events]
        earliest = datetime.fromisoformat(min(wakeup.time for wakeup in waiting))
        # After a failure the pause alone says when. The age of what waits does
        # not: a new process gives an event with no usable time a new one.
        if not (inbox.failure or now - earliest >= self.burst
                or any(wakeup.type == "run_ended" for wakeup in waiting)):
            return None
        if self.store.inbox_newer(inbox.command):
            return None  # a newer ralphctl's file: a call could not be saved
        identity, line = build_call(runs, now=now, limit=self.size)
        call = Call(inbox.command, identity, line, inbox.positions)
        try:
            self._callers[inbox.command] = self._start(call)
        except OSError as exc:
            self.store.log(f"call {identity}: the caller did not start: "
                           f"{type(exc).__name__}")
            return None
        return call

    def _free(self, command: str) -> bool:
        """Whether nobody holds the inbox: a caller of an earlier process, or
        the command of a caller that was killed, may."""
        lock = self.store.try_lock_inbox(command)
        if lock is None:
            return False
        lock.release()
        return True

    def _note(self, key: str, run: Run, reading: Reading) -> None:
        if reading.position.first is not None:
            self._first_line[key] = reading.position.first
        if reading.skipped > self._skipped.get(key, 0):
            self.store.log(f"{key} run {run.run_id}: {reading.skipped} bad lines "
                           "of the record skipped")
        self._skipped[key] = reading.skipped

    def _forget(self, inboxes: list[_Inbox]) -> None:
        """Drop what is remembered of events and registrations no longer there."""
        waiting = {key for inbox in inboxes
                   for events in inbox.runs.values() for key in events}
        for key in [k for k in self._first_seen if k not in waiting]:
            del self._first_seen[key]
        registered = {key for inbox in inboxes for key in inbox.positions}
        for memory in (self._first_line, self._skipped):
            for key in [k for k in memory if k not in registered]:
                del memory[key]

    def _remove(self, gone: list[tuple[dict, dict | None, str | None]]) -> None:
        """Remove the files of deleted runs. Each is looked at again under the
        lock: an `rm` that could not delete its run has put it back."""
        runs = set()
        try:
            with self.store.registry() as reg:
                for registration, saved, first_line in gone:
                    key = registration["id"]
                    if not read_registration(self.store, registration, saved,
                                             now=self._clock(),
                                             first_line=first_line)[1].deleted:
                        continue
                    run = Run(registration["stateDir"], registration["run"])
                    runs.add(run)
                    if reg.remove_registration(key):
                        self.store.log(f"{key} removed: run {run.run_id} was deleted")
                for run in runs:
                    if not self.store.registrations(run):
                        reg.remove_run(run)
        except (OSError, StoreError) as exc:
            self.store.log(f"a deleted run's files stay: {type(exc).__name__}")
