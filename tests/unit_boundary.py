"""The unit boundary, enforced at runtime (PRD A.3).

A test under tests/unit/ stays inside its own process and its own temp dir. While its body
runs, this plugin makes each of these five things fail the test with a message that names
it:

* a subprocess (`subprocess.Popen` and so `run`/`check_output`, `os.system`, `os.posix_spawn`,
  `os.fork`),
* a socket (a `socket.socket` that is not the wrapper of an existing descriptor, so
  `socket.socketpair()` and asyncio's own self-pipe stay legal),
* a sleep (`time.sleep`, however the name was imported, and a nonzero `asyncio.sleep`, which
  is caught where the `sleep` coroutine starts, however the loop schedules its timer; `asyncio.sleep(0)`, a bare yield to the
  loop, and a loop whose clock does not move with real time, a fake clock, stay legal),
* a read of the wall clock (`time.time`, `time.time_ns`, `datetime.now`, `utcnow`, `today`,
  `date.today`), and
* a write outside the temp dir (an `open` for writing, `os.open` with a write flag, `mkdir`,
  `remove`, `unlink`, `rmdir`, `rename`, `replace`, `symlink`, `link`, `truncate`, `chmod`,
  `chown`, `utime`, `setxattr`, `removexattr`, `mkfifo`, `mknod`, `lchown`, `ftruncate`,
  `fchmod`, `fchown`, `sqlite3.connect` on a path outside the session's pytest temp dir;
  `tempfile` is pointed at that dir while the body runs). The path checked is the effective
  one: a relative path given with a `dir_fd` is resolved against that descriptor's directory,
  and `dir_fd=None` changes nothing. A call that acts on a directory entry (`unlink`,
  `rename`, `mkdir`, any call given `follow_symlinks=False`, ...) is judged by the entry, not
  by a symlink's target, and a descriptor given in place of a path (`os.utime(fd)`,
  `os.fchmod(fd)`, `open(fd, "w")`, an object with `__index__`, even one that also has `__fspath__`, ...) is
  judged by the file it names, with or without an `opener` (Python ignores one given with a descriptor). A write-mode
  `open` of a path with an `opener` is judged by the descriptor the opener returns. The write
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
import weakref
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


_ASYNCIO_DIR = os.path.dirname(os.path.realpath(asyncio.__file__)) + os.sep


def _is_asyncio_internal(filename: str) -> bool:
    return os.path.realpath(filename).startswith(_ASYNCIO_DIR)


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
        self._clocks: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()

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
            return os.path.realpath(os.readlink(f"/proc/self/fd/{operator.index(fd)}"))
        except (OSError, ValueError, TypeError):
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

        A descriptor is anything Python accepts as one: an int, a bool, or an object with
        `__index__` (what `os.fchmod` and a path argument that allows a descriptor take), judged
        as a descriptor even when it also has `__fspath__`, because that is what Python opens."""
        if self.allowed_root is None or target is None:
            return None
        fd = _descriptor(target) if fds else None
        if fd is not None:
            found = self._fd_file(fd)
            return None if found is None else os.path.realpath(found)
        if not isinstance(target, (str, bytes, os.PathLike)):
            return None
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

    def check_write(self, label: str, pairs, follows, fds: bool) -> None:
        """Raise a breach for the first (target, dir_fd) pair whose effective path is outside
        the temp dir. `follows` is True (the call follows a final symlink), False (it acts on
        the entry), or None (not known: judged both ways, so neither may be outside)."""
        for target, dir_fd in pairs:
            for follow in ((True, False) if follows is None else (follows,)):
                real = self._effective(target, dir_fd, follow, fds)
                if real is None or self._inside(real):
                    continue
                if fds and _descriptor(target) is not None:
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
        """A breach when `frame` is the start of a test-owned, real, nonzero `asyncio.sleep`.

        The check is made where the `sleep` coroutine starts (the profile hook's `call`
        event), not where the timer is armed, so it does not matter how the loop schedules
        the wait: `call_later`, `call_at`, an override that delegates, a wrapper around either.
        `sleep(0)` never waits (a bare yield to the loop), a loop whose clock does not move
        with real time is a fake clock and is let through (`_clock_is_real`), and a sleep
        awaited by the standard library (outside asyncio's own task machinery), an installed
        package or the clock adapter is not the test's, as for `time.sleep`."""
        delay = frame.f_locals.get("delay")
        try:
            positive = bool(delay) and delay > 0
        except TypeError:
            return None
        if not positive:
            return None
        loop = asyncio.events._get_running_loop()
        if loop is None or not self._clock_is_real(loop):
            return None
        origin = frame.f_back
        # A sleep wrapped in a task (`gather`, `wait_for`, `create_task`) has no awaiting
        # frame: the loop itself is its caller, and the test spawned it.
        if origin is not None and not _is_asyncio_internal(origin.f_code.co_filename) and (
                _caller_is_exempt(origin.f_code.co_filename)):
            return None
        return self.breach(
            "sleep", f"the test slept on the real clock (asyncio.sleep({delay!r}))",
            "drive a fake clock or yield with asyncio.sleep(0)")

    def _clock_is_real(self, loop) -> bool:
        """True when the loop's `time()` moves with real time, so a timer it arms waits for
        real: the stock clock, or any override that tracks the monotonic clock (an offset, a
        scale, a delegate). A fake clock stands still between its own advances, or moves by
        its own steps, and does not follow two real intervals of different lengths; the
        answer is measured once per loop by spinning (never sleeping) through those
        intervals."""
        clock = getattr(loop, "time", None)
        if getattr(clock, "__func__", None) is _STOCK_LOOP_TIME:
            return True
        known = self._clocks.get(loop)
        if known is None:
            known = self._clocks[loop] = any(_follows_real_time(clock) for _ in range(3))
        return known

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


_STOCK_LOOP_TIME = asyncio.base_events.BaseEventLoop.time
_SLEEP_CODE = asyncio.tasks.sleep.__code__
_UNRESOLVABLE = "<unresolvable dir_fd>"


def _spin(seconds: float) -> float:
    """Busy-wait (never sleep) for `seconds` of monotonic time, returning the time spent."""
    start = time.monotonic()
    while (spent := time.monotonic() - start) < seconds:
        pass
    return spent


def _follows_real_time(clock) -> bool:
    """One measurement: does `clock()` advance in proportion to real time over two real
    intervals of different lengths (0.5 ms, then 2 ms)? A stopped clock does not advance, and
    a clock that steps by a fixed amount per read advances the same over both."""
    try:
        before = clock()
        short = _spin(0.0005)
        middle = clock()
        long = _spin(0.002)
        after = clock()
        first, second = float(middle - before), float(after - middle)
    except (TypeError, ValueError, ArithmeticError):
        return False
    if first <= 0 or second <= 0:
        return False
    ratio = (second / long) / (first / short)
    return 0.6 <= ratio <= 1.67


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
                   rewrite=None):
    """A permanent wrapper of one write function. `follows` says the call follows a final
    symlink unless given `follow_symlinks=False`; `fds` says it accepts a descriptor.
    `rewrite(guard, args, kwargs)` may return the arguments the original is called with."""
    @functools.wraps(original)
    def checked(*args, **kwargs):
        guard = _current()
        if guard is None:
            return original(*args, **kwargs)
        if writes(args, kwargs):
            follow = bool(follows and kwargs.get("follow_symlinks", True))
            guard.check_write(label, targets(args, kwargs), follow, fds)
        if rewrite is not None:
            args, kwargs = rewrite(guard, args, kwargs)
        # The audit event the original raises was judged here, with every argument.
        _TLS.pending = event
        try:
            return original(*args, **kwargs)
        finally:
            _TLS.pending = None

    setattr(checked, _WRAPPED, original)
    return checked


def _replace(owners, name: str, label: str, event: str | None, writes=lambda a, k: True,
             targets=None, follows: bool = False, fds: bool = False, rewrite=None) -> None:
    """Put one wrapper of `name` on each of `owners` (a module or a tuple of modules that hold
    the same function), so the name resolves to the same object wherever it is looked up and
    a function pickled by reference still round-trips."""
    owners = owners if isinstance(owners, tuple) else (owners,)
    current = getattr(owners[0], name, None)
    if current is None:
        return
    original = getattr(current, _WRAPPED, current)  # a re-import wraps the original, once
    wrapper = _write_wrapper(original, label, event, writes, targets or _first_and(), follows, fds, rewrite)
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
    # descriptor names is judged before any byte is written, with or without an `opener`
    # (Python ignores an opener given with a descriptor). For a path, an `opener` decides
    # the real open itself: its own calls are judged, and so is the descriptor it returns
    # (one opened earlier, a `dup`), before the file object takes it.
    _replace((builtins, io), "open", "open", "open", writes=_open_writes, targets=_open_target,
             follows=True, fds=True, rewrite=_judge_opener)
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
    _replace(os, "symlink", "os.symlink", "os.symlink", targets=_destination("dir_fd"))
    _replace(os, "link", "os.link", "os.link", targets=_destination("dst_dir_fd"))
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


def _call_keywords(frame) -> tuple[str, ...] | None:
    """The keyword names of the call `frame` is making, () for a positional call, or None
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
            return tuple(names) if isinstance(names, tuple) else None
        if instruction.opname == "CALL":  # 3.12: KW_NAMES precedes a call with keywords
            if before is not None and before.opname == "KW_NAMES":
                return tuple(before.argval)
            return ()
        return None
    return None


_INSTRUCTIONS: dict = {}


def _audit_open(guard: _Guard, event: str, args: tuple, caller) -> None:
    path, mode, flags = args
    if guard.allowed_root is None or not (isinstance(flags, int) and flags & _OPEN_WRITE_FLAGS):
        return
    if not isinstance(path, (str, bytes, os.PathLike)) or (mode is not None and _descriptor(path) is not None):
        # `FileIO(fd, "w")` wraps a descriptor already open: the file it names is judged, as
        # for `open(fd, "w")`, before a byte is written (also for an object with both
        # `__index__` and `__fspath__`, which FileIO takes as the descriptor).
        guard.check_write("open", [(path, None)], True, True)
        return
    raw = os.fsdecode(os.fspath(path))
    label = "open" if mode is not None else "os.open"
    dir_fd = None
    names = _call_keywords(caller)
    if mode is not None and names is not None and "opener" in names:
        # An opener the wrapper never saw (`io.FileIO`, a name bound before this module was
        # imported) decides the real open, and the descriptor it returns cannot be seen here.
        raise guard.breach(
            "write outside the temp dir",
            f"the test opened {raw!r} for writing through open with an opener the boundary cannot "
            "see (the function was not reached through builtins.open)",
            "call builtins.open with the opener, or write under the tmp_path fixture")
    if not os.path.isabs(raw) and mode is None and (names is None or "dir_fd" in names):
        dir_fd = _UNRESOLVABLE_FD
    if dir_fd is _UNRESOLVABLE_FD:
        raise guard.breach(
            "write outside the temp dir",
            f"the test wrote {raw!r} through {label} relative to a dir_fd the boundary cannot see "
            "(the function was not reached through os.open)",
            "call os.open by its module attribute, or write under the tmp_path fixture")
    guard.check_write(label, [(path, None)], True, False)


_UNRESOLVABLE_FD = object()


def _audit_paths(pick, follows):
    """A judge for an audit event: `pick` takes the event's arguments to (path or descriptor,
    dir_fd) pairs, and `follows` is as for `_Guard.check_write` (None: the event does not
    say whether the call follows a final symlink)."""
    def judge(guard: _Guard, event: str, args: tuple, caller) -> None:
        guard.check_write(event, pick(args), follows, follows is not False)
    return judge


def _at(*pairs):
    """Pick (path index, dir_fd index or None) pairs out of an audit event's arguments."""
    return lambda args: [(args[p], None if d is None else args[d]) for p, d in pairs]


def _audit_sqlite(guard: _Guard, event: str, args: tuple, caller) -> None:
    """`sqlite3.connect` creates its database file: judged like an open for writing. An
    in-memory database touches no file, and a `file:` URI is judged by its path."""
    database = args[0]
    if not isinstance(database, (str, bytes, os.PathLike)):
        return
    raw = os.fsdecode(os.fspath(database))
    if raw.startswith("file:"):
        raw, _, query = raw[len("file:"):].partition("?")
        if "mode=memory" in query or "mode=ro" in query:
            return
        raw = raw[len("//localhost"):] if raw.startswith("//localhost/") else raw
        raw = raw[2:] if raw.startswith("///") else raw
    if raw in ("", ":memory:"):
        return
    guard.check_write("sqlite3.connect", [(raw, None)], True, False)


_AUDITED_WRITES = {
    "open": _audit_open,
    "sqlite3.connect": _audit_sqlite,
    "os.mkdir": _audit_paths(_at((0, 2)), False),
    "os.rmdir": _audit_paths(_at((0, 1)), False),
    "os.remove": _audit_paths(_at((0, 1)), False),
    "os.rename": _audit_paths(_at((0, 2), (1, 3)), False),
    "os.symlink": _audit_paths(_at((1, 2)), False),
    "os.link": _audit_paths(_at((1, 3)), False),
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


def _open_writes(args, kwargs) -> bool:
    """True when an `open` call is judged here: a write mode, and no `opener` that makes the
    real open. Python calls an opener only for a path. Given a descriptor it ignores the
    opener and wraps the descriptor it was handed, so the descriptor is judged whatever
    `opener` says."""
    mode = args[1] if len(args) > 1 else kwargs.get("mode", "r")
    if not (isinstance(mode, str) and any(c in mode for c in "wax+")):
        return False
    target = args[0] if args else kwargs.get("file")
    if target is not None and _taken_as_descriptor(target):
        return True  # a descriptor: the opener is never called
    opener = args[7] if len(args) > 7 else kwargs.get("opener")
    return opener is None


def _judge_opener(guard: _Guard, args, kwargs):
    """The arguments of a write-mode `open` of a path with an `opener`, the opener replaced
    by one that judges the descriptor it returns before the file object wraps it. An outside
    descriptor is refused and left open: the file object never owned it."""
    mode = args[1] if len(args) > 1 else kwargs.get("mode", "r")
    opener = args[7] if len(args) > 7 else kwargs.get("opener")
    target = args[0] if args else kwargs.get("file")
    if opener is None or target is None or _taken_as_descriptor(target) or not (
            isinstance(mode, str) and any(c in mode for c in "wax+")):
        return args, kwargs

    def judged(path, flags):
        fd = opener(path, flags)
        guard.check_write("open", [(fd, None)], True, True)
        return fd

    if len(args) > 7:
        return args[:7] + (judged,) + args[8:], kwargs
    return args, {**kwargs, "opener": judged}


def _open_target(args, kwargs):
    target = args[0] if args else kwargs.get("file")
    return [] if target is None else [(target, None)]  # a path, or a descriptor (`_descriptor`)


_C_INT_MAX = 2**31 - 1


def _descriptor(target) -> int | None:
    """The descriptor number a call that accepts a descriptor takes `target` as, or None when
    it takes `target` as a path (or as nothing it can use).

    CPython asks `__index__` before `__fspath__`: `io.FileIO` (so `open`, `io.open`,
    `os.fdopen`) and a path argument that allows a descriptor (`os.chmod`, `os.truncate`,
    `os.fchmod`, ...) use the number `__index__` returns, so an object with both is the
    descriptor, never the path `__fspath__` names. An `__index__` that raises, or returns a
    number past a C int, sends `open` on to `__fspath__` (an `os` call fails instead), so it
    counts as a path here. A negative number makes the call fail and names no open file."""
    if isinstance(target, (str, bytes)) or not hasattr(type(target), "__index__"):
        return None
    try:
        fd = operator.index(target)
    except Exception:
        return None
    return fd if fd <= _C_INT_MAX else None


def _taken_as_descriptor(target) -> bool:
    """True when `open` takes `target` as a descriptor, so Python ignores any opener."""
    return _descriptor(target) is not None or not isinstance(target, (str, bytes, os.PathLike))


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


_install_write_guards()
