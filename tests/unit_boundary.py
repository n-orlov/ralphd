"""The unit boundary, enforced at runtime (PRD A.3).

A test under tests/unit/ stays inside its own process and its own temp dir. While its body
runs, this plugin makes each of these five things fail the test with a message that names
it:

* a subprocess (`subprocess.Popen` and so `run`/`check_output`, `os.system`, `os.posix_spawn`,
  `os.fork`),
* a socket (a `socket.socket` that is not the wrapper of an existing descriptor, so
  `socket.socketpair()` and asyncio's own self-pipe stay legal),
* a sleep (`time.sleep`, however the name was imported, and an `asyncio.sleep` that is not one
  of the two legal forms below; it is caught where the `sleep` coroutine starts, however the
  loop schedules its timer),
* a read of the wall clock (`time.time`, `time.time_ns`, `datetime.now`, `utcnow`, `today`,
  `date.today`), and
* a write outside the temp dir (an `open` for writing, `os.open` with a write flag, `mkdir`,
  `remove`, `unlink`, `rmdir`, `rename`, `replace`, `symlink`, `link`, `truncate`, `chmod`,
  `chown`, `utime`, `setxattr`, `removexattr`, `mkfifo`, `mknod`, `lchown`, `ftruncate`,
  `fchmod`, `fchown`, `sqlite3.connect` on a path outside the session's pytest temp dir;
  `tempfile` is pointed at that dir while the body runs).

The boundary is fail closed: it accepts a small documented set of forms it can prove and
treats everything else as a breach. It never tries to work out what Python would do with an
unusual object. A type is matched against a listed type by identity, never by `==` or a hash
lookup (a metaclass can make a type compare equal to `float` or `str`).

**A test-owned `asyncio.sleep` is legal in two cases only.**

1. The delay is zero and its type is exactly `int` or exactly `float` (a bare yield to the
   loop). A `bool`, a subclass, `Decimal`, `Fraction` or any object with its own comparison or
   `__bool__` is not provable, and neither is a nonzero or negative delay.
2. The running loop is in the fake-clock registry (`FAKE_CLOCK_LOOP_TYPES`, matched by exact
   type, and `register_fake_clock_loop(loop)`, matched by identity). A loop is a fake clock
   because a test registered it, never because of how its `time()` behaves: the stock clock,
   an offset, scaled or delegating override and a fixed-tick clock outside the registry are
   real. `FakeClockLoop` (a virtual-time loop that jumps to its next timer) is registered
   by type.

Every other `asyncio.sleep` raises `UnitBoundaryBreach` naming `asyncio.sleep`, including a
delay whose comparison raises. A sleep awaited by the standard library or an installed package
is not the test's and is let through.

**A guarded write takes its arguments only from a small set.** A write-capable call (every one
in the list above, and `open`/`io.FileIO` in a write mode) is judged only when each path or
descriptor argument (the source of a `symlink` or `link` included, though only the new name is
judged by its effective path) is one of:

* an exact `str` or exact `bytes`,
* a standard-library pathlib path object (exactly `PurePath`, `PurePosixPath`,
  `PureWindowsPath`, `Path`, `PosixPath` or `WindowsPath`),
* an exact `int` descriptor (a path-or-descriptor call and the descriptor-only calls), and
* for a `dir_fd`: absent, `None` or an exact `int`.

Anything else raises `UnitBoundaryBreach` naming the operation before the target changes: a
`str`, `bytes` or `int` subclass (a `bool` too), any other object with `__index__` or
`__fspath__` (or both), a write-mode `open` or `io.FileIO` given an `opener` (the plain function
`tempfile.TemporaryFile` defines for its own `O_TMPFILE` open is the one exception), a non-int
`dir_fd`, and a mode, flags or `follow_symlinks` argument that is not an exact `str`, `int`
or `bool` (judged as a write, both ways). Calling a write with a missing argument is also
unprovable. An accepted form keeps the effective-path check: a relative path given with a
`dir_fd` is resolved against that descriptor's directory, a call that acts on a directory
entry (`unlink`, `rename`, `mkdir`, any call given `follow_symlinks=False`, ...) is judged by
the entry, not by a symlink's target, and an exact `int` given in place of a path
(`os.utime(fd)`, `os.fchmod(fd)`, `open(fd, "w")`) is judged by the file it names. The write
guard does not depend on how the function was reached: wrappers installed when this module
is imported (before any test module is collected) are what a name bound at collection time
holds, and an audit hook judges a write that reaches the C layer any other way (`posix`,
`io.FileIO`, a name bound earlier). Both act only while a guard is active.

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

import asyncio
import asyncio.base_events
import asyncio.tasks
import builtins
import datetime
import dis
import functools
import io
import operator
import os
import posix
import socket
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import types
import weakref
from pathlib import Path, PosixPath, PurePath, PurePosixPath, PureWindowsPath, WindowsPath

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


_ASYNCIO_DIR = os.path.dirname(os.path.realpath(asyncio.__file__)) + os.sep


def _is_asyncio_internal(filename: str) -> bool:
    return os.path.realpath(filename).startswith(_ASYNCIO_DIR)


_CLOCK_BUILTINS = {time.time, time.time_ns}
_SLEEP_BUILTINS = {time.sleep}
_DATETIME_CLASSMETHODS = {"now", "utcnow", "today"}


def _type_is(value, accepted) -> bool:
    """True when the exact type of `value` IS one of `accepted`, compared by identity. A
    membership test (`type(value) in accepted`) would ask the type's metaclass for `==` and
    `__hash__`, which a test can define to match any listed type: never used here."""
    kind = type(value)
    return any(kind is listed for listed in accepted)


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

    @staticmethod
    def _fd_directory(fd) -> str | None:
        """The directory a `dir_fd` descriptor names, or None when it cannot be told."""
        try:
            return os.path.realpath(os.readlink(f"/proc/self/fd/{fd}"))
        except (OSError, ValueError, TypeError, OverflowError):
            return None

    @staticmethod
    def _fd_file(fd: int) -> str | None:
        """The path of the file an open descriptor names, or None when it names no file in a
        directory tree: a pipe, a socket or an anonymous inode (`/proc` shows no absolute
        path), a file already unlinked (no tree holds it), or a descriptor that is not open (the
        call fails on its own)."""
        try:
            link = os.readlink(f"/proc/self/fd/{fd}")
            info = os.fstat(fd)
        except (OSError, ValueError, TypeError, OverflowError):
            return None
        if not link.startswith("/") or info.st_nlink == 0:
            return None
        return link

    @staticmethod
    def _resolve(raw: str, follow: bool) -> str:
        """The real path a call acts on. A call that follows a final symlink (`open`,
        `truncate`, `chmod`, ...) acts on the link's target. A call that acts on the
        directory entry itself (`unlink`, `rmdir`, `rename`, `mkdir`, the new name of a
        `symlink`, or any call made with `follow_symlinks=False`) acts on the entry: its
        parent directory resolved, then the final name, never the target a symlink names."""
        if follow:
            return os.path.realpath(raw)
        head, tail = os.path.split(raw.rstrip("/") or raw)
        if tail in ("", ".", ".."):
            return os.path.realpath(raw)
        return os.path.join(os.path.realpath(head or "."), tail)

    def _effective(self, target, dir_fd=None, follow=True, fds=False) -> str | None:
        """The effective real path a write touches, or None when there is nothing to check.

        Only called for arguments `require_provable` accepted: a descriptor is an exact `int`."""
        if self.allowed_root is None or target is None:
            return None
        if fds and type(target) is int:
            found = self._fd_file(target)
            return None if found is None else os.path.realpath(found)
        raw = os.fspath(target)
        if isinstance(raw, bytes):
            raw = os.fsdecode(raw)
        if dir_fd is not None and dir_fd != -1 and not os.path.isabs(raw):
            base = self._fd_directory(dir_fd)
            if base is None:
                return _UNRESOLVABLE  # a descriptor that cannot be resolved cannot be shown to be inside
            raw = os.path.join(base, raw)
        return self._resolve(raw, follow)

    def _inside(self, real: str) -> bool:
        return real == os.devnull or real == self.allowed_root or real.startswith(self.allowed_root + os.sep)

    def _outside(self, target, dir_fd=None, follow=True, fds=False) -> bool:
        """True when the effective path of `target` (a relative path resolved against
        `dir_fd`, or the working directory without one, a descriptor resolved to the file it
        names) is not under the session's temp dir."""
        real = self._effective(target, dir_fd, follow, fds)
        return real is not None and not self._inside(real)

    @classmethod
    def _resolved_of(cls, label: str, target) -> str:
        """For the message only, after the breach is decided: the resolved path the refused call
        would have written. `open` and `io.FileIO` take a descriptor before a path (an object
        with `__index__`, a `str` subclass included, is opened as the descriptor it gives), so
        for them the object's `__index__` is asked once and the file that descriptor names is
        shown. Every other call (and an `open` whose `__index__` fails) acts on the text a `str`
        or `bytes` subclass holds, read with the base type's own methods. The answer is never
        consulted to decide anything: the object is a breach whatever it says, and a detail that
        cannot be told is left out rather than replacing the breach."""
        try:
            if label == "open" and not _type_is(target, (str, bytes)) and hasattr(type(target), "__index__"):
                try:
                    fd = operator.index(target)
                except Exception:  # not a descriptor after all: `open` falls back to the text
                    fd = None
                if type(fd) is int:
                    found = cls._fd_file(fd)
                    named = os.path.realpath(found) if found is not None else "no file in a directory tree"
                    return f" (descriptor {fd}, resolved path {named!r})"
            if isinstance(target, str):
                text = str.__str__(target)
            elif isinstance(target, bytes):
                text = bytes.decode(target, "utf-8", "surrogateescape")
            else:
                return ""
            return f" (resolved path {os.path.realpath(text)!r})"
        except Exception:  # a message detail must never replace the breach
            return ""

    def require_provable(self, label: str, target, dir_fd, fds: bool, role: str = "path") -> None:
        """Raise a breach unless `target` and `dir_fd` are in the accepted set (see the module
        docstring): nothing about an unusual object is ever worked out, and nothing of the
        object's own runs. Called before the target changes."""
        kind = "write outside the temp dir"
        advice = "write under the tmp_path fixture with a plain str, bytes, pathlib path or int descriptor"
        if target is None:
            raise self.breach(kind, f"the test called {label} without a {role} the boundary can prove", advice)
        if not (_type_is(target, _ACCEPTED_PATHS) or (fds and type(target) is int)):
            raise self.breach(
                kind, f"the test passed a {type(target).__qualname__} as the {role} of "
                      f"{label}{self._resolved_of(label, target)}, which the boundary cannot prove is inside the temp dir", advice)
        if dir_fd is not None and type(dir_fd) is not int:
            raise self.breach(
                kind, f"the test passed a {type(dir_fd).__qualname__} as the dir_fd of {label}, which the "
                      "boundary cannot prove is a directory inside the temp dir", advice)

    def refuse(self, label: str, what: str) -> UnitBoundaryBreach:
        return self.breach(
            "write outside the temp dir", f"the test called {label} with {what} the boundary cannot prove",
            "write under the tmp_path fixture with plain arguments")

    def check_write(self, label: str, pairs, follows, fds: bool, sources=()) -> None:
        """Raise a breach for the first (target, dir_fd) pair that is not in the accepted set
        or whose effective path is outside the temp dir. `follows` is True (the call follows a
        final symlink), False (it acts on the entry), or None (not known: judged both ways,
        so neither may be outside). `sources` are the other path arguments of the call (the
        source of a `symlink` or `link`): each must be in the accepted set too, but it is not
        what the call writes, so its effective path is not judged."""
        for source, dir_fd in sources:
            self.require_provable(label, source, dir_fd, False, role="source")
        for target, dir_fd in pairs:
            self.require_provable(label, target, dir_fd, fds)
        for target, dir_fd in pairs:
            for follow in ((True, False) if follows is None else (follows,)):
                real = self._effective(target, dir_fd, follow, fds)
                if real is None or self._inside(real):
                    continue
                if fds and type(target) is int:
                    what = f"the test wrote through descriptor {target!r} ({real!r}) with {label}"
                else:
                    via = f" (relative to dir_fd={dir_fd!r})" if dir_fd not in (None, -1) else ""
                    entry = "" if follow else " (the directory entry itself)"
                    what = f"the test wrote {os.fsdecode(os.fspath(target))!r}{via}{entry} through {label}"
                raise self.breach("write outside the temp dir", what, "write under the tmp_path fixture")

    def install(self) -> None:
        global _ACTIVE
        advice_sub = "call the function directly or fake the process"
        argv = lambda a, k: (a[1] if len(a) > 1 else k.get("args", ""))  # noqa: E731
        self._forbid(subprocess.Popen, "__init__", "subprocess", "subprocess.Popen", advice_sub, argv)
        for name in ("system", "posix_spawn", "posix_spawnp", "fork", "forkpty"):
            if hasattr(os, name):
                self._forbid(os, name, "subprocess", f"os.{name}", advice_sub,
                             lambda a, k: a[0] if a else "")
        self._install_socket()
        if self.allowed_root is not None:
            self._previous_tempdir = tempfile.tempdir
            tempfile.tempdir = self.allowed_root
        # The filesystem writes are guarded by the wrappers installed once at import and the
        # audit hook behind them (`_install_write_guards`): both act only while this is set.
        _ACTIVE = self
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

    def _async_sleep_breach(self, frame) -> UnitBoundaryBreach | None:
        """A breach when `frame` is the start of a test-owned `asyncio.sleep` that is not one of
        the two legal forms: a delay of exactly zero whose type is exactly `int` or `float`, or
        any delay on a running loop in the fake-clock registry.

        The check is made where the `sleep` coroutine starts (the profile hook's `call`
        event), not where the timer is armed, so it does not matter how the loop schedules
        the wait: `call_later`, `call_at`, an override that delegates, a wrapper around either.
        Nothing is measured and no comparison runs on an object of the test's own: a delay
        that is not an exact `int` or `float` is not provable, so it is a breach. A sleep
        awaited by the standard library (outside asyncio's own task machinery), an installed
        package or the clock adapter is not the test's, as for `time.sleep`."""
        delay = frame.f_locals.get("delay")
        if _type_is(delay, (int, float)) and delay == 0:
            return None
        if _is_fake_clock_loop(asyncio.events._get_running_loop()):
            return None
        origin = frame.f_back
        # A sleep wrapped in a task (`gather`, `wait_for`, `create_task`) has no awaiting
        # frame: the loop itself is its caller, and the test spawned it.
        if origin is not None and not _is_asyncio_internal(origin.f_code.co_filename) and (
                _caller_is_exempt(origin.f_code.co_filename)):
            return None
        return self.breach(
            "sleep", f"the test slept on a clock the boundary cannot prove fake (asyncio.sleep({_describe_delay(delay)}))",
            "drive a registered fake-clock loop or yield with asyncio.sleep(0)")

    def remove(self) -> None:
        global _ACTIVE
        sys.setprofile(self._previous_profile)
        if _ACTIVE is self:
            _ACTIVE = None
        for owner, name, original in reversed(self._undo):
            setattr(owner, name, original)
        self._undo.clear()
        if self.allowed_root is not None:
            tempfile.tempdir = self._previous_tempdir

    # -- the C-call hook ---------------------------------------------------
    def _profile(self, frame, event, arg):
        if event == "call":
            if frame.f_code is _SLEEP_CODE:
                breach = self._async_sleep_breach(frame)
                if breach is not None:
                    raise breach
            return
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


_ACCEPTED_PATHS = (str, bytes, PurePath, PurePosixPath, PureWindowsPath, Path, PosixPath, WindowsPath)
_SLEEP_CODE = asyncio.tasks.sleep.__code__
_UNRESOLVABLE = "<unresolvable dir_fd>"


# --- the fake-clock registry ---------------------------------------------------------
#
# A loop is a fake clock only when it is listed here: by exact type (`FAKE_CLOCK_LOOP_TYPES`,
# a subclass is not matched) or by identity (`register_fake_clock_loop`). Nothing about how
# a loop's `time()` behaves is looked at.

class FakeClockLoop(asyncio.SelectorEventLoop):
    """A virtual-time event loop: `time()` stands still until the loop has nothing ready, then
    jumps to the next timer, so a long `asyncio.sleep` returns at once. Registered by type."""

    def __init__(self) -> None:
        super().__init__()
        self.now = 0.0

    def time(self) -> float:
        return self.now

    def _run_once(self) -> None:
        if not self._ready and self._scheduled:
            self.now = max(self.now, self._scheduled[0]._when)
        super()._run_once()


FAKE_CLOCK_LOOP_TYPES: tuple[type, ...] = (FakeClockLoop,)
_REGISTERED_LOOPS: dict[int, weakref.ref] = {}


def register_fake_clock_loop(loop):
    """Declare `loop` (by identity) a fake clock, for a test that drives its own virtual-time
    loop. Returns `loop`."""
    key = id(loop)
    _REGISTERED_LOOPS[key] = weakref.ref(loop, lambda _ref, key=key: _REGISTERED_LOOPS.pop(key, None))
    return loop


def _is_fake_clock_loop(loop) -> bool:
    if loop is None:
        return False
    if _type_is(loop, FAKE_CLOCK_LOOP_TYPES):
        return True
    ref = _REGISTERED_LOOPS.get(id(loop))
    return ref is not None and ref() is loop


def _describe_delay(delay) -> str:
    """A delay for the message, without calling anything of the test's own: the value of an
    exact `int` or `float`, the type name otherwise."""
    return repr(delay) if _type_is(delay, (int, float)) else f"<{type(delay).__qualname__}>"


# --- the filesystem writes ---------------------------------------------------
#
# The write guard is installed once, when this module is imported (tests/conftest.py imports
# it before any test module is collected), and acts only while a guard is active in the
# calling thread. Two layers:
#
# * wrappers replace the os, builtins and io functions, so a name bound to one at collection
#   time (`from os import open`, `_open = os.open`) is the wrapper and sees every argument
#   (`dir_fd`, `follow_symlinks`, a descriptor given in place of a path);
# * an audit hook (`sys.addaudithook`) sees each write the C layer makes, however the
#   function was reached: a name bound before this module was imported, `posix.open`,
#   `io.FileIO`, a C extension. A call a wrapper already judged is not judged twice. The
#   audit event omits `open`'s `dir_fd` and every call's `follow_symlinks`: a relative path
#   opened by a call that passes `dir_fd` (or passes arguments the hook cannot see) counts
#   as unresolvable, and a call that may or may not follow a symlink is judged both ways.

_ACTIVE: _Guard | None = None
_TLS = threading.local()
_WRAPPED = "__unit_boundary_original__"
_FROZEN_IMPORTLIB = "<frozen importlib._bootstrap_external>"


def _current() -> _Guard | None:
    guard = _ACTIVE
    return guard if guard is not None and guard.mine() else None


def _first_and(dir_fd_key: str | None = "dir_fd"):
    """The default target of a guarded call: the first argument (or `path=`/`fd=`), with
    `dir_fd=`."""
    def pairs(args, kwargs):
        target = args[0] if args else next((kwargs[k] for k in ("path", "file", "fd") if k in kwargs), None)
        return [(target, kwargs.get(dir_fd_key) if dir_fd_key else None)]
    return pairs


def _write_wrapper(original, label: str, event: str | None, writes, targets, follows: bool, fds: bool,
                   sources=None):
    """A permanent wrapper of one write function. `follows` says the call follows a final
    symlink unless given `follow_symlinks=False`; `fds` says it accepts a descriptor."""
    @functools.wraps(original)
    def checked(*args, **kwargs):
        guard = _current()
        if guard is None:
            return original(*args, **kwargs)
        if writes(args, kwargs):
            follow_symlinks = kwargs.get("follow_symlinks", True)
            if not _plain(follow_symlinks):
                raise guard.refuse(label, f"a {type(follow_symlinks).__qualname__} follow_symlinks")
            guard.check_write(label, targets(args, kwargs), bool(follows and follow_symlinks), fds,
                              sources(args, kwargs) if sources else ())
        # The audit event the original raises was judged here, with every argument.
        _TLS.pending = event
        try:
            return original(*args, **kwargs)
        finally:
            _TLS.pending = None

    setattr(checked, _WRAPPED, original)
    return checked


def _replace(owners, name: str, label: str, event: str | None, writes=lambda a, k: True,
             targets=None, follows: bool = False, fds: bool = False, sources=None) -> None:
    """Put one wrapper of `name` on each of `owners` (a module or a tuple of modules that hold
    the same function), so the name resolves to the same object wherever it is looked up and
    a function pickled by reference still round-trips."""
    owners = owners if isinstance(owners, tuple) else (owners,)
    current = getattr(owners[0], name, None)
    if current is None:
        return
    original = getattr(current, _WRAPPED, current)  # a re-import wraps the original, once
    wrapper = _write_wrapper(original, label, event, writes, targets or _first_and(), follows, fds, sources)
    wrapper.__module__ = owners[0].__name__
    for owner in owners:
        setattr(owner, name, wrapper)
    if os in owners:
        # `os.open in os.supports_dir_fd` must stay true for code that asks after this.
        for capability in (os.supports_dir_fd, os.supports_fd, os.supports_follow_symlinks,
                           os.supports_effective_ids):
            if original in capability:
                capability.add(wrapper)


def _install_write_guards() -> None:
    # `open(fd, "w")` wraps a descriptor already open, one that may have been opened for
    # writing before the body ran (a fixture, a module-level handle, `os.dup`): the file the
    # descriptor names is judged before any byte is written. A write-mode `open` given an
    # `opener` is refused outright: the opener decides the real open, which cannot be proved.
    _replace((builtins, io), "open", "open", "open", writes=_open_writes, targets=_open_target,
             follows=True, fds=True)
    _replace(os, "open", "os.open", "open", writes=_os_open_writes, follows=True)
    # Calls that act on the directory entry they name, never on a symlink's target.
    for name, event in (("mkdir", "os.mkdir"), ("remove", "os.remove"), ("unlink", "os.remove"),
                        ("rmdir", "os.rmdir"), ("lchown", "os.chown"), ("lchmod", "os.chmod"),
                        ("lchflags", "os.chflags")):
        _replace(os, name, f"os.{name}", event)
    # The two that raise no audit event are guarded on the posix module too (the import system
    # reaches `posix` for its own bytecode writes, so nothing else there is wrapped).
    for name in ("mkfifo", "mknod"):
        _replace((os, posix), name, f"os.{name}", None)
    # Calls that follow a final symlink (unless follow_symlinks=False) and accept a descriptor,
    # then the calls that take only a descriptor.
    for name, event in (("truncate", "os.truncate"), ("chmod", "os.chmod"), ("chown", "os.chown"),
                        ("utime", "os.utime"), ("chflags", "os.chflags"), ("setxattr", "os.setxattr"),
                        ("removexattr", "os.removexattr"), ("ftruncate", "os.truncate"),
                        ("fchmod", "os.chmod"), ("fchown", "os.chown")):
        _replace(os, name, f"os.{name}", event, follows=True, fds=True)
    for name in ("rename", "replace"):
        _replace(os, name, f"os.{name}", "os.rename", targets=_two_paths("src_dir_fd", "dst_dir_fd"))
    # The source of a `symlink` (the text the link holds) and of a `link` (the file it names)
    # must be in the accepted set too: only the new name is judged by its effective path. The
    # audit event carries the source after Python converted it (an `__fspath__` already run), so
    # both are wrapped on the posix module as well, where the import system never reaches.
    _replace((os, posix), "symlink", "os.symlink", "os.symlink", targets=_destination("dir_fd"),
             sources=_source(None))
    _replace((os, posix), "link", "os.link", "os.link", targets=_destination("dst_dir_fd"),
             sources=_source("src_dir_fd"))
    if not getattr(sys, "_ralphd_unit_boundary_hooks", None):
        sys._ralphd_unit_boundary_hooks = []
    hooks = sys._ralphd_unit_boundary_hooks
    if _audit not in hooks:
        hooks.append(_audit)
        sys.addaudithook(_audit)


def _audit(event: str, args: tuple) -> None:
    judge = _AUDITED_WRITES.get(event)
    if judge is None:
        return
    guard = _current()
    if guard is None:
        return
    if getattr(_TLS, "pending", None) == event:
        _TLS.pending = None
        return
    caller = sys._getframe(1)
    if caller.f_code.co_filename == _FROZEN_IMPORTLIB and _in_pycache(event, args):
        return  # the import system caching bytecode for a module the test imported
    judge(guard, event, args, caller)


def _in_pycache(event: str, args: tuple) -> bool:
    if event == "open" and isinstance(args[0], int):  # a descriptor the import system opened
        args = (_Guard._fd_file(args[0]),)
    paths = args[:2] if event in ("os.rename",) else args[:1]
    return all(isinstance(p, str) and os.path.basename(os.path.dirname(p)) == "__pycache__"
               for p in paths) or (event == "os.mkdir" and isinstance(args[0], str)
                                   and os.path.basename(args[0]) == "__pycache__")


def _call_shape(frame) -> tuple[int, tuple[str, ...]] | None:
    """The (positional argument count, keyword names) of the call `frame` is making, or None
    when they cannot be told (`f(*a, **k)`, or the frame is not at a call)."""
    try:
        instructions = _INSTRUCTIONS.get(frame.f_code)
        if instructions is None:
            instructions = _INSTRUCTIONS[frame.f_code] = list(dis.get_instructions(frame.f_code))
    except Exception:  # code dis cannot read is "cannot be told"
        return None
    for index, instruction in enumerate(instructions):
        if instruction.offset != frame.f_lasti:
            continue
        before = instructions[index - 1] if index else None
        if instruction.opname == "CALL_KW":  # 3.13+: the names are the constant loaded last
            names = before.argval if before is not None and before.opname == "LOAD_CONST" else None
            return (instruction.arg - len(names), tuple(names)) if isinstance(names, tuple) else None
        if instruction.opname == "CALL":  # 3.12: KW_NAMES precedes a call with keywords
            if before is not None and before.opname == "KW_NAMES":
                return (instruction.arg - len(before.argval), tuple(before.argval))
            return (instruction.arg, ())
        return None
    return None


def _call_keywords(frame) -> tuple[str, ...] | None:
    """The keyword names of the call `frame` is making, or None when they cannot be told."""
    shape = _call_shape(frame)
    return None if shape is None else shape[1]


_INSTRUCTIONS: dict = {}


def _audit_open(guard: _Guard, event: str, args: tuple, caller) -> None:
    path, mode, flags = args
    if guard.allowed_root is None or not (isinstance(flags, int) and flags & _OPEN_WRITE_FLAGS):
        return
    label = "open" if mode is not None else "os.open"
    names = _call_keywords(caller)
    if mode is not None and _opener_possible(caller):
        # A write-mode `io.FileIO` (or an `_io.open`, a name bound before this module was
        # imported) given an opener, or a call whose arguments cannot be told: the opener decides
        # the real open, which cannot be proved.
        raise guard.refuse(label, "an opener, or arguments")
    # `FileIO(fd, "w")` wraps a descriptor already open: the file it names is judged before a
    # byte is written. Anything but an exact int, a str, bytes or a stdlib path is refused.
    guard.require_provable(label, path, None, mode is not None)
    if type(path) is int:
        guard.check_write("open", [(path, None)], True, True)
        return
    raw = os.fsdecode(os.fspath(path))
    dir_fd = None
    if not os.path.isabs(raw) and mode is None and (names is None or "dir_fd" in names):
        dir_fd = _UNRESOLVABLE_FD
    if dir_fd is _UNRESOLVABLE_FD:
        raise guard.breach(
            "write outside the temp dir",
            f"the test wrote {raw!r} through {label} relative to a dir_fd the boundary cannot see "
            "(the function was not reached through os.open)",
            "call os.open by its module attribute, or write under the tmp_path fixture")
    guard.check_write(label, [(path, None)], True, False)


def _opener_possible(frame) -> bool:
    """True unless the call `frame` is making provably passes no `opener`: a keyword named
    `opener`, four or more positional arguments (`io.FileIO`'s fourth is the opener) and a call
    whose arguments cannot be told (`f(*a, **k)`) all count as one."""
    shape = _call_shape(frame)
    return shape is None or "opener" in shape[1] or shape[0] >= 4


_UNRESOLVABLE_FD = object()


def _audit_paths(pick, follows, sources=None):
    """A judge for an audit event: `pick` takes the event's arguments to (path or descriptor,
    dir_fd) pairs, and `follows` is as for `_Guard.check_write` (None: the event does not
    say whether the call follows a final symlink). `sources` picks the arguments that must be
    in the accepted set without being judged by their effective path."""
    def judge(guard: _Guard, event: str, args: tuple, caller) -> None:
        guard.check_write(event, pick(args), follows, follows is not False,
                          sources(args) if sources else ())
    return judge


def _at(*pairs):
    """Pick (path index, dir_fd index or None) pairs out of an audit event's arguments."""
    return lambda args: [(args[p], None if d is None else args[d]) for p, d in pairs]


def _is_coverage_data(raw: str) -> bool:
    """coverage.py's own data file: the file `COVERAGE_FILE` names, or one of the per-process files
    next to it (`<name>.<host>.<pid>.<suffix>`). A run with per-test contexts (`--cov-context=test`,
    the mutation test map) switches context from inside every test, which connects the database there;
    that write belongs to the measuring tool, not to the test, so it is not the test's to answer for.
    Any other path beside it is still judged."""
    named = os.environ.get("COVERAGE_FILE")
    if not named:
        return False
    base = os.path.realpath(named)
    real = os.path.realpath(raw)
    return real == base or (real.startswith(base + ".") and os.sep not in real[len(base):])


def _audit_sqlite(guard: _Guard, event: str, args: tuple, caller) -> None:
    """`sqlite3.connect` creates its database file: judged like an open for writing. An
    in-memory database touches no file, and a `file:` URI is judged by its path."""
    database = args[0]
    guard.require_provable("sqlite3.connect", database, None, False)
    raw = os.fsdecode(os.fspath(database))
    if raw.startswith("file:"):
        raw, _, query = raw[len("file:"):].partition("?")
        if "mode=memory" in query or "mode=ro" in query:
            return
        raw = raw[len("//localhost"):] if raw.startswith("//localhost/") else raw
        raw = raw[2:] if raw.startswith("///") else raw
    if raw in ("", ":memory:"):
        return
    if _is_coverage_data(raw):
        return
    guard.check_write("sqlite3.connect", [(raw, None)], True, False)


_AUDITED_WRITES = {
    "open": _audit_open,
    "sqlite3.connect": _audit_sqlite,
    "os.mkdir": _audit_paths(_at((0, 2)), False),
    "os.rmdir": _audit_paths(_at((0, 1)), False),
    "os.remove": _audit_paths(_at((0, 1)), False),
    "os.rename": _audit_paths(_at((0, 2), (1, 3)), False),
    "os.symlink": _audit_paths(_at((1, 2)), False, _at((0, None))),
    "os.link": _audit_paths(_at((1, 3)), False, _at((0, 2))),
    "os.chmod": _audit_paths(_at((0, 2)), None),
    "os.chown": _audit_paths(_at((0, 3)), None),
    "os.utime": _audit_paths(_at((0, 3)), None),
    "os.chflags": _audit_paths(_at((0, None)), None),
    "os.truncate": _audit_paths(_at((0, None)), True),
    "os.setxattr": _audit_paths(_at((0, None)), None),
    "os.removexattr": _audit_paths(_at((0, None)), None),
}


def _two_paths(src_fd: str, dst_fd: str):
    """Both paths of a rename: (src, dst), each with its own directory descriptor."""
    def pairs(args, kwargs):
        src = args[0] if args else kwargs.get("src")
        dst = args[1] if len(args) > 1 else kwargs.get("dst")
        return [(src, kwargs.get(src_fd)), (dst, kwargs.get(dst_fd))]
    return pairs


def _destination(dir_fd: str):
    """The new name of a `symlink` or `link` (second argument), with its descriptor."""
    def pairs(args, kwargs):
        return [(args[1] if len(args) > 1 else kwargs.get("dst"), kwargs.get(dir_fd))]
    return pairs


def _source(dir_fd: str | None):
    """The source of a `symlink` or `link` (first argument), with its descriptor (a `symlink`'s
    source is the text the link holds, so it has none)."""
    def pairs(args, kwargs):
        return [(args[0] if args else kwargs.get("src"), kwargs.get(dir_fd) if dir_fd else None)]
    return pairs


def _plain(value) -> bool:
    """True for an exact `str`, `int` or `bool`: a flags or `follow_symlinks` value the
    boundary can read without running anything of the test's own (a mode must be an exact `str`)."""
    return _type_is(value, (str, int, bool))


def _open_writes(args, kwargs) -> bool:
    """True when an `open` call is judged here: a write mode. A mode that is not an exact `str`
    is judged as a write (and refused), and so is an `opener` on a write-mode open, which
    decides the real open itself and cannot be proved."""
    mode = args[1] if len(args) > 1 else kwargs.get("mode", "r")
    if type(mode) is not str:
        raise _current().refuse("open", f"a {type(mode).__qualname__} mode")
    if not any(c in mode for c in "wax+"):
        return False
    opener = args[7] if len(args) > 7 else kwargs.get("opener")
    if opener is not None and not _is_tempfile_opener(opener):
        raise _current().refuse("open", "an opener")
    return True


def _is_tempfile_opener(opener) -> bool:
    """The one opener that is legal: the plain function `tempfile.TemporaryFile` defines for its
    `O_TMPFILE` open (pytest's capture makes one). Its path is judged as for any write."""
    return type(opener) is types.FunctionType and opener.__code__.co_filename == tempfile.__file__


def _open_target(args, kwargs):
    target = args[0] if args else kwargs.get("file")
    return [(target, None)]  # a path, or a descriptor


def _os_open_writes(args, kwargs) -> bool:
    flags = args[1] if len(args) > 1 else kwargs.get("flags", 0)
    if not _plain(flags):
        raise _current().refuse("os.open", f"a {type(flags).__qualname__} flags")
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


_install_write_guards()
