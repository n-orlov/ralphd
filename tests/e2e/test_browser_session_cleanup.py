"""The hub browser fixtures' playwright-cli session leaves no daemon or Chrome behind (steer 003).

`playwright-cli` keeps its session registry per `$HOME`. The hub preview modules open one module-scoped
session, but the suite's hermetic fixture gives every test its own `$HOME`, so a command issued under a
later test's HOME answered "is not open", `Pw._run` reopened, and every test left one more daemon (with
its Chrome tree) behind that the final `close` -- issued from yet another HOME -- never reached.
The `Pw` wrapper pins the HOME its session was opened under, so every command and the close reach the
one daemon.
"""
from __future__ import annotations

import os
import signal
import time
from pathlib import Path

import pytest

from tests.e2e.test_browser_hub import Pw, _skip_reason
from tests.event_wait import scaled

pytestmark = [pytest.mark.browser, pytest.mark.skipif(_skip_reason() is not None, reason=_skip_reason() or "")]


def _snapshot() -> dict[int, tuple[int, str]]:
    """pid -> (ppid, command line) of every process in /proc."""
    procs: dict[int, tuple[int, str]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
            args = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue
        procs[int(entry.name)] = (int(stat.rsplit(")", 1)[1].split()[1]), args)
    return procs


def _tree(procs: dict[int, tuple[int, str]], roots: set[int]) -> set[int]:
    tree = set(roots)
    grew = True
    while grew:
        grew = False
        for pid, (ppid, _) in procs.items():
            if ppid in tree and pid not in tree:
                tree.add(pid)
                grew = True
    return tree


def _alive(pid: int) -> bool:
    try:
        return "Z" not in Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False


def test_a_session_driven_under_two_homes_leaves_no_process_after_close(tmp_path, monkeypatch):
    name = f"hub-cleanup-{os.getpid()}-{time.time_ns()}"
    homes = []
    for label in ("first", "second", "third"):
        home = tmp_path / label / "home"
        home.mkdir(parents=True)
        homes.append(home)
    seen: set[int] = set()
    session = None
    try:
        # What the fixtures do: the module fixture opens, each test then runs under its own hermetic HOME.
        monkeypatch.setenv("HOME", str(homes[0]))
        session = Pw(name)
        session.open("about:blank")
        for home in homes[1:]:
            monkeypatch.setenv("HOME", str(home))
            assert session.eval_js("1 + 1") == "2"
        snap = _snapshot()
        seen = _tree(snap, {pid for pid, (_, args) in snap.items()
                            if name in args and "cliDaemon" in args})
        assert seen, "no daemon named the session while it was open"
        monkeypatch.setenv("HOME", str(tmp_path / "teardown-home"))
        session.close()
        deadline = time.time() + scaled(20)
        while time.time() < deadline and any(_alive(pid) for pid in seen):
            time.sleep(0.2)
        left = sorted(pid for pid in seen if _alive(pid))
        named = sorted(pid for pid, (_, args) in _snapshot().items() if name in args)
        assert not left and not named, (f"{len(left)} of the session's {len(seen)} processes survive its close, "
                                        f"{len(named)} still name it (daemon pids {named})")
    finally:
        # Exact pids read from one /proc snapshot, never a signal by pattern: a failing run must not
        # leave the leak behind, whichever step failed.
        snap = _snapshot()
        seen |= _tree(snap, {pid for pid, (_, args) in snap.items() if name in args and "cliDaemon" in args})
        for pid in sorted(seen):
            if _alive(pid):
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
