"""`privsep.root_for_write` is a process-wide uid switch with no lock (H.1).

The engine's effective uid is a property of the whole process: glibc's
`setresuid` broadcasts the change to every thread. `root_for_write()` raises
the uid to root on entry and drops it back to the agent's on exit, with
neither a lock nor a depth counter. Two windows that overlap -- two threads
(the engine runs record writes in `asyncio.to_thread`), or one window nested
inside another -- therefore let the first restore drop the uid out from under
the window that is still open, and the write inside it runs as the agent uid
and meets `PermissionError` on a root-owned record.

No root, no container and no real sleep is needed to show it: the fake
privilege layer below holds the process uid in one variable, exactly as the
kernel/glibc pair does, and the threads are sequenced by events rather than
timing. The two interleaving tests are `xfail(strict=True)`: they pass while
the race exists and fail the moment `root_for_write` stops dropping a uid
inside another window, which is the signal to remove the marker.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from ralphd.engine import privsep

AGENT_UID = 1000
# Bounds a wait only on a path where the race is gone (a serialised window
# makes the sequencing below impossible); never reached while it exists.
_BOUND = 2.0


class FakePrivilegeLayer:
    """The process's effective uid, held once for all threads."""

    def __init__(self) -> None:
        self.euid = AGENT_UID
        self.calls: list[tuple[int, int, int]] = []

    def setresuid(self, ruid: int, euid: int, suid: int) -> None:
        self.calls.append((ruid, euid, suid))
        self.euid = euid


@pytest.fixture
def layer(monkeypatch) -> FakePrivilegeLayer:
    fake = FakePrivilegeLayer()
    monkeypatch.setattr(privsep, "separated", lambda: True)
    monkeypatch.setattr(privsep, "agent_identity",
                        lambda: SimpleNamespace(uid=AGENT_UID, gid=AGENT_UID))
    monkeypatch.setattr(privsep.os, "setresuid", fake.setresuid)
    return fake


def test_a_single_window_is_root_inside_and_agent_after(layer):
    with privsep.root_for_write() as elevated:
        assert elevated is True
        assert layer.euid == 0
    assert layer.euid == AGENT_UID


def test_sequential_windows_each_see_root(layer):
    for _ in range(2):
        with privsep.root_for_write():
            assert layer.euid == 0
        assert layer.euid == AGENT_UID


@pytest.mark.xfail(strict=True, reason="H.1: the restore of one thread's "
                   "window drops the uid another thread's window still needs")
def test_a_thread_in_its_window_keeps_root_when_another_thread_restores(layer):
    a_in, b_in, a_restored = (threading.Event() for _ in range(3))
    seen: dict[str, int] = {}
    errors: list[BaseException] = []

    def thread_a() -> None:
        try:
            with privsep.root_for_write():
                a_in.set()
                b_in.wait(_BOUND)
            a_restored.set()  # A's window has closed and restored the uid
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    def thread_b() -> None:
        try:
            a_in.wait(_BOUND)
            with privsep.root_for_write():
                b_in.set()
                a_restored.wait(_BOUND)
                seen["b_inside_window"] = layer.euid
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=thread_a),
               threading.Thread(target=thread_b)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(_BOUND * 3)
    assert not errors
    assert "b_inside_window" in seen
    # B is still inside its raised window: it must still be root.
    assert seen["b_inside_window"] == 0


@pytest.mark.xfail(strict=True, reason="H.1: a nested window's exit restores "
                   "the agent uid before the outer window has finished")
def test_an_outer_window_keeps_root_after_a_nested_window_exits(layer):
    with privsep.root_for_write():
        with privsep.root_for_write():
            assert layer.euid == 0
        assert layer.euid == 0
    assert layer.euid == AGENT_UID
