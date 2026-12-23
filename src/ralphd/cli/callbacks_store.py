"""The files and locks of run callbacks, all under one per-user directory.

`~/.local/state/ralphd/callbacks/`, or `RALPHD_CALLBACKS_DIR`, mode 0700,
every file 0600:

    registry.lock             held for every write or removal of the two below
    registrations/<id>.json   one per registration (`cb-` + 8 hex)
    runs/<run key>.json       one per run that has registrations, there before
                              the first of them and until after the last
    runs/<run key>.lock       the run's launch lock
    inboxes/<inbox key>.json  one per inbox, written only under its lock
    inboxes/<inbox key>.lock  the inbox lock
    inboxes/<inbox key>.sh    the script an inbox's calls run
    process.lock              held by the background process as long as it lives
    log, log.1                the log (`log.lock` serialises it)

A launch lock is held exclusively by the `start` or `resume` that replaces the
run's container, and shared by whoever decides from the run file and the record.
The size of its file says how often it was held exclusively, so that a look which
did not hold it all along can tell that no launch was made meanwhile.

A run is its resolved state directory plus its run id; an inbox is a command,
compared byte for byte. Both keys are SHA-256 digests, so no file name holds
command text.

JSON files are replaced atomically and carry `"schema": 1`. One with a higher
number is left alone: not used, not overwritten, not removed, and named in the
log. Of such a registration only the run id is read, when a run file is to be
removed. Lock files are never replaced or removed.

Nothing is created until something is written or locked, so a user with no
callback has no directory. Nothing here is ever written into a run or config
directory, and no error or log line quotes a file's content.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA = 1
ENV_DIR = "RALPHD_CALLBACKS_DIR"
LOG_MAX_BYTES = 1024 * 1024
_LOG_LINE_MAX_CHARS = 4096
_REGISTRATION_ID = re.compile(r"cb-[0-9a-f]{8}")


class StoreError(Exception):
    """A file of the callbacks directory cannot be written."""


class NewerSchema(StoreError):
    """The file to write carries a higher schema and is left alone."""


def default_root() -> Path:
    """The callbacks directory, absolute: the process runs in `/`."""
    override = os.environ.get(ENV_DIR)
    if override:
        return Path(os.path.abspath(override))
    return Path.home() / ".local" / "state" / "ralphd" / "callbacks"


@dataclass(frozen=True)
class Run:
    """One run: the resolved state directory and the run id."""

    state_dir: str
    run_id: str

    @classmethod
    def at(cls, state_dir: str | os.PathLike[str], run_id: str) -> Run:
        return cls(os.path.realpath(state_dir), run_id)

    @property
    def key(self) -> str:
        identity = os.fsencode(self.state_dir) + b"\0" + os.fsencode(self.run_id)
        return hashlib.sha256(identity).hexdigest()


def inbox_key(command: str) -> str:
    """The inbox of `command`: its bytes as given, nothing normalised."""
    return hashlib.sha256(os.fsencode(command)).hexdigest()


class RunGone(StoreError):
    """The run to register for has no directory any more."""


class FileLock:
    """A held `flock`. The descriptor is not inherited by a child unless it is
    passed on explicitly (`pass_fds`)."""

    def __init__(self, fd: int) -> None:
        self._fd: int | None = fd

    def keep_over_exec(self) -> None:
        """Let the process that replaces this one by `exec` hold the lock from
        its first moment on: `Store.try_lock_process` finds it there."""
        os.set_inheritable(self.fileno(), True)

    @property
    def held(self) -> bool:
        return self._fd is not None

    def fileno(self) -> int:
        if self._fd is None:
            raise StoreError("the lock was released")
        return self._fd

    def hand_over(self) -> None:
        """Close without unlocking: a child that got the descriptor
        (`pass_fds`) holds the lock on, until it releases it or ends."""
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)

    def takes(self) -> int:
        """Of a launch lock: how often it was held exclusively."""
        return os.fstat(self.fileno()).st_size

    def release(self) -> None:
        """Unlock explicitly, also for any child that still has the file open.
        Safe to call twice."""
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def __enter__(self):
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


class InboxLock(FileLock):
    """The held lock of one inbox, and the only way to write its file."""

    def __init__(self, fd: int, store: Store, command: str) -> None:
        super().__init__(fd)
        self._store = store
        self._command = command

    def read(self) -> dict[str, Any] | None:
        return self._store.inbox(self._command)

    def write(self, record: dict[str, Any]) -> None:
        self.fileno()
        self._store._write_json(self._store._inbox_path(self._command, "json"), record)

    def write_script(self) -> Path:
        """Write the script of the inbox, which holds the command as it was
        given, so that no argument list has to hold it."""
        self.fileno()
        path = self._store.script_path(self._command)
        self._store._replace(path, os.fsencode(self._command) + b"\n")
        return path


class Registry:
    """Writes and removals of registration and run files, under the registry
    lock. `Store.registry()` hands it out and it stops working on exit."""

    def __init__(self, store: Store, lock: FileLock) -> None:
        self._store = store
        self._lock = lock

    def write_registration(self, record: dict[str, Any]) -> None:
        self._lock.fileno()
        path = self._store._registration_path(record["id"])
        if path is None:
            raise StoreError("not a registration id")
        self._store._write_json(path, record)

    def remove_registration(self, registration_id: str) -> bool:
        self._lock.fileno()
        path = self._store._registration_path(registration_id)
        return path is not None and self._store._remove(path)

    def write_run(self, run: Run, record: dict[str, Any]) -> None:
        self._lock.fileno()
        self._store._write_json(self._store._run_path(run, "json"),
                                {**record, "stateDir": run.state_dir, "run": run.run_id})

    def remove_run(self, run: Run) -> bool:
        self._lock.fileno()
        return self._store._remove(self._store._run_path(run, "json"))

    def drop_run(self, run: Run) -> OSError | None:
        """Remove the run file once no registration of the run is left, and
        never before: `start` looks for nothing but that file to tell whether a
        used id has callbacks. A registration that cannot be read, or that is
        skipped and not known to be another run's, can be this run's, so the run
        file stays and the error is given."""
        self._store.run_file(run)  # one of a higher schema is named, also if it stays
        unread: list[OSError] = []
        if self._store.registrations(run, unread) or unread:
            return unread[0] if unread else None
        if (skipped := self._store.skipped_registration(run)) is not None:
            return skipped
        self.remove_run(run)
        return None


class Store:
    def __init__(self, root: Path | None = None) -> None:
        self.root = default_root() if root is None else Path(root)
        self._named: set[tuple[str, str]] = set()

    # -- reading: no lock, since every file is replaced atomically ----------

    def any_registrations(self) -> bool:
        """One directory check, for the look every command takes."""
        try:
            with os.scandir(self.root / "registrations") as entries:
                return any(e.name.endswith(".json") and not e.name.startswith(".")
                           for e in entries)
        except OSError:
            return False

    def registrations(self, run: Run | None = None,
                      unread: list[OSError] | None = None) -> list[dict[str, Any]]:
        """The readable registrations, of one run or of all, ordered by id.
        One that does not name its own file cannot be called up by its id, and
        one with text that is no path or argument cannot be acted on: both are
        skipped. `unread` gets the error of each file that is there and
        cannot be read, whose run is so not known. A file that is not named as
        a registration is, as one of a newer ralphctl may be, is none of them;
        it is read only to be named in the log."""
        records = []
        for path in self._registration_files():
            named = _REGISTRATION_ID.fullmatch(path.stem) is not None
            record = self._read_json(path, unread if named else None)
            if record is None or not named:
                continue
            if record.get("id") != path.stem or any(
                    isinstance(value := record.get(key), str) and not _is_text(value)
                    for key in ("command", "stateDir", "run")):
                self._name(path, "does not hold its own id or usable text, skipped")
                continue
            if run is None or (record.get("stateDir"), record.get("run")) == (
                    run.state_dir, run.run_id):
                records.append(record)
        return records

    def skipped_registration(self, run: Run) -> OSError | None:
        """For `run` with no registration that `registrations` gives: the error
        of a file it passes over, for a higher schema, its name or what is in it,
        that does not name another run id. The state directory such a file
        names is not looked at. This ends at the first such file, so it is
        `registrations` that names them all in the log."""
        for path in self._registration_files():
            try:
                record = _parse(path.read_bytes())
            except FileNotFoundError:
                continue
            except OSError as exc:
                return exc
            if _is_of_another(path, record, run):
                continue
            return OSError(errno.EPERM, "a registration of a newer ralphctl, "
                           "or a damaged one, is left alone", str(path))
        return None

    def registration(self, registration_id: str) -> dict[str, Any] | None:
        path = self._registration_path(registration_id)
        return None if path is None else self._read_json(path)

    def runs_with_files(self, unread: list[OSError] | None = None) -> list[Run]:
        """The runs that have a readable run file; `unread` as in
        `registrations`."""
        try:
            names = sorted(os.listdir(self.root / "runs"))
        except FileNotFoundError:
            return []
        records = (self._read_json(self.root / "runs" / name, unread) for name in names
                   if name.endswith(".json") and not name.startswith("."))
        return [Run(record["stateDir"], record["run"]) for record in records
                if record is not None and isinstance(record.get("stateDir"), str)
                and isinstance(record.get("run"), str)]

    def run_file(self, run: Run) -> dict[str, Any] | None:
        return self._read_json(self.run_file_path(run))

    def run_file_path(self, run: Run) -> Path:
        return self._run_path(run, "json")

    def has_run_file(self, run: Run) -> bool:
        """Whether the run has a run file, readable or not."""
        try:
            os.lstat(self.run_file_path(run))
        except FileNotFoundError:
            return False
        return True

    def inbox(self, command: str) -> dict[str, Any] | None:
        return self._read_json(self._inbox_path(command, "json"))

    def inbox_newer(self, command: str) -> bool:
        """Whether the inbox file is one of a higher schema, left alone."""
        return self._newer(self._inbox_path(command, "json"))

    def script_path(self, command: str) -> Path:
        return self._inbox_path(command, "sh")

    # -- locks --------------------------------------------------------------

    @contextlib.contextmanager
    def registry(self) -> Iterator[Registry]:
        """Wait for the registry lock and hold it for the block. Not
        re-entrant: a nested call waits for itself."""
        with self._lock(self.root / "registry.lock") as lock:
            yield Registry(self, lock)

    def launch_lock(self, run: Run) -> FileLock:
        """Wait for the run's launch lock."""
        lock = self._lock(self._run_path(run, "lock"))
        # A file that only grows, and grows without a block of the disk. A lock
        # that cannot be marked still keeps everyone else out.
        with contextlib.suppress(OSError):
            os.ftruncate(lock.fileno(), lock.takes() + 1)
        return lock

    def launch_lock_takes(self, run: Run) -> int:
        """How often the run's launch lock was held exclusively, also asked
        while it is."""
        try:
            return os.stat(self._run_path(run, "lock")).st_size
        except FileNotFoundError:
            return 0

    def try_share_launch_lock(self, run: Run) -> FileLock | None:
        """The run's launch lock, shared, without waiting: None while a `start`
        or `resume` holds it. No such command begins while it is held."""
        fd = self._open_lock(self._run_path(run, "lock"))
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
        except BaseException:
            os.close(fd)
            raise
        return FileLock(fd)

    def launch_lock_held(self, run: Run) -> bool:
        """Whether a `start` or `resume` holds the run's launch lock. Shared,
        so that two who look do not see each other."""
        return _held(self._run_path(run, "lock"))

    @contextlib.contextmanager
    def settled_run_file(self, run: Run) -> Iterator[dict[str, Any] | None]:
        """The run file for the block, or None when a `start` or `resume` holds
        the launch lock, since what it wrote there may be taken back.

        The lock is held (shared) for the whole block, so no such command begins
        in it: read there what the record says of the launches. Outside it, a new
        launch may have written to the record that the run file does not list."""
        with self.try_share_launch_lock(run) or contextlib.nullcontext() as lock:
            yield None if lock is None else self.run_file(run)

    def try_lock_process(self) -> FileLock | None:
        """The lock of the background process, or None when another holds it.
        One kept over an `exec` was never free and is taken over as it is."""
        path = self.root / "process.lock"
        fd = _kept_over_exec(path)
        if fd is None:
            fd = self._open_lock(path)
        return FileLock(fd) if _try_exclusive(fd) else None

    def process_running(self) -> bool:
        """Whether the background process holds its lock."""
        return _held(self.root / "process.lock")

    def try_lock_inbox(self, command: str) -> InboxLock | None:
        """The inbox lock, or None when another holder has it."""
        fd = self._open_lock(self._inbox_path(command, "lock"))
        return InboxLock(fd, self, command) if _try_exclusive(fd) else None

    # -- the log ------------------------------------------------------------

    def log(self, message: str) -> None:
        """Append one timed line: at most `LOG_MAX_BYTES` in `log`, plus one
        older `log.1`. The caller keeps commands and event text out. A log that
        cannot be written fails nothing."""
        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        text = f"{stamp} {message[:_LOG_LINE_MAX_CHARS]}".replace("\n", " ")
        line = (text + "\n").encode("utf-8", "backslashreplace")
        path = self.root / "log"
        with contextlib.suppress(OSError), self._lock(self.root / "log.lock"):
            with contextlib.suppress(FileNotFoundError):
                if path.stat().st_size + len(line) > LOG_MAX_BYTES:
                    os.replace(path, self.root / "log.1")
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.fchmod(fd, 0o600)
                os.write(fd, line)
            finally:
                os.close(fd)

    # -- paths and files ----------------------------------------------------

    def _registration_path(self, registration_id: str) -> Path | None:
        # the id can come from a command line, so it never forms another path
        if not _REGISTRATION_ID.fullmatch(registration_id):
            return None
        return self.root / "registrations" / f"{registration_id}.json"

    def _registration_files(self) -> list[Path]:
        """The files of the registrations, also those that only a newer
        ralphctl may have named."""
        try:
            names = sorted(os.listdir(self.root / "registrations"))
        except FileNotFoundError:
            return []
        return [self.root / "registrations" / name for name in names
                if name.endswith(".json") and not name.startswith(".")]

    def _run_path(self, run: Run, suffix: str) -> Path:
        return self.root / "runs" / f"{run.key}.{suffix}"

    def _inbox_path(self, command: str, suffix: str) -> Path:
        return self.root / "inboxes" / f"{inbox_key(command)}.{suffix}"

    def _ensure_dir(self, directory: Path) -> None:
        """`directory` (the root or one inside it) at mode 0700, whatever the
        umask."""
        os.makedirs(self.root.parent, exist_ok=True)
        for path in dict.fromkeys((self.root, directory)):
            with contextlib.suppress(FileExistsError):
                os.mkdir(path, 0o700)
            os.chmod(path, 0o700)

    def _open_lock(self, path: Path) -> int:
        self._ensure_dir(path.parent)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        os.fchmod(fd, 0o600)
        return fd

    def _lock(self, path: Path) -> FileLock:
        fd = self._open_lock(path)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except BaseException:
            os.close(fd)
            raise
        return FileLock(fd)

    def _read_json(self, path: Path,
                   unread: list[OSError] | None = None) -> dict[str, Any] | None:
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            self._name(path, f"cannot be read ({exc.strerror})")
            if unread is not None:
                unread.append(exc)
            return None
        record = _parse(data)
        schema = _schema(record)
        if schema is None:
            self._name(path, "is not a JSON object with a schema, skipped")
            return None
        if schema > SCHEMA:
            self._name(path, f"has schema {schema}, newer than {SCHEMA}, left alone")
            return None
        return record

    def _newer(self, path: Path) -> bool:
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            return False
        schema = _schema(_parse(data))
        if schema is None or schema <= SCHEMA:
            return False
        self._name(path, f"has schema {schema}, newer than {SCHEMA}, left alone")
        return True

    def _name(self, path: Path, what: str) -> None:
        """Log a problem with a file once per store, not at every look."""
        name = str(path.relative_to(self.root))
        if (name, what) in self._named:
            return
        self._named.add((name, what))
        self.log(f"{name} {what}")

    def _write_json(self, path: Path, record: dict[str, Any]) -> None:
        if self._newer(path):
            raise NewerSchema(f"{path} is of a newer ralphctl and is left alone")
        self._replace(path, (json.dumps({**record, "schema": SCHEMA}) + "\n").encode("ascii"))

    def _replace(self, path: Path, data: bytes) -> None:
        self._ensure_dir(path.parent)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".", suffix=".tmp")
        try:
            try:
                os.fchmod(fd, 0o600)
                rest = memoryview(data)
                while rest:
                    rest = rest[os.write(fd, rest):]
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def _remove(self, path: Path) -> bool:
        if self._newer(path):
            return False
        try:
            os.unlink(path)
        except FileNotFoundError:
            return False
        return True


def _try_exclusive(fd: int) -> bool:
    """Lock `fd` without waiting; it is closed when another holds the file."""
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return False
    except BaseException:
        os.close(fd)
        raise
    return True


def _kept_over_exec(path: Path) -> int | None:
    """The descriptor with which this process already had `path` open when it
    began. Only `keep_over_exec` makes one inheritable, and it ends here."""
    try:
        wanted = os.stat(path)
        numbers = sorted(int(name) for name in os.listdir("/dev/fd"))
    except (OSError, ValueError):
        return None
    for fd in numbers:
        with contextlib.suppress(OSError):  # the one that listed them is closed
            if os.path.samestat(os.fstat(fd), wanted) and os.get_inheritable(fd):
                os.set_inheritable(fd, False)
                return fd
    return None


def _held(path: Path) -> bool:
    """Whether the lock file at `path` is held exclusively. Asked with a shared
    lock, so that two who look do not see each other."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def _parse(data: bytes) -> Any:
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        return None


def _is_of_another(path: Path, record: Any, run: Run) -> bool:
    """Whether a registration file that is not a readable one of `run` is
    another run's: it names another run id, or it is usable, and so tells runs
    with one id apart by their state directory."""
    run_id = record.get("run") if isinstance(record, dict) else None
    if not isinstance(run_id, str) or not run_id:
        return False
    return run_id != run.run_id or _is_usable(path, record)


def _is_usable(path: Path, record: dict[str, Any]) -> bool:
    """Whether a registration file holds all that listing and delivery read of
    one. What lacks some of it is passed over there, and its state directory
    says nothing."""
    start, park = record.get("start"), record.get("park")
    return (
        _schema(record) == SCHEMA
        and _REGISTRATION_ID.fullmatch(path.stem) is not None
        and record.get("id") == path.stem
        and all(_is_text(record.get(key)) for key in ("command", "stateDir", "run"))
        and isinstance(start, dict)
        # no file is longer than a signed 64-bit offset can say
        and all(type(start.get(key)) is int and 0 <= start[key] < 2**63
                for key in ("offset", "endings"))
        and all(key in start and isinstance(start[key], str | None)
                for key in ("line", "first"))
        and (not park or is_park(park)))


def _is_text(value: Any) -> bool:
    """Whether `value` is text that can be a path or a process argument."""
    if not isinstance(value, str) or "\0" in value:
        return False
    try:
        os.fsencode(value)
    except UnicodeError:
        return False
    return True


def is_park(park: Any) -> bool:
    """Whether `park` is an open park as a registration notes one, with a time
    that a call can be made up from."""
    if not isinstance(park, dict) or "reason" not in park:
        return False
    reason = "" if park["reason"] is None else park["reason"]
    if not all(isinstance(value, str) and value.isascii()
               for value in (park.get("id"), park.get("time"), reason)):
        return False
    try:
        return datetime.fromisoformat(park["time"]).tzinfo is not None
    except ValueError:
        return False


def _schema(record: Any) -> int | None:
    if not isinstance(record, dict):
        return None
    schema = record.get("schema")
    if type(schema) is not int or schema < 1:
        return None
    return schema
