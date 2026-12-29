"""The contexts: one file, ``contexts.json``, mode 0600, in ``ralphd`` of the user's config directory
(PRD G.1). It holds the path of a token file and never a token. The directory is made 0700; the mode of a
directory that is there already is never changed. A change is made under a lock on the directory and
replaces the file whole."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import pwd
import re
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import asdict, dataclass, field

from ralphd.dist.client.failure import USAGE, Failed

FILE = "contexts.json"
VERSION = 1
MAX_BYTES = 1 << 20
LOCK_RETRY = 0.05
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")


@dataclass(frozen=True)
class Context:
    url: str
    ca_file: str | None = None
    token_file: str | None = None
    controller_id: str | None = None  # of the controller first met at `url`


@dataclass
class Store:
    contexts: dict[str, Context] = field(default_factory=dict)
    current: str | None = None


def check_name(name: str) -> str:
    if not _NAME.match(name):
        raise Failed(USAGE, "a context's name is 1 to 64 of A-Z a-z 0-9 . _ - and starts with a letter or digit")
    return name


def directory(env: Mapping[str, str]) -> str:
    """``$XDG_CONFIG_HOME/ralphd``, else ``.config/ralphd`` of the home `env` names."""
    base = env.get("XDG_CONFIG_HOME", "")
    if not os.path.isabs(base):
        base = os.path.join(env.get("HOME") or pwd.getpwuid(os.getuid()).pw_dir, ".config")
    return os.path.join(base, "ralphd")


def load(env: Mapping[str, str]) -> Store:
    """What the file holds; nothing when there is none."""
    path = os.path.join(directory(env), FILE)
    try:
        with open(path, "rb") as found:
            raw = found.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return Store()
    except OSError as error:
        raise Failed(USAGE, f"{path} cannot be read: {error.strerror}") from None
    try:
        return _parsed(raw)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Failed(USAGE, f"{path} is no context file") from None


def _parsed(raw: bytes) -> Store:
    if len(raw) > MAX_BYTES:
        raise ValueError("too long")
    document = json.loads(raw)
    if document["version"] != VERSION:
        raise ValueError("another version")
    store = Store({name: Context(**held) for name, held in document["contexts"].items()}, document["current"])
    for held in store.contexts.values():
        if not isinstance(held.url, str) or not all(
            one is None or isinstance(one, str) for one in (held.ca_file, held.token_file, held.controller_id)
        ):
            raise TypeError("a member that is no text")
    if store.current is not None and store.current not in store.contexts:
        raise ValueError("the current context is none of them")
    return store


@contextlib.contextmanager
def editing(env: Mapping[str, str], wait: Callable[[float], None] = time.sleep) -> Iterator[Store]:
    """The store, to change: it is written when the block ends without an exception. `wait` lets some
    seconds pass while another client holds the lock, and may raise to give up."""
    where = directory(env)
    _make(where)
    lock = os.open(where, os.O_RDONLY | os.O_DIRECTORY)
    try:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                wait(LOCK_RETRY)
        store = load(env)
        yield store
        _write(where, store)
    finally:
        os.close(lock)


def _make(where: str) -> None:
    """Make `where` 0700, unless it is there: then it is left as it is."""
    os.makedirs(os.path.dirname(where), exist_ok=True)
    try:
        os.mkdir(where, 0o700)
    except FileExistsError:
        return
    os.chmod(where, 0o700)  # whatever the umask took


def _write(where: str, store: Store) -> None:
    document = {
        "version": VERSION,
        "current": store.current,
        "contexts": {name: asdict(held) for name, held in sorted(store.contexts.items())},
    }
    handle, temporary = tempfile.mkstemp(dir=where, prefix=".contexts-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            os.fchmod(out.fileno(), 0o600)
            json.dump(document, out, indent=2)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, os.path.join(where, FILE))
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
