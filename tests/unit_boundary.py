"""The unit boundary, enforced at runtime (PRD A.3).

A test under tests/unit/ stays inside its own process and its own temp dir. While its body
runs, this plugin makes each of these five things fail the test with a message that names
it:

* a subprocess (`subprocess.Popen` and so `run`/`check_output`, `os.system`, `os.posix_spawn`,
  `os.fork`),
* a socket (a `socket.socket` that is not the wrapper of an existing descriptor, so
  `socket.socketpair()` and asyncio's own self-pipe stay legal),
* a sleep (`time.sleep`, however the name was imported, and a nonzero `asyncio.sleep`, which
  is caught where it arms the event loop's timer; `asyncio.sleep(0)`, a bare yield to the
  loop, and a loop with its own clock stay legal),
* a read of the wall clock (`time.time`, `time.time_ns`, `datetime.now`, `utcnow`, `today`,
  `date.today`), and
* a write outside the temp dir (an `open` for writing, `os.open` with a write flag, `mkdir`,
  `remove`, `unlink`, `rmdir`, `rename`, `replace`, `symlink`, `link`, `truncate`, `chmod`,
  `chown`, `utime`, `setxattr`, `removexattr`, `mkfifo`, `mknod`, `lchown`, `ftruncate`,
  `fchmod`, `fchown` on a path outside the session's pytest temp dir; `tempfile` is pointed
  at that dir while the body runs). The path checked is the effective one: a relative path
  given with a `dir_fd` is resolved against that descriptor's directory, and `dir_fd=None`
  changes nothing. A call that acts on a directory entry (`unlink`, `rename`, `mkdir`, any
  call given `follow_symlinks=False`, ...) is judged by the entry, not by a symlink's target,
  and a descriptor given in place of a path (`os.utime(fd)`, `os.fchmod(fd)`, ...) is judged
  by the file it names.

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
        if args:
            return args[0]
        for key in ("path", "file", "fd", "src"):
            if key in kwargs:
                return kwargs[key]
        return None

    @staticmethod
    def _fd_directory(fd) -> str | None:
        """The directory a `dir_fd` descriptor names, or None when it cannot be told."""
        try:
            return os.path.realpath(os.readlink(f"/proc/self/fd/{int(fd)}"))
        except (OSError, ValueError, TypeError):
            return None

    @staticmethod
    def _fd_file(fd) -> str | None:
        """The path of the file an open descriptor names, or None when it names no file in a
        directory tree: a pipe, a socket or an anonymous inode (`/proc` shows no absolute
        path), a file already unlinked (no tree holds it), or a descriptor that is not open (the
        call fails on its own)."""
        try:
            link = os.readlink(f"/proc/self/fd/{int(fd)}")
            info = os.fstat(int(fd))
        except (OSError, ValueError, TypeError):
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
        """The effective real path a write touches, or None when there is nothing to check."""
        if self.allowed_root is None or target is None or isinstance(target, bool):
            return None
        if isinstance(target, int):
            if not fds:
                return None
            found = self._fd_file(target)
            return None if found is None else os.path.realpath(found)
        try:
            raw = os.fspath(target)
        except TypeError:
            return None
        if isinstance(raw, bytes):
            raw = os.fsdecode(raw)
        if dir_fd is not None and not os.path.isabs(raw):
            base = self._fd_directory(dir_fd)
            if base is None:
                return "<unresolvable dir_fd>"  # a descriptor that cannot be resolved cannot be shown to be inside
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

    def _guard_write(self, owner, name: str, label: str, writes=lambda a, k: True, targets=None,
                     follows=False, fds=False) -> None:
        """Refuse a write whose effective target is outside the temp dir. `targets` returns
        (path, dir_fd) pairs, the default being the first argument and `dir_fd=`. `follows`
        says the call follows a final symlink unless given `follow_symlinks=False`; `fds`
        says it accepts an open descriptor in place of the path."""
        original = getattr(owner, name)
        guard = self

        def checked(*args, **kwargs):
            if guard.mine() and writes(args, kwargs):
                follow = follows and kwargs.get("follow_symlinks", True)
                pairs = targets(args, kwargs) if targets else [(guard._path_of(args, kwargs), kwargs.get("dir_fd"))]
                for target, dir_fd in pairs:
                    real = guard._effective(target, dir_fd, follow, fds)
                    if real is None or guard._inside(real):
                        continue
                    if isinstance(target, int):
                        what = f"the test wrote through descriptor {target} ({real!r}) with {label}"
                    else:
                        via = f" (relative to dir_fd={dir_fd!r})" if dir_fd is not None else ""
                        entry = "" if follow else " (the directory entry itself)"
                        what = f"the test wrote {os.fsdecode(os.fspath(target))!r}{via}{entry} through {label}"
                    raise guard.breach("write outside the temp dir", what, "write under the tmp_path fixture")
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
            # `open(fd, "w")` wraps a descriptor already open: it creates and changes nothing,
            # and a write needs a descriptor opened for writing, whose own open was checked.
            self._guard_write(target, name, name, writes=_open_writes, follows=True)
        self._guard_write(os, "open", "os.open", writes=_os_open_writes, follows=True)
        # Calls that act on the directory entry they name, never on a symlink's target.
        for name in ("mkdir", "remove", "unlink", "rmdir", "mkfifo", "mknod", "lchown", "lchmod",
                     "lchflags"):
            if hasattr(os, name):
                self._guard_write(os, name, f"os.{name}")
        # Calls that follow a final symlink (unless follow_symlinks=False) and accept a descriptor.
        for name in ("truncate", "chmod", "chown", "utime", "chflags", "setxattr", "removexattr"):
            if hasattr(os, name):
                self._guard_write(os, name, f"os.{name}", follows=True, fds=True)
        # Calls that take only a descriptor.
        for name in ("ftruncate", "fchmod", "fchown"):
            if hasattr(os, name):
                self._guard_write(os, name, f"os.{name}", follows=True, fds=True)
        for name in ("rename", "replace"):
            self._guard_write(os, name, f"os.{name}", targets=_two_paths("src_dir_fd", "dst_dir_fd"))
        self._guard_write(os, "symlink", "os.symlink", targets=_destination("dir_fd"))
        self._guard_write(os, "link", "os.link", targets=_destination("dst_dir_fd"))
        self._install_async_sleep()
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

    def _install_async_sleep(self) -> None:
        """Refuse a real, nonzero `asyncio.sleep`, however the name was imported.

        `asyncio.sleep(d)` arms the loop's timer with `loop.call_later(d, ...)` from the
        `sleep` coroutine, so that is where it is caught. `sleep(0)` never reaches the timer
        (a bare yield to the loop), a loop with its own clock is a fake clock and is let
        through, and a sleep awaited by the standard library (outside asyncio's own task
        machinery), an installed package or the clock adapter is not the test's, as for
        `time.sleep`.
        """
        original = asyncio.base_events.BaseEventLoop.call_later
        sleep_code = asyncio.tasks.sleep.__code__
        real_time = asyncio.base_events.BaseEventLoop.time
        guard = self

        def call_later(loop, delay, callback, *args, **kwargs):
            if guard.mine() and type(loop).time is real_time and delay and delay > 0:
                caller = sys._getframe(1)
                if caller.f_code is sleep_code:
                    origin = caller.f_back
                    # A sleep wrapped in a task (`gather`, `wait_for`, `create_task`) has no
                    # awaiting frame: the loop itself is its caller, and the test spawned it.
                    if origin is None or _is_asyncio_internal(origin.f_code.co_filename) or (
                            not _caller_is_exempt(origin.f_code.co_filename)):
                        raise guard.breach(
                            "sleep", f"the test slept on the real clock (asyncio.sleep({delay!r}))",
                            "drive a fake clock or yield with asyncio.sleep(0)")
            return original(loop, delay, callback, *args, **kwargs)

        self._patch(asyncio.base_events.BaseEventLoop, "call_later", call_later)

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
