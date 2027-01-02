"""Stops over a launcher's restarts (PRD P.7.3, P.7.4, D.2).

The launcher runs in process on a real temporary run root (the `Node` of
test_dist_launcher_evidence.py) with a fake clock, and its engine is a real child process. An engine that
has not ended of its stop is one that ignores ``SIGTERM``, or one whose signals are recorded and not
delivered. The worker, where one takes part, is its real session, records and starts, with an authority
directory, and hands the launcher each request as the wire would.
"""

from __future__ import annotations

import errno
import functools
import itertools
import json
import os
import signal
import sys
from pathlib import Path

import pytest

from ralphd.dist.launcher.launcher import Launcher, LauncherRefused, effect_path, state_path
from ralphd.dist.lock import process_holds_lock, try_lock
from ralphd.dist.protocol import authority_dir, codec, engine_records, frames, launcher_wire
from ralphd.dist.protocol.authority_dir import AuthorityDir
from ralphd.dist.protocol.durable import Filesystem
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.session import Session
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed import journalled
from tests.component.distributed.test_dist_launcher_effects import Died, Signals, did, pid_of
from tests.component.distributed.test_dist_launcher_evidence import (  # noqa: F401 - fixtures
    RELEASED,
    Node,
    about,
    ask,
    children,
    ended,
    node,
    stand_in,
    write_identity,
)
from tests.event_wait import wait_bound, wait_for_event

pytestmark = pytest.mark.component

# the fake engine, but for the handler of ``SIGTERM`` that it sets: the signal is ignored
IGNORING = """
import signal, sys
from ralphd.testing.distfake import engine

real = signal.signal
signal.signal = lambda number, handler: real(number, signal.SIG_IGN if number == signal.SIGTERM else handler)
sys.exit(engine.main(sys.argv[1:]))
"""
ENGINES = {
    "heeding": [sys.executable, "-m", "ralphd.testing.distfake.engine"],
    "stubborn": [sys.executable, "-c", IGNORING],
}
SECONDS = 7  # not the default
OWN = "refusal:a-1"  # the command id of a stop that no abort named


class Delivery(Signals):
    """`Signals` that can keep each signal from its process, which then has not ended of it."""

    def __init__(self, monkeypatch) -> None:
        super().__init__(monkeypatch)
        self.delivering = True
        sending = self._send
        self._send = lambda handle, number, *args: sending(handle, number, *args) if self.delivering else None


@pytest.fixture
def signals(monkeypatch) -> Delivery:
    return Delivery(monkeypatch)


def running(node: Node, children, engine: str = "heeding", **kwargs) -> tuple[Launcher, int]:
    """A launcher with a real engine holding after its first event, matched, and the engine's pid."""
    launcher = node.open(spawn=children, engine_command=ENGINES[engine], **kwargs)
    start = {"verb": "start", "run": "run-1", "assignment": "a-1", "epoch": 1, "payload": RELEASED}
    assert launcher.handle(start)["state"] == "starting"
    wait_for_event(lambda: ask(launcher)["state"] == "live" or None, what="the engine to be matched")
    return launcher, children.processes[-1].pid


def order(launcher: Launcher, command: str = "c-1", *, seconds: int | None = None, verb: str = "stop") -> dict:
    request = {"verb": verb, "run": "run-1", "assignment": "a-1", "epoch": 1, "command": command}
    if seconds is not None:
        request["stop_timeout_seconds"] = seconds
    return launcher.handle(request)


def effects(node: Node) -> dict[str, dict]:
    """The effect records of the assignment, by command id."""
    directory = Path(effect_path(node.root, "a-1", "c-1")).parent
    records = [json.loads(path.read_bytes()) for path in directory.glob("*.json")]
    return {record["command"]: record for record in records}


def terms(signals: Signals) -> int:
    return sum(number == signal.SIGTERM for _, _, number in signals.sent)


def kills(signals: Signals) -> int:
    return sum(number == signal.SIGKILL for _, _, number in signals.sent)


def gone(children) -> int:
    """The status the engine ended with."""
    return children.processes[-1].wait(wait_bound())


def die() -> None:
    raise Died


def advance(node: Node, launcher: Launcher, seconds: float) -> None:
    node.clock.advance(seconds)
    launcher.poll()


# ---- a restart after each step of a stop, twice ---------------------------------------------------

# where the launcher that takes the stop dies: before the signal, after it with `signalled` unwritten, or
# after the reply
STEPS = ("begin", "sent", "signalled")


def stopped_until(node: Node, signals: Delivery, launcher: Launcher, step: str, **stop) -> None:
    """Take a stop of the running engine, which does not end of it, up to `step`."""
    signals.delivering = False
    if step == "signalled":
        assert did(order(launcher, **stop))[:2] == ("live", "signalled")
        return
    setattr(signals, "before" if step == "begin" else "after", die)
    with pytest.raises(Died):
        order(launcher, **stop)
    signals.before = signals.after = lambda: None
    assert effects(node)[stop.get("command", "c-1")]["effect"] == "begin"


@pytest.mark.parametrize("seconds", [None, SECONDS], ids=["abort", "fenced"])
@pytest.mark.parametrize("verb", ["cancel", "stop"])
@pytest.mark.parametrize("step", STEPS)
def test_each_restarted_launcher_signals_the_engine_again_under_the_same_id(
    node, children, signals, step: str, verb: str, seconds: int | None
) -> None:
    launcher, pid = running(node, children)
    stopped_until(node, signals, launcher, step, verb=verb, seconds=seconds)

    for restart in (1, 2):
        sent = len(signals.sent)
        launcher = node.open()  # no request: the launcher does it itself
        assert signals.sent[sent:] == [("pidfd", pid, signal.SIGTERM)], f"restart {restart}"
        assert {command: one["effect"] for command, one in effects(node).items()} == {"c-1": "signalled"}
        assert ask(launcher)["state"] == "live"

    signals.delivering = True
    if seconds is None:
        launcher = node.open()
        ending = signal.SIGTERM
    else:  # the last launcher kills it once the stop time has passed
        advance(node, launcher, seconds)
        ending = signal.SIGKILL
    assert gone(children) == -ending
    assert about(ended(launcher)) == ("ambiguous", "no_exit_record")  # adopted: a signal proves no outcome
    assert did(order(launcher, verb=verb)) == ("ambiguous", "signalled", None)
    assert list(effects(node)) == ["c-1"] and kills(signals) == (0 if seconds is None else 1)


def test_a_launcher_that_dies_after_the_kill_signals_and_kills_again(node, children, signals) -> None:
    launcher, pid = running(node, children)
    stopped_until(node, signals, launcher, "signalled", seconds=SECONDS)
    signals.after = die
    with pytest.raises(Died):
        advance(node, launcher, SECONDS)
    signals.after = lambda: None
    assert kills(signals) == 1 and effects(node)["c-1"]["killed"] is False

    for restart in (1, 2):
        sent = len(signals.sent)
        launcher = node.open()
        assert signals.sent[sent:] == [("pidfd", pid, signal.SIGTERM)], f"restart {restart}"
    signals.delivering = True
    advance(node, launcher, SECONDS)

    assert gone(children) == -signal.SIGKILL and effects(node)["c-1"]["killed"] is True


def test_a_kill_whose_records_cannot_be_read_then_still_ends_aborted(node, children, signals, monkeypatch) -> None:
    launcher, _ = running(node, children, "stubborn")
    signals.delivering = False  # only the kill will have reached it
    order(launcher, OWN, seconds=SECONDS)
    signals.delivering = True
    stored = effects(node)[OWN]
    path = Path(effect_path(node.root, "a-1", OWN))
    path.write_bytes(codec.canonical_dumps({**stored, "effect": "uncertain"}))
    whole = path.read_bytes()
    signals.after = lambda: path.write_bytes(b"{")

    advance(node, launcher, SECONDS)
    path.write_bytes(whole)
    assert gone(children) == -signal.SIGKILL
    answer = ended(launcher)

    assert (answer["state"], answer["outcome"]) == ("exited", "aborted")


@pytest.mark.parametrize("held", [False, True], ids=["lock-free", "lock-held"])
def test_a_cancel_of_a_waiting_start_that_failed_halfway_is_finished_by_its_retry(
    node, monkeypatch, held: bool
) -> None:
    launcher, _ = waiting(node)
    writing, failing = launcher._decide_never_started, [True]

    def decide(*args, **kwargs):
        if failing:
            raise OSError(errno.EIO, "the state record")
        return writing(*args, **kwargs)

    monkeypatch.setattr(launcher, "_decide_never_started", decide)
    assert order(launcher) == {"ok": False, "reason": "io_error"}
    assert effects(node)["c-1"]["effect"] == "begin"
    failing.clear()

    if held:
        node.run_dir.mkdir(exist_ok=True)
        with try_lock(node.run_dir):
            assert did(order(launcher)) == ("starting", "not_acted", None)
        assert effects(node)["c-1"]["effect"] == "begin"
    assert did(order(launcher)) == ("cancelled", "cancelled", None)
    assert node.spawned == []


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_launcher_that_dies_while_it_resumes_leaves_the_stop_to_the_next(
    node, children, signals, when: str
) -> None:
    launcher, pid = running(node, children)
    stopped_until(node, signals, launcher, "begin")

    setattr(signals, when, die)
    launcher.close()
    with pytest.raises(Died):
        node.open()
    signals.before = signals.after = lambda: None
    signals.delivering = True
    sent = len(signals.sent)
    node.open()

    assert signals.sent[sent:] == [("pidfd", pid, signal.SIGTERM)] and gone(children) == -signal.SIGTERM
    assert effects(node)["c-1"]["effect"] == "signalled"


def test_a_stop_that_another_id_asks_of_is_resumed_under_the_acting_one(node, children, signals) -> None:
    launcher, pid = running(node, children)
    stopped_until(node, signals, launcher, "begin")

    again = node.open()

    assert did(order(again, "c-2")) == ("live", "none", "c-1")
    assert effects(node)["c-1"]["effect"] == "signalled" and terms(signals) == 1  # the resumed one's


# ---- a fenced copy is killed, an abort's engine is not --------------------------------------------


@pytest.mark.parametrize("restart", [False, True], ids=["same", "restarted"])
def test_a_fenced_copy_that_ignores_sigterm_is_killed_after_the_stop_time(
    node, children, signals, restart: bool
) -> None:
    launcher, pid = running(node, children, "stubborn")
    assert did(order(launcher, OWN, seconds=SECONDS)) == ("live", "signalled", None)
    if restart:
        node.clock.advance(SECONDS - 1)
        launcher = node.open()  # the time counts anew from its start
        assert terms(signals) == 2

    advance(node, launcher, SECONDS - 0.5)
    assert kills(signals) == 0 and children.processes[-1].poll() is None
    advance(node, launcher, 0.5)

    assert signals.sent[-1] == ("pidfd", pid, signal.SIGKILL) and gone(children) == -signal.SIGKILL
    assert effects(node)[OWN]["killed"] is True
    answer = ended(launcher)
    if restart:
        assert about(answer) == ("ambiguous", "no_exit_record")
    else:
        assert (answer["state"], answer["outcome"], answer["evidence"]) == ("exited", "aborted", "child")


@pytest.mark.parametrize("restart", [False, True], ids=["same", "restarted"])
def test_an_ordinary_abort_keeps_sigterm_only(node, children, signals, restart: bool) -> None:
    launcher, _ = running(node, children, "stubborn")
    assert did(order(launcher, verb="cancel")) == ("live", "signalled", None)
    if restart:
        launcher = node.open()

    for _ in range(3):
        advance(node, launcher, 10 * launcher_wire.STOP_TIMEOUT_DEFAULT)

    assert kills(signals) == 0 and children.processes[-1].poll() is None and ask(launcher)["state"] == "live"
    assert "stop_timeout_seconds" not in effects(node)["c-1"]


def test_a_stop_told_again_kills_no_later(node, children, signals) -> None:
    launcher, _ = running(node, children, "stubborn")
    order(launcher, OWN, seconds=SECONDS)
    for _ in range(3):
        advance(node, launcher, 2)
        assert did(order(launcher, OWN, seconds=SECONDS)) == ("live", "signalled", None)

    advance(node, launcher, SECONDS - 6)

    assert kills(signals) == 1 and gone(children) == -signal.SIGKILL


@pytest.mark.parametrize("fenced_by", ["the-same-id", "another-id"])
@pytest.mark.parametrize("restart", [False, True], ids=["same", "restarted"])
def test_an_aborted_copy_that_is_fenced_later_is_killed(
    node, children, signals, fenced_by: str, restart: bool
) -> None:
    launcher, _ = running(node, children, "stubborn")
    order(launcher)
    command = "c-1" if fenced_by == "the-same-id" else OWN
    answer = did(order(launcher, command, seconds=SECONDS))
    assert answer == (("live", "signalled", None) if command == "c-1" else ("live", "none", "c-1"))
    if restart:
        launcher = node.open()

    advance(node, launcher, SECONDS)

    assert kills(signals) == 1 and gone(children) == -signal.SIGKILL
    assert effects(node)[command]["killed"] is True


def test_a_fenced_stop_whose_first_signal_was_not_sent_still_kills(node, children, signals, monkeypatch) -> None:
    launcher, pid = running(node, children, "stubborn")
    opening = os.pidfd_open

    def no_handle(found: int, *args) -> int:
        raise PermissionError(errno.EPERM, "pidfd_open")

    monkeypatch.setattr(os, "pidfd_open", no_handle)
    assert did(order(launcher, OWN, seconds=SECONDS)) == ("live", "uncertain", None)
    monkeypatch.setattr(os, "pidfd_open", opening)

    advance(node, launcher, SECONDS)

    assert gone(children) == -signal.SIGKILL and terms(signals) == 0
    answer = ended(launcher)
    assert (answer["state"], answer["outcome"]) == ("exited", "aborted")


# ---- only through the handle or the identity match ------------------------------------------------


@pytest.mark.parametrize("identity", ["damaged", "another-process"])
def test_the_kill_of_an_adopted_engine_takes_the_identity_match(node, children, signals, identity: str) -> None:
    launcher, pid = running(node, children, "stubborn")
    order(launcher, OWN, seconds=SECONDS)
    again = node.open()
    other = stand_in()
    path = Path(engine_records.identity_path(node.run_dir))
    whole = path.read_bytes()
    try:
        if identity == "damaged":
            path.write_bytes(b"{")
        else:
            record = codec.decode(whole)
            record.update(pid=other.pid, start_time=engine_records.proc_start_time(other.pid))
            path.write_bytes(codec.canonical_dumps(record))
        advance(node, again, SECONDS)

        assert kills(signals) == 0 and other.poll() is None and children.processes[-1].poll() is None
    finally:
        path.write_bytes(whole)
        other.kill()
        other.wait(wait_bound())
        other.stdin.close()


def test_the_kill_of_its_own_child_goes_through_its_handle(node, children, signals) -> None:
    launcher, pid = running(node, children, "stubborn")
    order(launcher, OWN, seconds=SECONDS)
    Path(engine_records.identity_path(node.run_dir)).write_bytes(b"{")

    advance(node, launcher, SECONDS)

    assert signals.sent[-1] == ("pidfd", pid, signal.SIGKILL) and gone(children) == -signal.SIGKILL


# ---- an effect that happened is recorded as having happened (P.7.4) -------------------------------

WRITE_STEPS = ("sync record", "rename", "sync directory")


class Unwritable:
    """Every write of an effect record that says `what` fails at `step`, until `heal`."""

    def __init__(self, node: Node, monkeypatch, step: str, what: str) -> None:
        self.effects = os.path.dirname(os.path.dirname(effect_path(node.root, "a-1", "c-1")))
        self.step, self.what, self.failing, self.failed, self._last = step, what, True, 0, False
        self._fsync, self._rename = os.fsync, os.rename
        monkeypatch.setattr(os, "fsync", self.fsync)
        monkeypatch.setattr(os, "rename", self.rename)

    def heal(self) -> None:
        self.failing = False

    def _says(self, path: str) -> bool:
        record = json.loads(Path(path).read_bytes())
        return record["killed"] if self.what == "killed" else record["effect"] == self.what

    def _fail(self, step: str) -> None:
        if self.failing and step == self.step and self._last:
            self.failed += 1
            raise OSError(errno.EIO, step)

    def fsync(self, fd: int) -> None:
        path = os.readlink(f"/proc/self/fd/{fd}")
        parent = os.path.dirname(path)
        if os.path.dirname(parent) == self.effects:
            self._last = self._says(path)
            self._fail("sync record")
        elif parent == self.effects:
            self._fail("sync directory")
        self._fsync(fd)

    def rename(self, source: str, target: str) -> None:
        if os.path.dirname(os.path.dirname(target)) == self.effects:
            self._last = self._says(source)
            self._fail("rename")
        self._rename(source, target)


@pytest.mark.parametrize("step", WRITE_STEPS)
def test_a_signalled_that_cannot_be_written_is_aborted_while_the_launcher_lives(
    node, children, signals, monkeypatch, step: str
) -> None:
    launcher, _ = running(node, children)
    disk = Unwritable(node, monkeypatch, step, "signalled")

    assert order(launcher) == {"ok": False, "reason": "io_error"}
    assert gone(children) == -signal.SIGTERM
    answer = ended(launcher)
    launcher.poll()

    assert (answer["state"], answer["outcome"], answer["evidence"]) == ("exited", "aborted", "child")
    assert disk.failed and did(order(launcher)) == ("exited", "signalled", None)
    written = disk.failed
    launcher.poll()
    assert disk.failed > written, "it is written as soon as it can be, so each look tries"
    disk.heal()
    launcher.poll()
    assert effects(node)["c-1"]["effect"] == "signalled" and terms(signals) == 1


@pytest.mark.parametrize("survivor", ["begin", "signalled"])
@pytest.mark.parametrize("step", ["sync record", "sync directory"])
def test_after_the_launchers_death_only_what_was_stored_counts(
    node, children, signals, monkeypatch, step: str, survivor: str
) -> None:
    launcher, _ = running(node, children)
    disk = Unwritable(node, monkeypatch, step, "signalled")
    path = Path(effect_path(node.root, "a-1", "c-1"))
    assert order(launcher) == {"ok": False, "reason": "io_error"}
    assert gone(children) == -signal.SIGTERM
    disk.heal()
    # which of the two a power loss leaves: a failed sync of the file leaves the old one alone
    if step == "sync record":
        assert effects(node)["c-1"]["effect"] == "begin"
    stored = effects(node)["c-1"]
    path.write_bytes(codec.canonical_dumps({**stored, "effect": survivor}))

    again = node.open()

    answer = did(order(again))
    assert answer == ("ambiguous", "uncertain" if survivor == "begin" else "signalled", None)
    assert about(ask(again)) == ("ambiguous", "no_exit_record")


@pytest.mark.parametrize("step", WRITE_STEPS)
def test_a_resumed_signal_that_cannot_be_recorded_is_still_recorded_later(
    node, children, signals, monkeypatch, step: str
) -> None:
    launcher, pid = running(node, children)
    stopped_until(node, signals, launcher, "begin")
    disk = Unwritable(node, monkeypatch, step, "signalled")

    again = node.open()
    assert terms(signals) == 1 and disk.failed
    disk.heal()
    again.poll()

    assert effects(node)["c-1"]["effect"] == "signalled" and terms(signals) == 1  # no second one


@pytest.mark.parametrize("step", WRITE_STEPS)
def test_a_kill_that_cannot_be_recorded_still_ends_aborted(node, children, signals, monkeypatch, step: str) -> None:
    launcher, _ = running(node, children, "stubborn")
    # the first signal was never sent, so only the kill shows that the launcher ended the engine
    signals.delivering = False
    order(launcher, OWN, seconds=SECONDS)
    signals.delivering = True
    stored = effects(node)[OWN]
    Path(effect_path(node.root, "a-1", OWN)).write_bytes(codec.canonical_dumps({**stored, "effect": "uncertain"}))
    disk = Unwritable(node, monkeypatch, step, "killed")

    advance(node, launcher, SECONDS)
    assert gone(children) == -signal.SIGKILL and disk.failed
    answer = ended(launcher)

    assert (answer["state"], answer["outcome"]) == ("exited", "aborted")
    disk.heal()
    launcher.poll()
    assert effects(node)[OWN]["killed"] is True


@pytest.mark.parametrize("step", WRITE_STEPS)
def test_an_order_that_cannot_be_recorded_arms_nothing_and_is_taken_again(
    node, children, signals, monkeypatch, step: str
) -> None:
    launcher, _ = running(node, children, "stubborn")
    disk = Unwritable(node, monkeypatch, step, "begin")

    for _ in range(2):  # the second use while it still fails
        failed = disk.failed
        assert order(launcher, OWN, seconds=SECONDS) == {"ok": False, "reason": "io_error"}
        assert disk.failed > failed
        advance(node, launcher, 2 * SECONDS)
    assert signals.sent == []

    disk.heal()
    assert did(order(launcher, OWN, seconds=SECONDS)) == ("live", "signalled", None)
    advance(node, launcher, SECONDS)
    assert gone(children) == -signal.SIGKILL


def test_a_stop_that_cannot_be_read_at_the_start_stays_to_be_taken_up(node, children, signals, monkeypatch) -> None:
    launcher, pid = running(node, children)
    stopped_until(node, signals, launcher, "begin")
    path = effect_path(node.root, "a-1", "c-1")
    opening, failing = os.open, [True]

    def unopened(found, *args, **kwargs):
        if failing and str(found) == path:
            raise OSError(errno.EIO, "open")
        return opening(found, *args, **kwargs)

    monkeypatch.setattr(os, "open", unopened)
    again = node.open()
    again.poll()
    assert signals.sent == []

    failing.clear()
    signals.delivering = True
    advance(node, again, launcher_wire.STOP_TIMEOUT_DEFAULT)

    assert signals.sent == [("pidfd", pid, signal.SIGTERM)] and gone(children) == -signal.SIGTERM
    assert effects(node)["c-1"]["effect"] == "signalled"


# ---- what was sent stays sent while the effect records cannot be read -------------------------------


class Unread(Filesystem):
    """The file system of a launcher to which, while `broken`, the effect records of the assignment cannot be
    read (`what` is ``record``) or listed (``listing``)."""

    def __init__(self, node: Node, what: str) -> None:
        self.directory = os.path.dirname(effect_path(node.root, "a-1", "c-1"))
        self.what, self.broken, self.failed = what, False, 0

    def _fault(self, what: str) -> bool:
        faulty = self.broken and what == self.what
        self.failed += faulty
        return faulty

    def break_(self) -> None:
        self.broken = True

    def heal(self) -> None:
        self.broken = False

    def open_read(self, path):
        if os.path.dirname(path) == self.directory and self._fault("record"):
            raise OSError(errno.EIO, "open", path)
        return super().open_read(path)

    def list_dir(self, directory: str) -> list[str]:
        if directory == self.directory and self._fault("listing"):
            raise OSError(errno.EIO, "list", directory)
        return super().list_dir(directory)


UNREAD = ("record", "listing")


@pytest.mark.parametrize("seconds", [None, SECONDS], ids=["abort", "fenced"])
@pytest.mark.parametrize("by", ["look", "retry"])
@pytest.mark.parametrize("what", UNREAD)
def test_a_resumed_signal_whose_records_cannot_be_read_then_is_recorded_and_not_sent_again(
    node, children, signals, what: str, by: str, seconds: int | None
) -> None:
    launcher, pid = running(node, children, "stubborn")
    stopped_until(node, signals, launcher, "begin", seconds=seconds)
    signals.delivering = True
    fs = Unread(node, what)
    signals.after = fs.break_  # the next operation after the signal was sent, and each one from there

    again = node.open(fs=fs)
    assert signals.sent == [("pidfd", pid, signal.SIGTERM)]
    for _ in range(3):
        again.poll()
        # no `uncertain`, which the worker would take for the end of it
        assert order(again, seconds=seconds) == {"ok": False, "reason": "io_error"}
    assert effects(node)["c-1"]["effect"] == "begin" and fs.failed
    fs.heal()
    if by == "look":
        again.poll()
        assert effects(node)["c-1"]["effect"] == "signalled"
    assert did(order(again, seconds=seconds)) == ("live", "signalled", None)
    again.poll()

    assert effects(node)["c-1"]["effect"] == "signalled" and terms(signals) == 1
    advance(node, again, SECONDS)
    assert terms(signals) == 1 and kills(signals) == (0 if seconds is None else 1)


@pytest.mark.parametrize("what", UNREAD)
def test_a_kill_whose_records_cannot_be_read_then_is_recorded_once_they_can(
    node, children, signals, what: str
) -> None:
    launcher, _ = running(node, children, "stubborn")
    order(launcher)
    assert did(order(launcher, seconds=SECONDS))[1] == "signalled"
    assert did(order(launcher, OWN, seconds=SECONDS))[1] == "none"  # two orders of one end
    fs = Unread(node, what)
    again = node.open(fs=fs)
    signals.after = fs.break_

    advance(node, again, SECONDS)
    assert gone(children) == -signal.SIGKILL
    again.poll()
    assert [one["killed"] for one in effects(node).values()] == [False, False]
    fs.heal()
    again.poll()

    assert [one["killed"] for one in effects(node).values()] == [True, True] and kills(signals) == 1


@pytest.mark.parametrize("step", WRITE_STEPS)
def test_a_kill_is_recorded_in_each_order_though_the_first_write_fails(
    node, children, signals, monkeypatch, step: str
) -> None:
    launcher, _ = running(node, children, "stubborn")
    order(launcher, seconds=SECONDS)
    order(launcher, OWN, seconds=SECONDS)
    disk = Unwritable(node, monkeypatch, step, "killed")

    advance(node, launcher, SECONDS)
    assert gone(children) == -signal.SIGKILL and disk.failed
    disk.heal()
    launcher.poll()

    assert [one["killed"] for one in effects(node).values()] == [True, True] and kills(signals) == 1


@pytest.mark.parametrize("what", UNREAD)
def test_an_engine_that_ends_of_a_signal_is_aborted_though_its_record_cannot_be_read(
    node, children, signals, what: str
) -> None:
    fs = Unread(node, what)
    launcher, _ = running(node, children, fs=fs)
    signals.after = fs.break_

    order(launcher)
    assert gone(children) == -signal.SIGTERM
    answer = ended(launcher)

    assert (answer["state"], answer["outcome"], answer["evidence"]) == ("exited", "aborted", "child")
    fs.heal()
    assert did(order(launcher)) == ("exited", "signalled", None) and terms(signals) == 1


def test_a_stop_that_its_retry_resumed_is_not_taken_up_again(node, children, signals) -> None:
    launcher, pid = running(node, children, "stubborn")
    stopped_until(node, signals, launcher, "begin")
    fs = Unread(node, "record")
    fs.break_()
    again = node.open(fs=fs)
    fs.heal()

    assert did(order(again)) == ("live", "signalled", None)
    for _ in range(2):  # the look that takes up what the start could not read
        advance(node, again, launcher_wire.STOP_TIMEOUT_DEFAULT)

    assert signals.sent == [("pidfd", pid, signal.SIGTERM)]


OPERATIONS = (
    "close", "close_read", "create_temp", "fsync", "fsync_dir", "list_dir", "lstat", "make_dir",
    "open_append", "open_read", "read_open", "rename", "unlink", "write",
)  # fmt: skip


class FailsFrom(Filesystem):
    """The file system of which the operation number `first` from `arm` on fails, and with `lasting` each
    one after it too, until `heal`."""

    def __init__(self, first: int, *, lasting: bool) -> None:
        self.first, self.lasting, self.armed, self.done = first, lasting, False, 0

    def arm(self) -> None:
        self.armed = True

    def heal(self) -> None:
        self.armed = False

    def _step(self, name: str, operation, *args):
        self.done += self.armed
        failing = self.armed and (self.done == self.first or (self.lasting and self.done > self.first))
        if name.startswith("close") or not failing:
            result = operation(*args)  # a descriptor is closed also where that fails
        if failing:
            raise OSError(errno.EIO, name)
        return result

    def __getattribute__(self, name: str):
        found = super().__getattribute__(name)
        return functools.partial(self._step, name, found) if name in OPERATIONS else found


def left_to_resume(node: Node, fs: FailsFrom) -> Launcher:
    """A launcher that starts on a `begin`, each of its steps one that can fail."""
    fs.arm()
    try:
        return node.open(fs=fs)
    except (OSError, LauncherRefused):
        fs.heal()  # a start that fails is made again
        return node.open(fs=fs)


@pytest.mark.parametrize("lasting", [False, True], ids=["once", "lasting"])
@pytest.mark.parametrize("step", ["resume", "order", "kill"])
def test_whichever_operation_fails_a_signal_that_was_sent_is_recorded_and_not_repeated(
    node, children, signals, step: str, lasting: bool
) -> None:
    """A fault at each operation in turn, from the start of the launcher that resumes a `begin`, or from an
    order or the time of the kill: the signal is sent at most once, and once sent it is soon recorded."""
    launcher, _ = running(node, children)
    signals.delivering = False
    assert did(order(launcher, seconds=SECONDS))[1] == "signalled"
    path = Path(effect_path(node.root, "a-1", "c-1"))
    stored, state = effects(node)["c-1"], node.record()
    count = kills if step == "kill" else terms
    recorded_after = 0

    for first in itertools.count(1):
        fs = FailsFrom(first, lasting=lasting)
        node.launchers[-1].close()
        Path(state_path(node.root, "a-1")).write_bytes(codec.canonical_dumps(state))
        path.write_bytes(codec.canonical_dumps({**stored, "effect": "begin" if step == "resume" else "signalled"}))
        if step == "order":
            path.unlink()
        signals.sent.clear()
        launcher = left_to_resume(node, fs) if step == "resume" else node.open(fs=fs)
        if step != "resume":
            signals.sent.clear()
            fs.arm()
        if step == "kill":
            advance(node, launcher, SECONDS)
        for _ in range(2):
            order(launcher, seconds=SECONDS)
            launcher.poll()
        reached = fs.done >= first
        fs.heal()
        launcher.poll()
        if count(signals):
            recorded_after += 1
            record = effects(node)["c-1"]
            assert record["killed"] if step == "kill" else record["effect"] == "signalled", f"operation {first}"
        assert order(launcher, seconds=SECONDS)["ok"]
        if step == "resume":  # also what the start left to be taken up later
            advance(node, launcher, launcher_wire.STOP_TIMEOUT_DEFAULT)
            # an identity that could not be read leaves the adopted engine `ambiguous`, and not signalled
            if count(signals) or node.record()["state"] == "live":
                assert (terms(signals), effects(node)["c-1"]["effect"]) == (1, "signalled"), f"operation {first}"
        assert count(signals) <= 1, f"operation {first}: sent again"
        if not reached:
            break

    assert first > 10 and recorded_after > 5


# ---- what an earlier launcher left is rested on only once it is durable ----------------------------


class Found(Filesystem):
    """The file system of a launcher that starts: the sync of `broken` fails until `heal`, but for its first
    `passes`. `steps` holds each look at a record, each sync that happened and, by `signalling`, each signal."""

    def __init__(self, broken: str | None = None, passes: int = 0) -> None:
        self.broken, self.passes, self.failed = broken, passes, 0
        self.steps: list[tuple[str, str]] = []

    def heal(self) -> None:
        self.broken = None

    def signalling(self) -> None:
        self.steps.append(("signal", ""))

    def _sync(self, path: str) -> None:
        if path == self.broken:
            if self.passes:
                self.passes -= 1
            else:
                self.failed += 1
                raise OSError(errno.EIO, "fsync", path)
        self.steps.append(("sync", path))

    def open_read(self, path):
        self.steps.append(("read", path))
        return super().open_read(path)

    def fsync(self, fd: int) -> None:
        self._sync(os.readlink(f"/proc/self/fd/{fd}"))
        super().fsync(fd)

    def fsync_dir(self, directory: str) -> None:
        self._sync(directory)
        super().fsync_dir(directory)


def places(node: Node) -> dict[str, tuple[str, int]]:
    """What a resumed stop rests on, and how many syncs of it a start makes before it reads a record."""
    effect, state = effect_path(node.root, "a-1", "c-1"), state_path(node.root, "a-1")
    return {
        "effect": (effect, 0),
        "effect directory": (os.path.dirname(effect), 0),
        "state": (state, 0),
        "state directory": (os.path.dirname(state), 1),
    }


PLACES = ("effect", "effect directory", "state", "state directory")


def left_undurable(node: Node, children, monkeypatch, what: str, seconds: int | None) -> int:
    """A stop whose record of `what` is renamed into place, its directory never synced and nothing put
    back, at the launcher's death, the engine alive; the engine's pid."""
    launcher, pid = running(node, children)
    with monkeypatch.context() as broken:
        disk = Unwritable(node, broken, "sync directory", what)

        def kept(path: str, **kwargs) -> None:
            raise OSError(errno.EROFS, "unlink", path)

        broken.setattr(os, "unlink", kept)
        assert order(launcher, seconds=seconds) == {"ok": False, "reason": "io_error"}
        assert disk.failed
    launcher.close()
    assert effects(node)["c-1"]["effect"] == what and children.processes[-1].poll() is None
    return pid


@pytest.mark.parametrize("seconds", [None, SECONDS], ids=["abort", "fenced"])
@pytest.mark.parametrize("what", ["begin", "signalled"])
@pytest.mark.parametrize("place", PLACES)
def test_a_stop_that_was_never_synced_signals_nothing_until_it_is_durable(
    node, children, signals, monkeypatch, place: str, what: str, seconds: int | None
) -> None:
    signals.delivering = False  # the signal of `signalled` left the engine alive
    pid = left_undurable(node, children, monkeypatch, what, seconds)
    sent, stored = len(signals.sent), effects(node)
    path, passes = places(node)[place]

    for restart in (1, 2):  # the second launcher finds it as the first did
        fs = Found(path, passes)
        signals.before = fs.signalling
        launcher = node.open(fs=fs)
        for use in range(3):  # each while it still fails
            launcher.poll()
            assert order(launcher, seconds=seconds) == {"ok": False, "reason": "io_error"}
            advance(node, launcher, launcher_wire.STOP_TIMEOUT_DEFAULT)
        assert fs.failed >= 6, f"restart {restart}: the start and each use try it again"
        assert len(signals.sent) == sent and effects(node) == stored

    signals.delivering = seconds is None
    fs.heal()
    fs.steps.clear()
    advance(node, launcher, launcher_wire.STOP_TIMEOUT_DEFAULT)

    assert signals.sent[sent:] == [("pidfd", pid, signal.SIGTERM)]
    assert effects(node) == {"c-1": {**stored["c-1"], "effect": "signalled"}}
    if place.startswith("effect"):
        rests_on_what_is_durable(node, fs, "effect")
    if seconds is not None:
        signals.delivering = True
        advance(node, launcher, seconds)
    assert gone(children) == -(signal.SIGTERM if seconds is None else signal.SIGKILL)


def rests_on_what_is_durable(node: Node, fs: Found, record: str) -> None:
    """Before the first signal the `record` is read whole, and then it and its directory are synced."""
    before = fs.steps[: fs.steps.index(("signal", ""))]
    path, directory = places(node)[record][0], places(node)[f"{record} directory"][0]
    synced = before.index(("sync", path))
    assert ("read", path) in before[:synced] and ("sync", directory) in before[synced:]


def test_a_launcher_that_starts_reads_each_record_then_syncs_it_and_its_directory(
    node, children, signals
) -> None:
    launcher, _ = running(node, children)
    stopped_until(node, signals, launcher, "begin")
    fs = Found()
    signals.before = fs.signalling

    node.open(fs=fs)

    for record in ("state", "effect"):
        rests_on_what_is_durable(node, fs, record)


@pytest.mark.parametrize("of", ["state", "effects"])
def test_a_start_whose_common_directory_cannot_be_synced_signals_nothing_and_the_next_does(
    node, children, signals, monkeypatch, of: str
) -> None:
    pid = left_undurable(node, children, monkeypatch, "begin", None)

    for _ in range(2):
        with pytest.raises(OSError):
            node.open(fs=Found(str(node.root / ".launcher" / of)))
        assert signals.sent == []
    node.open()

    assert signals.sent == [("pidfd", pid, signal.SIGTERM)] and gone(children) == -signal.SIGTERM


@pytest.mark.parametrize("place", PLACES)
def test_one_stop_that_is_not_durable_holds_up_no_other(node, children, signals, monkeypatch, place: str) -> None:
    left_undurable(node, children, monkeypatch, "begin", None)
    other = {"verb": "cancel", "run": "run-2", "assignment": "a-2", "epoch": 1, "command": "c-2"}

    launcher = node.open(fs=Found(*places(node)[place]))

    answer = launcher.handle(other)
    if place == "state directory":  # the other's record is to be written there too
        assert answer == {"ok": False, "reason": "io_error"}
    else:
        assert did(answer) == ("cancelled", "cancelled", None)
    assert signals.sent == []


@pytest.mark.parametrize("place", ["state", "state directory"])
def test_a_fenced_copy_at_starting_that_could_not_be_settled_is_still_killed(
    node, children, signals, place: str
) -> None:
    launcher = node.open(spawn=children, engine_command=ENGINES["stubborn"])
    start = {"verb": "start", "run": "run-1", "assignment": "a-1", "epoch": 1, "payload": RELEASED}
    assert launcher.handle(start)["state"] == "starting"
    assert did(order(launcher, seconds=SECONDS)) == ("starting", "not_acted", None)
    wait_for_event(lambda: identified(node, children) or None, what="the engine to hold the run's lock")
    assert node.record()["state"] == "starting"

    fs = Found(*places(node)[place])
    again = node.open(fs=fs)
    advance(node, again, launcher_wire.STOP_TIMEOUT_DEFAULT)
    assert node.record()["state"] == "starting" and signals.sent == []
    fs.heal()
    advance(node, again, launcher_wire.STOP_TIMEOUT_DEFAULT)
    assert node.record()["state"] == "live" and kills(signals) == 0
    advance(node, again, SECONDS)

    assert kills(signals) == 1 and gone(children) == -signal.SIGKILL


def identified(node: Node, children) -> bool:
    """Whether the engine has written its identity and holds the run's lock, which is not touched."""
    written = os.path.exists(engine_records.identity_path(node.run_dir))
    return written and process_holds_lock(children.processes[-1].pid, str(node.run_dir))


@pytest.mark.parametrize("place", ["effect", "effect directory"])
def test_a_begin_at_none_that_was_never_synced_is_finished_once_it_is_durable(
    node, signals, monkeypatch, place: str
) -> None:
    launcher = node.open()

    def unmade(*args, **kwargs):
        raise Died

    with monkeypatch.context() as broken:
        broken.setattr(launcher, "_never_start", unmade)
        with pytest.raises(Died):
            order(launcher)
    assert effects(node)["c-1"]["effect"] == "begin"

    fs = Found(*places(node)[place])
    again = node.open(fs=fs)
    assert ask(again)["state"] == "none" and order(again) == {"ok": False, "reason": "io_error"}
    fs.heal()
    advance(node, again, launcher_wire.STOP_TIMEOUT_DEFAULT)

    assert ask(again)["state"] == "cancelled" and effects(node)["c-1"]["effect"] == "cancelled"


# ---- an id not yet started is cancelled for good --------------------------------------------------


def waiting(node: Node) -> tuple[Launcher, dict]:
    """A launcher with a numbered request armed, and what names it."""
    launcher = node.open(numbered_starts=True)
    about_ = {"run": "run-1", "assignment": "a-1", "epoch": 1}
    with AuthorityDir(node.root).locked() as held:
        held.write(authority_dir.PERMIT, {**about_, "number": 1, "state": "committed", "reason": None})
    start = {"verb": "start", **about_, "payload": RELEASED, "number": 1, "stop_timeout_seconds": SECONDS}
    assert launcher.handle(start)["armed"]
    return launcher, about_


@pytest.mark.parametrize("verb", ["cancel", "stop"])
def test_a_numbered_start_with_no_process_is_cancelled_for_good(node, signals, verb: str) -> None:
    launcher, about_ = waiting(node)

    assert did(order(launcher, verb=verb)) == ("cancelled", "cancelled", None)

    commit = {"verb": "commit", **about_, "number": 1}
    assert launcher.handle(commit)["state"] == "cancelled"
    assert did(order(node.open(numbered_starts=True), verb=verb)) == ("cancelled", "cancelled", None)
    assert node.spawned == [] and signals.sent == []


def test_while_the_run_s_lock_is_another_s_it_is_not_acted_on(node, signals) -> None:
    launcher, about_ = waiting(node)
    node.run_dir.mkdir(exist_ok=True)

    with try_lock(node.run_dir):
        assert did(order(launcher)) == ("starting", "not_acted", None)
    assert did(order(launcher, "c-1#1")) == ("cancelled", "cancelled", None)
    assert node.spawned == []


# ---- the stop time comes from the controller, over restarts ----------------------------------------


class Machine:
    """A worker that keeps an authority directory, and the launcher it speaks to, with the run's engine."""

    def __init__(self, node: Node, children, state: Path, seconds: int | None = None) -> None:
        self.node, self.state, self.number, self.seconds = node, state, 0, seconds
        state.mkdir(mode=0o700)
        self.launcher, self.pid = running(node, children, "stubborn")
        self.restart_worker()

    def restart_worker(self) -> None:
        self.records = journalled.opened(
            WorkerRecords(self.state, authority=AuthorityDir(self.node.root))
        )
        self.launches = Launches(
            store=self.records, request=self.request, clock=FakeClock(), delay=float, look_again=SECONDS
        )
        self.session = Session(
            store=self.records, launches=self.launches, send=self.send, node="node-a", identity="inst-a",
            clock=FakeClock(), retransmit_interval=5,
        )

    async def send(self, message: str) -> None:
        pass

    async def request(self, message: dict) -> dict:
        return self.launcher.handle(dict(message))

    async def welcome(self) -> None:
        await self.session.handle(frames.encode_frame(
            "welcome", link=1, attempt=1, version=1, catalogue=manifests.CATALOGUE, generation=5, positions=[]
        ).decode())

    async def arrives(self, kind: str) -> None:
        self.number += 1
        seconds = SECONDS if self.seconds is None else self.seconds  # what the controller sends
        fields = {**manifests.assignment_frame(1), "stop_timeout_seconds": seconds}
        await self.session.handle(
            frames.encode_frame(kind, link=1, attempt=1, number=self.number, **fields).decode()
        )


@pytest.mark.parametrize("restarted", ["neither", "launcher", "worker", "both"])
@pytest.mark.parametrize("brought_by", ["assignment", "resend"])
async def test_the_stop_time_that_the_controller_sent_is_the_one_a_fenced_copy_is_killed_after(
    node, children, signals, tmp_path, brought_by: str, restarted: str
) -> None:
    machine = Machine(node, children, tmp_path / "state")
    await machine.welcome()
    await machine.arrives(brought_by)  # of a `resend`, the `assignment` itself was lost
    await machine.records.refuse("stop", "run-1", 1, "a-1", "copy")
    assert await machine.launches.send_stops()
    assert terms(signals) == 1

    if restarted in ("worker", "both"):
        machine.restart_worker()
        assert await machine.launches.send_stops()
    if restarted in ("launcher", "both"):
        machine.launcher = node.open()
        if restarted == "both":
            machine.restart_worker()
            assert await machine.launches.send_stops()
    assert [record["stop_timeout_seconds"] for record in effects(node).values()] == [SECONDS]

    advance(node, machine.launcher, SECONDS - 0.5)
    assert kills(signals) == 0
    advance(node, machine.launcher, 0.5)

    assert kills(signals) == 1 and gone(children) == -signal.SIGKILL


async def test_an_abort_s_stop_says_no_stop_time_until_its_copy_is_fenced(
    node, children, signals, tmp_path
) -> None:
    machine = Machine(node, children, tmp_path / "state")
    await machine.welcome()
    await machine.arrives("assignment")
    binding = {**manifests.refusal("abort")["binding"], "run": "run-1", "epoch": 1, "assignment": "a-1"}
    await machine.records.refuse("abort", "run-1", 1, "a-1", "abort", command="c-1", binding=binding)
    assert await machine.launches.send_stops()
    assert "stop_timeout_seconds" not in effects(node)["c-1"]

    await machine.records.refuse("verdict", "run-1", 1, "a-1", "node_lost")
    assert await machine.launches.send_stops()

    assert effects(node)["c-1"]["stop_timeout_seconds"] == SECONDS
    advance(node, machine.launcher, SECONDS)
    assert gone(children) == -signal.SIGKILL
