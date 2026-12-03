"""The unit boundary, enforced at runtime (PRD A.3).

A test under tests/unit/ stays inside its own process and its own temp dir. While its body
runs, this plugin makes each of these five things fail the test with a message that names
it:

* a subprocess (`subprocess.Popen` and so `run`/`check_output`, `os.system`, `os.posix_spawn`,
  `os.fork`),
* a socket (a `socket.socket` that is not the wrapper of an existing descriptor, so
  `socket.socketpair()` and asyncio's own self-pipe stay legal),
* a sleep (`time.sleep`, however the name was imported),
* a read of the wall clock (`time.time`, `time.time_ns`, `datetime.now`, `utcnow`, `today`,
  `date.today`), and
* a write outside the temp dir (an `open` for writing, `os.open` with a write flag, `mkdir`,
  `remove`, `unlink`, `rmdir`, `rename`, `replace`, `symlink`, `link` on a path outside the
  session's pytest temp dir; `tempfile` is pointed at that dir while the body runs).

Sleeps and clock reads are caught by a per-thread profile hook on the C call, so a name
imported before the test started (`from time import sleep`) is caught too, and only a call
made from Python source is looked at. A call made from the standard library or an installed
package (asyncio asking the monotonic clock, logging stamping a record) is not the test's
and is let through. The clock adapter (`CLOCK_ADAPTER_MODULES`) is the one place under tests/
that may read the real clock or sleep on purpose, so a call made from it is allowed too.

Only the body of a test under tests/unit/ is guarded (the `call` phase, in the test's own
thread). A test that needs the real thing belongs in tests/component/<area>/.

A guarded call raises `UnitBoundaryBreach` at the call site. A test that swallows it still
fails: the breach is recorded and the plugin fails the test when the body ends. The behaviour
is described in docs/testing.md ("The unit boundary").
"""

from __future__ import annotations

import builtins
import datetime
import io
import os
import socket
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
from pathlib import Path

import pytest

from tests import tier_layers

# The files a real-clock read or a sleep is allowed from, relative to the repository root.
CLOCK_ADAPTER_MODULES = ("tests/event_wait.py",)

REPO_ROOT = tier_layers.REPO_ROOT
_OPEN_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


class UnitBoundaryBreach(AssertionError):
    """A test under tests/unit/ did something the unit boundary forbids."""


def _system_prefixes() -> tuple[str, ...]:
    paths = sysconfig.get_paths()
    found = {paths.get(k) for k in ("stdlib", "platstdlib", "purelib", "platlib")}
    return tuple(sorted({os.path.realpath(p) + os.sep for p in found if p}))


_SYSTEM_PREFIXES = _system_prefixes()
_ADAPTERS = tuple(str((REPO_ROOT / rel).resolve()) for rel in CLOCK_ADAPTER_MODULES)
_caller_ok_cache: dict[str, bool] = {}


def _caller_is_exempt(filename: str) -> bool:
    """A frame the clock hook lets through: the standard library, an installed package,
    frozen/synthetic code, or a clock adapter."""
    cached = _caller_ok_cache.get(filename)
    if cached is None:
        if filename.startswith("<"):
            cached = True
        else:
            real = os.path.realpath(filename)
            cached = real in _ADAPTERS or real.startswith(_SYSTEM_PREFIXES)
        _caller_ok_cache[filename] = cached
    return cached


_CLOCK_BUILTINS = {time.time, time.time_ns}
_SLEEP_BUILTINS = {time.sleep}
_DATETIME_CLASSMETHODS = {"now", "utcnow", "today"}


def _describe(argument) -> str:
    text = repr(argument)
    return text if len(text) <= 80 else text[:77] + "..."


class _Guard:
    """The patches and the profile hook of one guarded test body."""

    def __init__(self, nodeid: str, allowed_root: Path | None):
        self.nodeid = nodeid
        self.thread = threading.get_ident()
        self.allowed_root = os.path.realpath(allowed_root) if allowed_root else None
        self.breaches: list[str] = []
        self._undo: list = []
        self._previous_profile = None
        self._previous_tempdir = None

    # -- reporting ---------------------------------------------------------
    def breach(self, kind: str, what: str, advice: str) -> UnitBoundaryBreach:
        message = (
            f"unit boundary breach ({kind}): {what}. A test under tests/unit/ stays in its own "
            f"process and temp dir: {advice}, or move the module to tests/component/<area>/")
        self.breaches.append(message)
        return UnitBoundaryBreach(message)

    def mine(self) -> bool:
        return threading.get_ident() == self.thread

    # -- patching ----------------------------------------------------------
    def _patch(self, owner, name: str, replacement) -> None:
        original = getattr(owner, name)
        self._undo.append((owner, name, original))
        setattr(owner, name, replacement)

    def _forbid(self, owner, name: str, kind: str, label: str, advice: str, arg_text=None) -> None:
        """Refuse a call that starts a process (the only caller, so the message says so)."""
        original = getattr(owner, name)
        guard = self

        def refused(*args, **kwargs):
            if guard.mine():
                shown = _describe(arg_text(args, kwargs)) if arg_text else ""
                raise guard.breach(kind, f"the test started a subprocess through {label}({shown})", advice)
            return original(*args, **kwargs)

        self._patch(owner, name, refused)

    def _path_of(self, args, kwargs):
        value = args[0] if args else kwargs.get("path", kwargs.get("file", kwargs.get("src")))
        return value

    def _outside(self, target) -> bool:
        if self.allowed_root is None or isinstance(target, int) or target is None:
            return False
        try:
            raw = os.fspath(target)
        except TypeError:
            return False
        if isinstance(raw, bytes):
            raw = os.fsdecode(raw)
        real = os.path.realpath(raw)
        if real == os.devnull:
            return False
        return not (real == self.allowed_root or real.startswith(self.allowed_root + os.sep))

    def _guard_write(self, owner, name: str, label: str, writes=lambda a, k: True, targets=None) -> None:
        original = getattr(owner, name)
        guard = self

        def checked(*args, **kwargs):
            if guard.mine() and writes(args, kwargs) and "dir_fd" not in kwargs:
                for target in (targets(args, kwargs) if targets else [guard._path_of(args, kwargs)]):
                    if guard._outside(target):
                        raise guard.breach(
                            "write outside the temp dir",
                            f"the test wrote {os.fspath(target)!r} through {label}",
                            "write under the tmp_path fixture")
            return original(*args, **kwargs)

        self._patch(owner, name, checked)

    def install(self) -> None:
        advice_sub = "call the function directly or fake the process"
        argv = lambda a, k: (a[1] if len(a) > 1 else k.get("args", ""))  # noqa: E731
        self._forbid(subprocess.Popen, "__init__", "subprocess", "subprocess.Popen", advice_sub, argv)
        for name in ("system", "posix_spawn", "posix_spawnp", "fork", "forkpty"):
            if hasattr(os, name):
                self._forbid(os, name, "subprocess", f"os.{name}", advice_sub,
                             lambda a, k: a[0] if a else "")
        self._install_socket()
        for target, name in ((builtins, "open"), (io, "open")):
            self._guard_write(target, name, name, writes=_open_writes)
        self._guard_write(os, "open", "os.open", writes=_os_open_writes)
        for name in ("mkdir", "remove", "unlink", "rmdir"):
            self._guard_write(os, name, f"os.{name}")
        for name in ("rename", "replace"):
            self._guard_write(os, name, f"os.{name}", targets=lambda a, k: [*a[:2]] or [k.get("src"), k.get("dst")])
        for name in ("symlink", "link"):
            self._guard_write(os, name, f"os.{name}", targets=lambda a, k: [a[1] if len(a) > 1 else k.get("dst")])
        if self.allowed_root is not None:
            self._previous_tempdir = tempfile.tempdir
            tempfile.tempdir = self.allowed_root
        self._previous_profile = sys.getprofile()
        sys.setprofile(self._profile)

    def _install_socket(self) -> None:
        original = socket.socket.__init__
        guard = self

        def refused(sock, family=-1, type=-1, proto=-1, fileno=None):
            if fileno is None and guard.mine():
                raise guard.breach(
                    "socket", f"the test opened a socket (family={family!r}, type={type!r})",
                    "fake the connection or use socket.socketpair()")
            return original(sock, family, type, proto, fileno)

        self._patch(socket.socket, "__init__", refused)

    def remove(self) -> None:
        sys.setprofile(self._previous_profile)
        for owner, name, original in reversed(self._undo):
            setattr(owner, name, original)
        self._undo.clear()
        if self.allowed_root is not None:
            tempfile.tempdir = self._previous_tempdir

    # -- the C-call hook ---------------------------------------------------
    def _profile(self, frame, event, arg):
        if event != "c_call":
            return
        if arg in _SLEEP_BUILTINS:
            kind, what, advice = "sleep", "the test slept on the real clock (time.sleep)", "drive a fake clock"
        elif arg in _CLOCK_BUILTINS:
            kind, what, advice = "wall clock", f"the test read the wall clock ({arg.__name__})", "inject a fake clock"
        elif (getattr(arg, "__name__", None) in _DATETIME_CLASSMETHODS
              and isinstance(getattr(arg, "__self__", None), type)
              and issubclass(arg.__self__, datetime.date)):
            kind, what, advice = (
                "wall clock", f"the test read the wall clock ({arg.__self__.__name__}.{arg.__name__})",
                "inject a fake clock")
        else:
            return
        if _caller_is_exempt(frame.f_code.co_filename):
            return
        raise self.breach(kind, what, advice)


def _open_writes(args, kwargs) -> bool:
    mode = args[1] if len(args) > 1 else kwargs.get("mode", "r")
    return isinstance(mode, str) and any(c in mode for c in "wax+")


def _os_open_writes(args, kwargs) -> bool:
    flags = args[1] if len(args) > 1 else kwargs.get("flags", 0)
    return bool(flags & _OPEN_WRITE_FLAGS)


def _is_unit(item) -> bool:
    return tier_layers.layer_of(item.nodeid) == "unit"


def _temp_root(item) -> Path | None:
    factory = getattr(item.config, "_tmp_path_factory", None)
    if factory is None:
        return None
    try:
        return Path(factory.getbasetemp())
    except Exception:  # noqa: BLE001 -- a temp root that cannot be made is "no temp root", not a breach
        return None


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    """Run the body of a tests/unit/ test inside the unit boundary."""
    if not _is_unit(item):
        yield
        return
    guard = _Guard(item.nodeid, _temp_root(item))
    guard.install()
    try:
        outcome = yield
    finally:
        guard.remove()
    if guard.breaches and outcome.excinfo is None:
        outcome.force_exception(UnitBoundaryBreach(
            "a test under tests/unit/ crossed the unit boundary and swallowed the failure: "
            + guard.breaches[0]))
