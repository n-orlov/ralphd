"""`privsep.root_for_write` is a process-wide uid switch (H.1, cured by H.2).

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
timing. H.2 serialises the windows (a process-wide re-entrant lock plus a depth
counter): the two interleaving tests below passed as strict xfails while the
race existed and now pass outright, and the stress and nesting tests that
follow fail with the lock or the depth counter reverted.

The fake layer holds the whole real/effective/saved triple and the REAL
`privsep.separated()` reads it: while one window is open that check answers
False, so a window that consulted it before taking the lock would run its body
unraised -- the second-writer test below fails on exactly that ordering.
"""

from __future__ import annotations

import os
import sys
import threading
from types import SimpleNamespace

import pytest

from ralphd.engine import privsep

AGENT_UID = 1000
# Bounds a join; never reached on a healthy run.
_BOUND = 2.0


def _yield_until(predicate, spins: int = 20000) -> bool:
    """Let other threads run (`os.sched_yield()` gives up the CPU, it never sleeps)
    until `predicate()` holds or the spin budget is spent. A serialised
    window makes some sequencings impossible, so the budget, not an event,
    ends the wait on a healthy build -- in a few milliseconds."""
    for _ in range(spins):
        if predicate():
            return True
        os.sched_yield()
    return predicate()


class FakePrivilegeLayer:
    """The process's real/effective/saved uid triple, held once for all
    threads -- exactly the shape `separate_engine_identity()` leaves a
    separated engine in (real and saved root, effective the agent's)."""

    def __init__(self) -> None:
        self.ruid, self.euid, self.suid = 0, AGENT_UID, 0
        self.calls: list[tuple[int, int, int]] = []
        self.raises = 0

    def getresuid(self) -> tuple[int, int, int]:
        return self.ruid, self.euid, self.suid

    def setresuid(self, ruid: int, euid: int, suid: int) -> None:
        self.calls.append((ruid, euid, suid))
        os.sched_yield()  # a scheduling point on every uid change
        if ruid != -1:
            self.ruid = ruid
        if suid != -1:
            self.suid = suid
        if euid != -1:
            self.euid = euid
        if euid == 0:
            self.raises += 1  # counted once the raise has taken effect


@pytest.fixture
def layer(monkeypatch) -> FakePrivilegeLayer:
    """Fake process credentials under the REAL `privsep.separated()`: it
    reads them through `os.getresuid()`, so while any window is open it
    answers False exactly as it does on a live engine. Only the account
    lookup is pinned (no `agent` account need exist on the test host)."""
    fake = FakePrivilegeLayer()
    monkeypatch.setattr(privsep, "agent_identity",
                        lambda: SimpleNamespace(uid=AGENT_UID, gid=AGENT_UID))
    monkeypatch.setattr(privsep.os, "getresuid", fake.getresuid)
    monkeypatch.setattr(privsep.os, "setresuid", fake.setresuid)
    assert privsep.separated() is True  # the resting shape is separated
    return fake


@pytest.fixture
def fast_switching():
    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    yield
    sys.setswitchinterval(old)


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


def test_a_thread_in_its_window_keeps_root_when_another_thread_restores(
        layer, fast_switching):
    a_in, b_started, a_restored = (threading.Event() for _ in range(3))
    seen: dict[str, int] = {}
    errors: list[BaseException] = []

    def thread_a() -> None:
        try:
            with privsep.root_for_write():
                a_in.set()
                b_started.wait(_BOUND)
                # Give B every chance to raise while A's window is open: it
                # can only do so if windows are not serialised.
                _yield_until(lambda: layer.raises >= 2, spins=200000)
            a_restored.set()  # A's window has closed and restored the uid
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    def thread_b() -> None:
        try:
            a_in.wait(_BOUND)
            b_started.set()
            with privsep.root_for_write() as elevated:
                seen["b_elevated"] = elevated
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
    assert seen["b_elevated"] is True
    assert seen["b_inside_window"] == 0


def test_an_outer_window_keeps_root_after_a_nested_window_exits(layer):
    with privsep.root_for_write() as outer:
        with privsep.root_for_write() as inner:
            assert (outer, inner) == (True, True)
            assert layer.euid == 0
        assert layer.euid == 0
    assert layer.euid == AGENT_UID


def test_a_second_writer_waits_for_the_first_restore_and_stays_root(layer):
    """H.2 under the real separation check: while thread A holds the raise,
    `separated()` reads euid 0 and answers False, so a writer that consulted
    it before taking the lock would skip the wait and run unraised. Thread B
    must instead block until A's window has closed, report `elevated=True`,
    and read root at its entry and at its last line -- not the agent uid A's
    restore left behind."""
    a_in, b_calling = threading.Event(), threading.Event()
    order: list[str] = []
    seen: dict[str, object] = {}
    errors: list[BaseException] = []

    def thread_a() -> None:
        try:
            with privsep.root_for_write() as elevated:
                seen["a_elevated"] = elevated
                a_in.set()
                b_calling.wait(_BOUND)
                # B is now calling root_for_write(); give it every chance to
                # get in while A's window is open.
                _yield_until(lambda: "b_enter" in order, spins=200000)
                order.append("a_exit")
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    def thread_b() -> None:
        try:
            a_in.wait(_BOUND)
            b_calling.set()
            with privsep.root_for_write() as elevated:
                order.append("b_enter")
                seen["b_elevated"] = elevated
                seen["b_at_entry"] = layer.euid
                # Let A finish (or not) before B's last checkpoint.
                _yield_until(lambda: "a_exit" in order, spins=200000)
                seen["b_at_exit"] = layer.euid
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=thread_a),
               threading.Thread(target=thread_b)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(_BOUND * 3)
    assert not errors
    assert not any(t.is_alive() for t in threads)
    assert seen["a_elevated"] is True
    assert order == ["a_exit", "b_enter"]  # B waited for A's window to close
    assert seen["b_elevated"] is True
    assert (seen["b_at_entry"], seen["b_at_exit"]) == (0, 0)
    assert layer.euid == AGENT_UID
    assert layer.raises == 2  # each window raised once, one after the other


def test_concurrent_windows_on_many_threads_never_see_a_dropped_uid(layer):
    """H.2: eight real threads open and close raised windows back to back;
    inside every window the uid is root at every checkpoint, whatever the
    other threads do. With the lock reverted, one thread's restore lands
    inside another's window and the checkpoint reads the agent uid."""
    threads_n, windows_n = 8, 150
    old_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    start = threading.Barrier(threads_n)
    dropped: list[tuple[int, int]] = []
    errors: list[BaseException] = []

    def worker(ident: int) -> None:
        try:
            start.wait(_BOUND)
            for n in range(windows_n):
                with privsep.root_for_write() as elevated:
                    assert elevated is True
                    for _ in range(3):
                        if layer.euid != 0:
                            dropped.append((ident, n))
                        os.sched_yield()
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,))
               for i in range(threads_n)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(_BOUND * 10)
    finally:
        sys.setswitchinterval(old_interval)
    assert not errors
    assert not any(t.is_alive() for t in threads)
    assert dropped == []
    assert layer.euid == AGENT_UID
    assert layer.raises == threads_n * windows_n  # one raise per window


def test_a_nested_raise_restores_only_at_the_outermost_exit(layer):
    """H.2: three levels deep on one thread; the agent uid comes back
    exactly once, at the outermost exit, and each inner exit leaves root."""
    with privsep.root_for_write() as one:
        with privsep.root_for_write() as two:
            with privsep.root_for_write() as three:
                assert (one, two, three) == (True, True, True)
                assert layer.euid == 0
            assert layer.euid == 0
        assert layer.euid == 0
    assert layer.euid == AGENT_UID
    assert layer.calls == [(0, 0, 0), (0, AGENT_UID, 0)]


def test_an_exception_inside_a_nested_window_still_restores_at_the_outer(layer):
    with pytest.raises(RuntimeError):
        with privsep.root_for_write():
            with privsep.root_for_write():
                raise RuntimeError("boom")
    assert layer.euid == AGENT_UID
    with privsep.root_for_write():  # the depth counter is back to zero
        assert layer.euid == 0
    assert layer.euid == AGENT_UID
