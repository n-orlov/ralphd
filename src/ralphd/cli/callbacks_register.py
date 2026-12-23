"""Registering a command for a run, listing the registrations and removing them.

A registration of an existing run starts at the end of the record's complete
lines. What is still in force there is delivered too, and only that: the open
park, which is decided here once and stored in the registration, and the latest
launch's ending, which the start position leaves uncovered.

Nothing here puts a command, or part of one, into a result or an error.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from .callbacks_caller import call_environment
from .callbacks_launches import (
    Added,
    add_launch,
    ensure_run_file,
    first_launch,
    set_container,
    take_back,
)
from .callbacks_reader import (
    Position,
    Wakeup,
    check_readable,
    open_park,
    read_run,
    run_gone,
    run_incarnation,
    run_replaced,
)
from .callbacks_process import ProcessState, process_state
from .callbacks_schedule import read_registration, standing
from .callbacks_store import FileLock, Registry, Run, RunGone, Store, StoreError

COMMAND_MAX_BYTES = 8 * 1024


def command_problem(command: str) -> str | None:
    """Why `command` cannot be registered, or None."""
    if not command:
        return "the command is empty"
    if len(os.fsencode(command)) > COMMAND_MAX_BYTES:
        return "the command is longer than 8 KiB"
    return None


def register(store: Store, run: Run, command: str, environ: Mapping[str, str],
             left: list[Exception] | None = None) -> tuple[str, bool]:
    """Register `command` for the existing run `run`: the registration's id,
    and False when that command already was, which changes nothing. `RunGone`
    when the run is deleted meanwhile, with nothing registered. What was stored
    is taken out again when it raises; `left` gets the reason when that fails
    for a deleted run, whose files are then the callback process's to remove."""
    with store.registry() as reg:
        # before anything of the run is read, which can be another's by then
        incarnation = _incarnation(run)
        existing = _current(store, reg, run)
        for registration in existing:
            if registration.get("command") == command:
                return registration["id"], False
        registration_id = None
        try:
            if existing:
                launches = ensure_run_file(store, reg, run)["launches"]
            else:  # no launch is tracked without one: what is there is stale
                launches = [first_launch(run)]
                reg.write_run(run, {"launches": launches})
            now = datetime.now(UTC)
            end = read_run(run, Position(), now=now).position
            if incarnation is None and end.first is None:
                raise StoreError("the run cannot be told from another one with its "
                                 "id: its control token cannot be read and its "
                                 "record is still empty")
            park = open_park(run, end.offset, now=now)
            # every ending but the latest launch's counts as covered
            registration_id = _write(
                store, reg, run, command, environ, now=now,
                start=replace(end, endings=max(0, len(launches) - 1)), park=park,
                incarnation=incarnation)
            # a delete holds no lock while the directory goes, and takes this
            # one only afterwards: what it does not find is found missing here
            if run_gone(run):
                raise RunGone("the run was deleted")
        except (OSError, StoreError) as failed:
            try:
                if registration_id is not None:
                    reg.remove_registration(registration_id)
                if not existing and (unread := reg.drop_run(run)) is not None:
                    raise unread
            except (OSError, StoreError) as exc:
                if left is not None and (isinstance(failed, RunGone) or run_gone(run)):
                    left.append(exc)
            raise
    return registration_id, True


def _write(store: Store, reg: Registry, run: Run, command: str,
           environ: Mapping[str, str], *, now: datetime, start: Position,
           park: Wakeup | None, incarnation: str | None) -> str:
    """Store one new registration and give its id."""
    registration_id = _new_id(store)
    reg.write_registration({
        "id": registration_id, "command": command,
        "stateDir": run.state_dir, "run": run.run_id, "incarnation": incarnation,
        "createdAt": now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "env": call_environment(environ),
        "start": start.to_json(),
        "park": None if park is None else
                {"id": park.id, "time": park.time, "reason": park.reason},
    })
    return registration_id


def _incarnation(run: Run) -> str | None:
    """`run_incarnation`, or None where it cannot be told, as in another user's
    account for a run of an older `start`. The right to read the run is enough to
    register for it: the record's first line then tells it (`run_replaced`)."""
    try:
        return run_incarnation(run)
    except OSError:
        return None


class Launches:
    """A run whose container `start` or `resume` is about to replace.

    For a run with a registration its launch lock is held from `register` or
    `lock_if_registered` until `release`, so the process looks for no ending of
    it meanwhile, and the new launch is in the run file before its `docker run`.
    For a run without one every method does nothing.

    `resume` changes no exit code for a callbacks directory that cannot be
    used: `warn` is told and it goes on."""

    def __init__(self, store: Store, run: Run, warn: Callable[[str], None]) -> None:
        self.store = store
        self.run = run
        self._warn = warn
        self._lock: FileLock | None = None
        self._added: Added | None = None

    def __enter__(self) -> Launches:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()

    def release(self) -> None:
        lock, self._lock = self._lock, None
        if lock is not None:
            lock.release()

    def register(self, commands: Sequence[str], environ: Mapping[str, str],
                 offset: int) -> list[str]:
        """`start`: the first launch of a new run, which begins at `offset`,
        and a registration for each command at the beginning of the record.
        Gives their ids. What cannot be stored whole is removed, and raised."""
        self._lock = self.store.launch_lock(self.run)
        try:
            with self.store.registry() as reg:
                # left from a deleted run of the same id
                _forget(self.store, reg, self.run)
                # also one kept for a registration that cannot be read: its
                # launches are not this run's
                reg.remove_run(self.run)
                self._added = add_launch(self.store, reg, self.run, offset)
                return [_write(self.store, reg, self.run, command, environ,
                               now=datetime.now(UTC), start=Position(), park=None,
                               incarnation=run_incarnation(self.run))
                        for command in dict.fromkeys(commands)]
        except (OSError, StoreError):
            self.remove()
            raise

    def remove(self) -> None:
        """`start`: the run goes, so its registrations and run file do."""
        try:
            with self.store.registry() as reg:
                _forget(self.store, reg, self.run)
        except (OSError, StoreError) as exc:
            self._cannot("removed", exc)
        self.release()

    def lock_if_registered(self) -> None:
        """`resume`: wait for the launch lock if the run has a registration."""
        try:
            # without a run file the run has no registration: nothing is listed
            if (self.store.has_run_file(self.run)
                    and self.store.registrations(self.run)):
                self._lock = self.store.launch_lock(self.run)
        except (OSError, StoreError) as exc:
            self._cannot("updated", exc)

    def add(self, offset: int) -> None:
        """`resume`, just before `docker run`: the new launch, which makes idle
        registrations live again, and the previous one's ending if it is due."""
        if self._lock is None:
            return
        try:
            with self.store.registry() as reg:
                if self.store.registrations(self.run):  # not all removed meanwhile
                    self._added = add_launch(self.store, reg, self.run, offset)
        except (OSError, StoreError) as exc:
            self._cannot("updated", exc)

    def container(self, container: str) -> None:
        """The id of the new launch's container, once `docker run` gave it."""
        if self._added is None:
            return
        try:
            with self.store.registry() as reg:
                set_container(self.store, reg, self.run, self._added, container)
        except (OSError, StoreError) as exc:
            self._cannot("updated", exc)

    def take_back(self) -> None:
        """`resume`, after a failed `docker run`: undo `add`, give up the lock
        and see that the process runs, which finds what the previous launch's
        ending was. It says nothing of the process: the failure is the news."""
        if self._added is None:
            return
        try:
            with self.store.registry() as reg:
                take_back(self.store, reg, self.run, self._added)
                self._uncover(reg)
        except (OSError, StoreError) as exc:
            self._cannot("updated", exc)
        self.release()
        self.ensure_process()

    def _uncover(self, reg: Registry) -> None:
        """A registration made while the new launch was in the run file counts
        the ending of the one before as covered. That one is the latest again,
        so its ending is still in force and is to be delivered."""
        launches = (self.store.run_file(self.run) or {}).get("launches", [])
        for registration in self.store.registrations(self.run):
            try:
                start = Position.from_json(registration["start"])
            except (KeyError, TypeError):
                continue  # not one that is ever read
            if start.endings >= len(launches) > 0:
                reg.write_registration({**registration, "start": replace(
                    start, endings=len(launches) - 1).to_json()})

    def ensure_process(self) -> ProcessState | None:
        """After the new launch is stored, or taken back: start the process if
        it is needed and not there. None for a run without a launch added."""
        if self._added is None:
            return None
        return process_state(self.store, live=True, found=None)

    def _cannot(self, what: str, exc: Exception) -> None:
        self._warn(f"the callbacks of this run cannot be {what}: "
                   f"{getattr(exc, 'strerror', None) or exc}")


def _current(store: Store, reg: Registry, run: Run) -> list[dict[str, Any]]:
    """The registrations of the run. Those left from a deleted run with the same
    id, which the process has not seen yet, are removed. Raises OSError when it
    cannot be told whose one is."""
    current, gone = [], []
    for registration in store.registrations(run):
        if run_replaced(run, registration):
            gone.append(registration)
            continue
        try:
            saved = (store.inbox(registration["command"]) or {}).get("positions", {})
            reading = read_registration(store, registration,
                                        saved.get(registration["id"]),
                                        now=datetime.now(UTC))[1]
        except (KeyError, TypeError, ValueError, OSError):
            current.append(registration)
            continue
        (gone if reading.deleted else current).append(registration)
    for registration in gone:
        reg.remove_registration(registration["id"])
    return current


def _new_id(store: Store) -> str:
    while True:
        registration_id = f"cb-{secrets.token_hex(4)}"
        if store.registration(registration_id) is None:
            return registration_id


def remove(store: Store, run: Run, registration_id: str | None = None) -> list[str]:
    """Remove one registration of the run, or with None all of them: the ids
    removed. The last one takes the run file with it. A call under way goes
    on."""
    if not store.registrations(run):
        return []  # nothing is created for a user with no callback
    with store.registry() as reg:
        mine = [r["id"] for r in store.registrations(run)]
        removed = [key for key in mine
                   if registration_id in (None, key) and reg.remove_registration(key)]
        if removed:
            reg.drop_run(run)
    return removed


def forget_deleted(store: Store, run: Run) -> None:
    """For `rm` and the hub's delete, after they removed the run: its
    registrations and run file go too. A run whose directory is still there
    keeps them. What raises has not removed them all; the process does."""
    if not run_gone(run):
        return
    unread: list[OSError] = []
    try:
        found = store.registrations(run, unread)
    except OSError:
        if not store.has_run_file(run):
            return  # no run file, so no registration of this run
        raise
    if not (found or unread or store.has_run_file(run)):
        return  # nothing is created for a user with no callback
    with store.registry() as reg:
        if run_gone(run):  # under the lock: not started again meanwhile
            _forget(store, reg, run, unread := [])
            if unread:  # it can be one of this run's
                raise unread[0]


def forget_previous(store: Store, run: Run) -> None:
    """For every `start`, before the directory of the new run exists: what a
    deleted run of the same id left goes. Raises when something of it is found
    and cannot be removed.

    A registration has its run file, so without one there is nothing to remove,
    and the other runs' files are not looked at. What cannot be read is no reason
    to raise: it may be nothing of this id, and a registration that is left is
    never called for the new run, which is told from the deleted one
    (`run_replaced`)."""
    try:
        if not store.has_run_file(run):
            return
        found = True
    except OSError:
        found = False  # not known; the registrations may tell
    try:
        found = bool(store.registrations(run)) or found
    except OSError:
        return
    if found:
        with store.registry() as reg:
            _forget(store, reg, run)


def _forget(store: Store, reg: Registry, run: Run,
            unread: list[OSError] | None = None) -> None:
    """Remove the registrations of the run and then its run file. `unread` gets
    the errors of the files that keep the run file there."""
    for registration in store.registrations(run, unread):
        reg.remove_registration(registration["id"])
    kept = reg.drop_run(run)
    if kept is not None and unread is not None:
        unread.append(kept)


def _left_behind(run: Run, registration: dict[str, Any]) -> bool:
    """Whether the registration is of a deleted run whose id `run` has now."""
    try:
        return run_replaced(run, registration)
    except OSError:
        # known by the record's first line alone, and there is none now
        return not isinstance(registration.get("incarnation"), str)


def listing(store: Store, run: Run | None = None) -> list[dict[str, Any]]:
    """What is listed of the registrations, of one run or of all."""
    rows = []
    for registration in store.registrations(run):
        command = registration.get("command")
        if not isinstance(command, str):
            continue
        if run is not None and _left_behind(run, registration):
            continue
        live, waiting = standing(store, registration)
        rows.append({
            "id": registration["id"], "run": registration.get("run"),
            "stateDir": _text(registration.get("stateDir")),
            "state": "live" if live else "idle",
            "createdAt": registration.get("createdAt"), "waiting": waiting,
            "failing": (store.inbox(command) or {}).get("failure"),
        })
    return rows


def unreadable_runs(store: Store) -> list[tuple[Run, str | None]]:
    """The registered runs whose directory is there and cannot be read, with
    the reason."""
    found = []
    runs = {Run(r["stateDir"], r["run"]) for r in store.registrations()
            if isinstance(r.get("stateDir"), str) and isinstance(r.get("run"), str)}
    for run in sorted(runs, key=lambda run: (run.state_dir, run.run_id)):
        if run_gone(run):
            continue
        try:
            check_readable(run)
        except OSError as exc:
            found.append((run, exc.strerror))
    return found


def _text(state_dir: Any) -> Any:
    """A state directory as text that can always be printed."""
    if not isinstance(state_dir, str):
        return state_dir
    return os.fsencode(state_dir).decode("utf-8", "replace")


def shown_state_dir(run: Run) -> str:
    return _text(run.state_dir)
