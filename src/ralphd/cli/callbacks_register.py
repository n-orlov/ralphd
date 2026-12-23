"""Registering a command for a run, listing the registrations and removing them.

A registration of an existing run starts at the end of the record's complete
lines. What is still in force there is delivered too, and only that: the open
park, which is decided here once and stored in the registration, and the latest
launch's ending, which the start position leaves uncovered.

Nothing here puts a command, or part of one, into a result or an error.
"""

from __future__ import annotations

import contextlib
import errno
import os
import secrets
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .callbacks_caller import call_environment
from .callbacks_launches import (
    Added,
    add_launch,
    ensure_run_file,
    set_container,
    take_back,
)
from .callbacks_reader import (
    Position,
    Wakeup,
    check_readable,
    open_park,
    read_run,
    run_directory,
    run_gone,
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


def register(store: Store, run: Run, command: str,
             environ: Mapping[str, str]) -> tuple[str, bool]:
    """Register `command` for the existing run `run`: the registration's id,
    and False when that command already was, which changes nothing. `RunGone`
    when the run is deleted meanwhile, with nothing registered."""
    with store.registry() as reg:
        existing = _current(store, reg, run)
        for registration in existing:
            if registration.get("command") == command:
                return registration["id"], False
        launches = ensure_run_file(store, reg, run)["launches"]
        try:
            now = datetime.now(UTC)
            end = read_run(run, Position(), now=now).position
            park = open_park(run, end.offset, now=now)
            # every ending but the latest launch's counts as covered
            registration_id = _write(
                store, reg, run, command, environ, now=now,
                start=replace(end, endings=max(0, len(launches) - 1)), park=park)
            # deleted while the lock was waited for, or, for a user's first
            # callback, by a `delete_run` that holds no lock
            if run_gone(run):
                reg.remove_registration(registration_id)
                raise RunGone("the run was deleted")
        except (OSError, StoreError):
            if not existing:  # no run file without a registration
                with contextlib.suppress(OSError, StoreError):
                    reg.remove_run(run)
            raise
    return registration_id, True


def _write(store: Store, reg: Registry, run: Run, command: str,
           environ: Mapping[str, str], *, now: datetime, start: Position,
           park: Wakeup | None) -> str:
    """Store one new registration and give its id."""
    registration_id = _new_id(store)
    reg.write_registration({
        "id": registration_id, "command": command,
        "stateDir": run.state_dir, "run": run.run_id,
        "createdAt": now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "env": call_environment(environ),
        "start": start.to_json(),
        "park": None if park is None else
                {"id": park.id, "time": park.time, "reason": park.reason},
    })
    return registration_id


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
                self._added = add_launch(self.store, reg, self.run, offset)
                return [_write(self.store, reg, self.run, command, environ,
                               now=datetime.now(UTC), start=Position(), park=None)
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
            if self.store.registrations(self.run):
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
    id, which the process has not seen yet, are removed, with their run file."""
    current, gone = [], []
    for registration in store.registrations(run):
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
    if gone and not current:
        reg.remove_run(run)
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
        if removed and not store.registrations(run):
            reg.remove_run(run)
    return removed


def check_deletable(store: Store, run: Run) -> None:
    """Raise what would keep the run's callbacks from being removed with it.
    Asked before anything of the run is touched; no lock is held afterwards."""
    if _has_callbacks(store, run):
        with store.registry() as reg:
            reg.check_removable(run, _ids(store, run))


def delete_run(store: Store, run: Run, delete: Callable[[Path], None]) -> None:
    """For `rm` and the hub's delete: remove the run directory, which `delete`
    does at the path it is given, and with it the run's registrations and run
    file. Either all of them go or, when this raises, all of them stay.

    The registry lock is held meanwhile, so nobody registers for a run that
    goes. A user without a callbacks directory gets none and so has no such
    lock: a first registration stored in that moment is removed afterwards."""
    directory = run_directory(run)
    with contextlib.ExitStack() as held:
        reg = None
        if store.root.is_dir():
            try:
                reg = held.enter_context(store.registry())
            except OSError:
                if _has_callbacks(store, run):
                    raise
                # nobody can register either
        if reg is not None and _has_callbacks(store, run):
            _delete_with_callbacks(store, reg, run, directory, delete)
            return
        delete(directory)
        if reg is None and run_gone(run) and _has_callbacks(store, run):
            # the user's first callback, registered while the run went
            _forget(store, held.enter_context(store.registry()), run)


def _delete_with_callbacks(store: Store, reg: Registry, run: Run, directory: Path,
                           delete: Callable[[Path], None]) -> None:
    """The run directory is moved aside in one step, so the run is gone before
    its callbacks are, and can still come back when they cannot be removed.
    Only without them is it deleted; what cannot be deleted comes back too, and
    the callbacks with it."""
    registration_ids = _ids(store, run)
    aside = _move_aside(run, directory)
    taken: dict[Path, bytes] = {}
    try:
        taken = reg.take_away(run, registration_ids)
        delete(aside)
    finally:
        if os.path.lexists(aside):
            os.rename(aside, directory)
            reg.put_back(taken)
        with contextlib.suppress(OSError):
            aside.parent.rmdir()


def _move_aside(run: Run, directory: Path) -> Path:
    """Move the run directory into a new directory of the state directory, or
    beside itself when `runs` is another file system."""
    for place in (Path(run.state_dir), directory.parent):
        aside = Path(tempfile.mkdtemp(prefix=".deleting-", dir=place)) / run.run_id
        try:
            os.rename(directory, aside)
        except OSError as exc:
            aside.parent.rmdir()
            if exc.errno != errno.EXDEV or place == directory.parent:
                raise
        else:
            return aside
    raise AssertionError("not reached")


def _ids(store: Store, run: Run) -> list[str]:
    return [r["id"] for r in store.registrations(run)]


def _has_callbacks(store: Store, run: Run) -> bool:
    return bool(store.registrations(run)) or store.run_file(run) is not None


def _forget(store: Store, reg: Registry, run: Run) -> None:
    reg.remove_run(run)  # first: listing can fail where this does not
    for registration in store.registrations(run):
        reg.remove_registration(registration["id"])


def listing(store: Store, run: Run | None = None) -> list[dict[str, Any]]:
    """What is listed of the registrations, of one run or of all."""
    rows = []
    for registration in store.registrations(run):
        command = registration.get("command")
        if not isinstance(command, str):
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
