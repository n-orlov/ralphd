"""Run-dir and workdir locks (S3): kernel ``flock`` plus an identity record next to it.

The lock is the ``flock`` on the file, never the file's existence: the kernel drops it when the
holder dies, so a SIGKILLed engine leaves the file behind (``stale``) but no lock, and the next
engine acquires cleanly. A lock held by a *live* process fails ``try_lock`` and is never taken.
The JSON inside the file says who holds it ({pid, start_ticks, run_id, epoch, run_dir}); it is
informational and checked against /proc before anyone acts on it (``holder_is_engine``): a
recycled pid has a different start time, so it is never mistaken for the old engine.
"""
from __future__ import annotations

import fcntl
import json
import os
import signal
import time


def proc_start_ticks(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return int(fh.read().rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def pid_alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] not in ("Z", "X")
    except (OSError, IndexError):
        return False


def try_lock(path: str, info: dict | None = None) -> int | None:
    """Take an exclusive non-blocking flock; return the open fd (keep it open) or None if held."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    if info is not None:
        doc = {"pid": os.getpid(), "start_ticks": proc_start_ticks(os.getpid()), **info}
        os.ftruncate(fd, 0)
        os.pwrite(fd, json.dumps(doc).encode(), 0)
        os.fsync(fd)
    return fd


def is_locked(path: str) -> bool:
    """True iff some live process holds the lock right now (probe, never keeps it)."""
    if not os.path.exists(path):
        return False
    fd = try_lock(path)
    if fd is None:
        return True
    os.close(fd)
    return False


def read_holder(path: str) -> dict | None:
    try:
        with open(path) as fh:
            doc = json.load(fh)
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError):
        return None


def holder_is_engine(doc: dict | None, run_dir: str) -> bool:
    """The recorded holder is, per /proc, a live fake engine of THIS run dir (same start time)."""
    if not doc or not isinstance(doc.get("pid"), int):
        return False
    pid = doc["pid"]
    if proc_start_ticks(pid) != doc.get("start_ticks") or not pid_alive(pid):
        return False
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            argv = fh.read().split(b"\0")
    except OSError:
        return False
    return b"l2control.fake_engine" in argv and os.path.abspath(run_dir).encode() in argv


def terminate_pid(pid: int, grace: float = 0.5) -> bool:
    """SIGTERM then SIGKILL one PID (by identity); True once it is gone."""
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5.0)):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return True
        end = time.time() + wait
        while time.time() < end:
            if not pid_alive(pid):
                return True
            time.sleep(0.01)
    return not pid_alive(pid)
