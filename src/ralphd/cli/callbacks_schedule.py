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

A look takes each run's launch lock, shared and without waiting, and decides
under it. A call that delivers a run's ending takes its own shared hold to the
caller, which releases it once the command runs: a `start` or `resume` waits for
a call to be started, never for its command.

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
from .callbacks_reader import Position, Reading, Wakeup, read_run, run_gone
from .callbacks_store import FileLock, Registry, Run, Store, StoreError, is_park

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
    # the run file and the record are read as one: no launch begins in between
    with store.settled_run_file(run) as record:
        return _waiting(run, registration, saved, record, now=now,
                        first_seen=first_seen, first_line=first_line)


def _waiting(run: Run, registration: dict[str, Any], saved: dict | None,
             record: dict | None, *, now: datetime,
             first_seen: dict[str, str] | None, first_line: str | None
             ) -> tuple[list[Wakeup], Reading]:
    """`read_registration` with `record` the run file, None when it is not
    settled. The caller holds the launch lock, shared, when it gives one."""
    start = Position.from_json(registration["start"])
    position = start if saved is None else Position.from_json(saved)
    if position.first is None and first_line is not None:
        position = replace(position, first=first_line)
    # without a launch no ending is found, and none counts as covered
    reading = read_run(run, position,
                       launches=record["launches"] if record else (),
                       start=start, now=now, first_seen=first_seen)
    events = reading.events
    park = registration.get("park")
    if saved is None and park and not (reading.deleted or reading.untold):
        if not is_park(park):  # a call could not be made up from it
            raise ValueError("not a park")
        # its line lies before the start position, so it is the run's first
        events = [Wakeup(park["id"], park["time"], "input_needed",
                         park["reason"]), *events]
    return events, reading


def _start_is_open(store: Store, registration: dict[str, Any], *,
                   settled: bool) -> bool:
    """Whether the endings that the start position covers may yet be one fewer.
    A registration made while a `resume` is in `docker run` covers the ending of
    the launch before, and a `resume` that fails takes that back. It does so in
    `start`, which a saved position would replace, so nothing is called for the
    registration until then. `settled` is whether the look holds the launch
    lock; without it a `resume` may be under way, whatever it does by now. Only
    one that has added its launch matters: before that, the other events of the
    run go out as usual."""
    covered = Position.from_json(registration["start"]).endings
    if covered == 0:
        return False
    run = Run(registration["stateDir"], registration["run"])
    takes = 0 if settled else store.launch_lock_takes(run)  # before the record
    record = store.run_file(run)
    if record is None:
        return False
    launches = record["launches"]
    if covered >= len(launches):
        return True
    # added by who holds the lock now, or by a later one
    return (not settled and covered == len(launches) - 1
            and launches[-1].get("take", 0) >= takes)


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
    """Whether there is something to do for the process: some registration is
    not idle or cannot be read, or a deleted run's file is still to be removed."""
    unread: list[OSError] = []
    return (any(standing(store, registration, now=now)[0]
                for registration in store.registrations(unread=unread)
                # as in `Scheduler.look`
                if isinstance(registration.get("command"), str))
            or bool(_left_run_files(store, unread)) or bool(unread))


def _left_run_files(store: Store, unread: list[OSError] | None = None) -> list[Run]:
    """The deleted runs that have a run file and no registration that leads to
    it, which a failed removal can leave."""
    return [run for run in store.runs_with_files(unread)
            if run_gone(run) and not store.registrations(run)]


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
        self._staying: set[tuple] = set()  # what this look could not remove
        self._stayed: set[tuple] = set()  # and the one before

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
        # by run, the look's shared hold of its launch lock; None while a
        # `start` or `resume` has it
        holds: dict[Run, FileLock | None] = {}
        calls: list[Call] = []
        try:
            inboxes, idle, live = self._read(by_command, holds, now)
            for inbox in inboxes:
                if (call := self._call(inbox, now)) is not None:
                    calls.append(call)
        except BaseException:
            for call in calls:
                call.release()
            raise
        finally:
            # the calls have holds of their own
            for hold in holds.values():
                if hold is not None:
                    hold.release()
        return Look(self._make(calls), frozenset(idle), live)

    def _read(self, by_command: dict[str, list[dict]],
              holds: dict[Run, FileLock | None], now: datetime
              ) -> tuple[list[_Inbox], set[str], bool]:
        """What waits in each inbox, the ids of the idle registrations and
        whether any is not. Fills `holds`."""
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
                    if run not in holds:
                        holds[run] = self.store.try_share_launch_lock(run)
                    settled = holds[run] is not None
                    # again, under the lock: a failed `resume` rewrites a start
                    registration = self.store.registration(key)
                    if registration is None:
                        continue  # removed meanwhile
                    events, reading = _waiting(
                        run, registration, saved.get(key),
                        self.store.run_file(run) if settled else None, now=now,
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
                if saved.get(key) is None and (reading.untold or _start_is_open(
                        self.store, registration, settled=settled)):
                    # a position saved now would drop the park, or keep a start
                    # that is yet to change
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
        self._forget(inboxes, [registration["id"] for registration, _, _ in gone])
        self._stayed, self._staying = self._staying, set()
        if gone:
            self._remove(gone)
            inbox_of = {inbox.command: inbox for inbox in inboxes}
            for registration, position, _ in gone:
                # the caller counts one that stays too, as above
                if self.store.registration(registration["id"]) is not None:
                    inbox_of[registration["command"]].positions[
                        registration["id"]] = (position, position)
        self._remove_run_files()
        return inboxes, idle, live

    def _call(self, inbox: _Inbox, now: datetime) -> Call | None:
        """The inbox's call if one is due, with its holds of the launch locks."""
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
            for run, events in runs.items():
                if any(wakeup.type == "run_ended" for wakeup in events):
                    # shared beside the look's own hold, so it is there
                    call.holds.append(self.store.try_share_launch_lock(run))
        except BaseException:
            call.release()
            raise
        return call

    def _make(self, calls: list[Call]) -> list[Call]:
        """Start the calls, and give those that were."""
        started, waiting = [], list(calls)
        try:
            while waiting:
                call = waiting.pop(0)
                try:
                    self._callers[call.command] = self._start(call)
                except OSError as exc:
                    call.release()
                    self.store.log(f"call {call.id}: the caller did not start: "
                                   f"{type(exc).__name__}")
                else:
                    started.append(call)
        finally:
            for call in waiting:
                call.release()
        return started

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

    def _forget(self, inboxes: list[_Inbox], gone: list[str]) -> None:
        """Drop what is remembered of events and registrations no longer there.
        Those in `gone` still are: if they cannot be removed, their first line
        tells a new run with the id from theirs."""
        waiting = {key for inbox in inboxes
                   for events in inbox.runs.values() for key in events}
        for key in [k for k in self._first_seen if k not in waiting]:
            del self._first_seen[key]
        registered = {key for inbox in inboxes for key in inbox.positions} | {*gone}
        for memory in (self._first_line, self._skipped):
            for key in [k for k in memory if k not in registered]:
                del memory[key]

    def _remove(self, gone: list[tuple[dict, dict | None, str | None]]) -> None:
        """Remove the files of deleted runs. Each is looked at again under the
        lock: the run may have been started again meanwhile."""
        runs: dict[Run, list[str]] = {}
        try:
            with self.store.registry() as reg:
                for registration, saved, first_line in gone:
                    if read_registration(self.store, registration, saved,
                                         now=self._clock(),
                                         first_line=first_line)[1].deleted:
                        run = Run(registration["stateDir"], registration["run"])
                        runs.setdefault(run, []).append(registration["id"])
                for run, keys in runs.items():
                    self._remove_run(reg, run, keys)
        except (OSError, StoreError) as exc:
            self._stays(exc)

    def _remove_run(self, reg: Registry, run: Run, keys: list[str]) -> None:
        """Remove registrations of a deleted run, and its run file with the last.
        What stays is tried again at the next look and holds no other run back."""
        try:
            for key in keys:
                if reg.remove_registration(key):
                    self.store.log(f"{key} removed: run {run.run_id} was deleted")
            if (unread := reg.drop_run(run)) is not None:
                self._stays(unread)
        except (OSError, StoreError) as exc:
            self._stays(exc)

    def _remove_run_files(self) -> None:
        """Remove the run files of deleted runs that no registration leads to."""
        try:
            if not _left_run_files(self.store):
                return
            with self.store.registry() as reg:
                for run in _left_run_files(self.store):  # again, under the lock
                    self._remove_run(reg, run, [])
        except (OSError, StoreError) as exc:
            self._stays(exc)

    def _stays(self, exc: Exception) -> None:
        """Log that a file could not be removed, once and not at every look."""
        what = type(exc).__name__, getattr(exc, "filename", None)
        if what not in self._stayed | self._staying:
            self.store.log(f"a deleted run's files stay: {what[0]}")
        self._staying.add(what)
