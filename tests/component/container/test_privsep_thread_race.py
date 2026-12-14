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

The single-thread transitions of the same hand-off (a single window, windows one after another, a nested
window that must leave root in place for its outer window, three levels deep restoring once at the
outermost exit, an exception inside a nested window, an engine with no boundary) are one stateful property
test, the last section of this module: the thread-interleaving cases above need real threads, which a
rule-based machine cannot sequence.
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
from types import SimpleNamespace
from unittest import mock

import pytest
from hypothesis import HealthCheck, Phase, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule, run_state_machine_as_test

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


# --- the uid hand-off as a stateful property test (E.5) -------------------------------------

# The engine's uid hand-off as a stateful property test (E.5).
#
# A separated engine rests at real and saved uid 0 with the effective uid of the agent
# (`privsep.separated()`). `privsep.root_for_write()` raises the effective uid to root for one
# write and hands it back to the agent when the outermost window closes. The hand-enumerated
# single-thread cases that used to pin one transition at a time (a single window, two windows one
# after another, a nested window that must leave root in place for its outer window, three levels
# deep restoring once at the outermost exit, an exception inside a nested window) are rules of one
# `RuleBasedStateMachine` here: Hypothesis chooses how deep windows nest, which exit carries an
# exception and when the engine has no boundary at all, and the model below is the specification
# each step is checked against. The thread-interleaving cases stay in `test_privsep_thread_race.py`:
# they need real threads, which a rule-based machine cannot sequence.
#
# The model: the windows open on the thread form a stack. While any is open (and the engine is
# separated) the effective uid is root and the saved and real uids are untouched; once the stack is
# empty the effective uid is the agent's again. Only the outermost window changes a uid, once on
# entry and once on exit, so the privilege layer sees exactly two `setresuid` calls per outermost
# window. An engine with no boundary (an unprivileged engine, or no agent account) yields `False`,
# changes no uid at any depth and still runs the body.
#
# The seed is pinned: every run derives its examples from the test's own source
# (`derandomize=True`, no example database), so a CI run replays what a laptop run saw. A
# counterexample that shrinks out of a rule is saved as an explicit `@example` on a property test
# or as a named case of `CHECKPOINTS`, never only as a database entry. The machine found no
# counterexample; `CHECKPOINTS` replays the checkpoints the replaced tests named.
#
# The plant tests prove the machine bites: a hand-off with one wrong transition planted in (an
# inner exit that restores the agent uid, an exit that restores nothing, a restore skipped when the
# body raises) makes it fail.

# One pinned configuration for every Hypothesis test of this module: `derandomize` fixes the seed
# (it is derived from the test's own source, the same on every host), `database=None` keeps a
# counterexample out of a per-host directory.
PINNED = settings(
    derandomize=True,
    database=None,
    deadline=None,
    max_examples=150,
    stateful_step_count=20,
    print_blob=True,
    suppress_health_check=[HealthCheck.too_slow],
)

UNPRIVILEGED = (AGENT_UID, AGENT_UID, AGENT_UID)


class UidHandoff(RuleBasedStateMachine):
    """Model: `open_windows` holds, innermost last, the flag each open window yielded."""

    def __init__(self):
        super().__init__()
        self.layer = FakePrivilegeLayer()
        self.patches = [
            mock.patch.object(privsep, "agent_identity", lambda: mock.Mock(uid=AGENT_UID, gid=AGENT_UID)),
            mock.patch.object(privsep.os, "getresuid", self.layer.getresuid),
            mock.patch.object(privsep.os, "setresuid", self.layer.setresuid),
        ]
        for patch in self.patches:
            patch.start()
        self.windows: list[tuple[contextlib.AbstractContextManager, bool]] = []
        self.separated = True
        self.outermost = 0  # windows that opened at depth 0 on a separated engine

    def teardown(self):
        while self.windows:
            self._close(None)
        for patch in reversed(self.patches):
            patch.stop()

    def _close(self, exc: BaseException | None):
        cm, _ = self.windows.pop()
        if exc is None:
            cm.__exit__(None, None, None)
        else:
            assert cm.__exit__(type(exc), exc, None) is False  # the exception is never swallowed

    @rule()
    def open_a_window(self):
        cm = privsep.root_for_write()
        elevated = cm.__enter__()
        if self.separated and not self.windows:
            self.outermost += 1
        self.windows.append((cm, elevated))

    @precondition(lambda self: self.windows)
    @rule()
    def close_the_innermost_window(self):
        self._close(None)

    @precondition(lambda self: self.windows)
    @rule()
    def close_the_innermost_window_on_an_exception(self):
        self._close(RuntimeError("boom"))

    @precondition(lambda self: not self.windows)
    @rule(separated=st.booleans())
    def the_engine_gains_or_loses_its_boundary(self, separated):
        self.separated = separated
        self.layer.ruid, self.layer.euid, self.layer.suid = (0, AGENT_UID, 0) if separated else UNPRIVILEGED

    @invariant()
    def the_effective_uid_is_root_exactly_while_a_window_is_open_on_a_separated_engine(self):
        if self.separated:
            assert self.layer.euid == (0 if self.windows else AGENT_UID), (len(self.windows), self.layer.getresuid())
            assert (self.layer.ruid, self.layer.suid) == (0, 0)
        else:
            assert self.layer.getresuid() == UNPRIVILEGED

    @invariant()
    def a_window_yields_true_exactly_when_the_engine_has_a_boundary(self):
        assert all(flag is self.separated for _, flag in self.windows)

    @invariant()
    def only_the_outermost_window_changes_a_uid(self):
        calls = self.layer.calls
        assert len(calls) == 2 * self.outermost - (1 if self.separated and self.windows else 0), calls
        assert calls[0::2] == [(0, 0, 0)] * len(calls[0::2])
        assert calls[1::2] == [(0, AGENT_UID, 0)] * len(calls[1::2])


def test_the_uid_hand_off_holds_for_every_generated_order_of_windows():
    run_state_machine_as_test(UidHandoff, settings=PINNED)


# --- the checkpoints the replaced tests named, each replayed against the same model ----------

OPEN, CLOSE, RAISE = "open", "close", "close-on-exception"

CHECKPOINTS = {
    "a single window is root inside and the agent after": [OPEN, CLOSE],
    "sequential windows each see root": [OPEN, CLOSE, OPEN, CLOSE],
    "an outer window keeps root after a nested window exits": [OPEN, OPEN, CLOSE, CLOSE],
    "a nested raise restores only at the outermost exit": [OPEN, OPEN, OPEN, CLOSE, CLOSE, CLOSE],
    "an exception inside a nested window still restores at the outer": [OPEN, OPEN, RAISE, RAISE, OPEN, CLOSE],
}


def _replay(name, steps, *, separated=True):
    """Replay one named checkpoint, checking every invariant after each step. Whatever goes wrong -- an
    invariant, a rule's own assertion, an exception out of the hand-off, the teardown -- is re-raised as an
    `AssertionError` that names the checkpoint, the step and the engine's boundary, so a failure reads
    `checkpoint '<name>' ...` before any detail of the machine."""
    where = f"checkpoint {name!r} on {'a separated engine' if separated else 'an engine with no boundary'}"
    machine = UidHandoff()
    at = "setup"
    try:
        try:
            if not separated:
                machine.the_engine_gains_or_loses_its_boundary(False)
            for n, step in enumerate(steps, 1):
                at = f"step {n} ({step})"
                {OPEN: machine.open_a_window, CLOSE: machine.close_the_innermost_window,
                 RAISE: machine.close_the_innermost_window_on_an_exception}[step]()
                machine.the_effective_uid_is_root_exactly_while_a_window_is_open_on_a_separated_engine()
                machine.a_window_yields_true_exactly_when_the_engine_has_a_boundary()
                machine.only_the_outermost_window_changes_a_uid()
            at = "teardown"
        finally:
            machine.teardown()
    except Exception as exc:
        raise AssertionError(f"{where}, {at}: {type(exc).__name__}: {exc}") from exc
    return machine


def _check_checkpoint(name, steps):
    """One checkpoint on a separated engine (every window pair a raise and a restore) and on one with no
    boundary (no uid changes at any depth); every assertion names the checkpoint."""
    machine = _replay(name, steps)
    assert machine.layer.euid == AGENT_UID, f"checkpoint {name!r}: the agent uid is not back after the last exit"
    assert machine.layer.calls == [(0, 0, 0), (0, AGENT_UID, 0)] * machine.outermost, \
        f"checkpoint {name!r}: not one raise and one restore per outermost window: {machine.layer.calls}"
    unbounded = _replay(name, steps, separated=False)
    assert unbounded.layer.calls == [] and unbounded.layer.getresuid() == UNPRIVILEGED, \
        f"checkpoint {name!r}: an engine with no boundary changed a uid: {unbounded.layer.calls}"


def test_every_checkpoint_keeps_the_hand_off_and_the_model_in_step():
    """Each named checkpoint is replayed on a separated engine and on one with no boundary; a failure names
    the checkpoint (the plant test below proves it does)."""
    for name, steps in CHECKPOINTS.items():
        _check_checkpoint(name, steps)


# --- plants: a wrong hand-off must fail the machine -----------------------------------------

def _hand_off(*, restore_on_inner_exit=False, restore_to=AGENT_UID, restore_on_exception=True):
    """A copy of `root_for_write` for a separated engine with one transition wrong."""
    depth = 0

    @contextlib.contextmanager
    def planted():
        nonlocal depth
        if depth == 0:
            privsep.os.setresuid(0, 0, 0)
        depth += 1
        try:
            yield True
        except BaseException:
            if not restore_on_exception:
                depth -= 1
                raise
            depth -= 1
            if depth == 0 or restore_on_inner_exit:
                privsep.os.setresuid(0, restore_to, 0)
            raise
        depth -= 1
        if depth == 0 or restore_on_inner_exit:
            privsep.os.setresuid(0, restore_to, 0)

    return planted


PLANTS = {
    "an inner exit restores the agent uid": {"restore_on_inner_exit": True},
    "the outermost exit restores root, not the agent": {"restore_to": 0},
    "an exception skips the restore": {"restore_on_exception": False},
}


def test_a_planted_wrong_hand_off_fails_the_machine():
    """Each plant fails the generated machine, and fails at least one named checkpoint with a message that
    begins with that checkpoint's name."""
    for plant, wrong in PLANTS.items():
        with mock.patch.object(privsep, "root_for_write", _hand_off(**wrong)):
            try:
                # No shrinking: a plant only has to be found. Hypothesis reports distinct failures as a group.
                run_state_machine_as_test(UidHandoff, settings=settings(PINNED, phases=[Phase.generate]))
            except (AssertionError, ExceptionGroup):
                pass
            else:
                pytest.fail(f"the machine did not find the planted wrong hand-off: {plant}")
        caught = []
        for name, steps in CHECKPOINTS.items():
            with mock.patch.object(privsep, "root_for_write", _hand_off(**wrong)):
                try:
                    _check_checkpoint(name, steps)
                except AssertionError as exc:
                    assert str(exc).startswith(f"checkpoint {name!r}"), (plant, name, str(exc))
                    caught.append(name)
        assert caught, f"no named checkpoint caught the planted wrong hand-off: {plant}"
