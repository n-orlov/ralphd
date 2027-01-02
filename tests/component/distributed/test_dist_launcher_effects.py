"""What a ``cancel`` or ``stop`` does, once per command id (PRD P.5 effects).

The launcher runs in process on a real temporary run root (the `Node` of
test_dist_launcher_evidence.py): its engines are a `FakeEngine` of a real stand-in process's pid, or
in the last tests the fake engine as its real child. Every signal the launcher sends is recorded.
"""

from __future__ import annotations

import errno
import json
import os
import signal
import threading
from pathlib import Path

import pytest

from ralphd.dist.launcher.launcher import Launcher, effect_path, state_path
from ralphd.dist.lock import try_lock
from ralphd.dist.protocol import codec, engine_records
from ralphd.testing.distfake.engine import read_oracle
from tests.component.distributed.test_dist_launcher_evidence import (  # noqa: F401 - fixtures
    MARKER,
    RELEASED,
    Node,
    Watched,
    about,
    ask,
    children,
    end_process,
    ended,
    node,
    real_live,
    stand_in,
    write_effect,
    write_identity,
)
from tests.event_wait import wait_bound, wait_for_event

pytestmark = pytest.mark.component

VERBS = ("cancel", "stop")
OF_A1 = {"assignment": "a-1", "run": "run-1", "epoch": 1, "acting": None}


class Died(BaseException):
    """The launcher process ends here; nothing in it handles this."""


def pid_of(handle: int) -> int:
    """The process a pidfd refers to."""
    lines = Path(f"/proc/self/fdinfo/{handle}").read_text().splitlines()
    return int(next(line for line in lines if line.startswith("Pid:")).split()[1])


class Signals:
    """Every ending signal sent, by either call, and what is to happen around the next one."""

    def __init__(self, monkeypatch) -> None:
        self.sent: list[tuple[str, int, int]] = []
        self.before = lambda: None
        self.after = lambda: None
        self._send, self._kill = signal.pidfd_send_signal, os.kill
        monkeypatch.setattr(signal, "pidfd_send_signal", self.pidfd_send_signal)
        monkeypatch.setattr(os, "kill", self.kill)

    def pidfd_send_signal(self, handle: int, signum: int, *args) -> None:
        self.before()
        self.sent.append(("pidfd", pid_of(handle), signum))
        self._send(handle, signum, *args)
        self.after()

    def kill(self, pid: int, signum: int) -> None:
        if signum == signal.SIGTERM:
            self.sent.append(("kill", pid, signum))
        self._kill(pid, signum)


@pytest.fixture
def signals(monkeypatch) -> Signals:
    return Signals(monkeypatch)


def sent_to(*pids: int) -> list[tuple[str, int, int]]:
    return [("pidfd", pid, signal.SIGTERM) for pid in pids]


def send(launcher: Launcher, command: str = "c-1", verb: str = "cancel") -> dict:
    return launcher.handle(
        {"verb": verb, "run": "run-1", "assignment": "a-1", "epoch": 1, "command": command}
    )


def did(answer: dict) -> tuple:
    assert answer["ok"], answer
    return answer["state"], answer["effect"], answer["acting"]


def effect_file(node: Node, command: str = "c-1") -> Path:
    return Path(effect_path(node.root, "a-1", command))


def recorded(node: Node, command: str = "c-1") -> tuple:
    record = json.loads(effect_file(node, command).read_bytes())
    assert (record["assignment"], record["command"]) == ("a-1", command)
    return record["effect"], record["acting"]


def start_request() -> dict:
    return {"verb": "start", "run": "run-1", "assignment": "a-1", "epoch": 1, "payload": RELEASED}


class Disk:
    """What reaches the kernel for the effect and state records, in order, and the signals among it."""

    def __init__(self, node: Node, signals: Signals, monkeypatch) -> None:
        self.effects = os.path.dirname(os.path.dirname(effect_path(node.root, "a-1", "c-1")))
        self.states = os.path.dirname(state_path(node.root, "a-1"))
        self.steps: list[tuple[str, str]] = []
        self.synced: list[str] = []
        self.failing: tuple[str, str] | None = None  # (step, effect written) that fails
        self.kept = False  # whether nothing can be put back either
        self._written = ""
        self._broken = False
        self._fsync, self._rename, self._unlink = os.fsync, os.rename, os.unlink
        monkeypatch.setattr(os, "fsync", self.fsync)
        monkeypatch.setattr(os, "rename", self.rename)
        monkeypatch.setattr(os, "unlink", self.unlink)
        signals.before = lambda: self.steps.append(("signal", ""))

    def _step(self, step: str, what: str) -> None:
        if self._broken or (step, what) == self.failing:
            self._broken = self.kept
            self.failing = None
            raise OSError(errno.EIO, step)
        self.steps.append((step, what))

    def _what(self, path: str) -> str:
        """What a record file holds: its effect, or its state."""
        record = json.loads(Path(path).read_bytes())
        if "effect" in record:
            return record["effect"]
        return record["state"] if record["confirmed"] else f"unconfirmed {record['state']}"

    def fsync(self, fd: int) -> None:
        path = os.readlink(f"/proc/self/fd/{fd}")
        parent = os.path.dirname(path)
        self.synced.append(path)
        if parent == self.states or os.path.dirname(parent) == self.effects:
            self._written = self._what(path)
            self._step("sync record", self._written)
        elif path == self.states or parent == self.effects:
            self._step("sync directory", self._written)
        self._fsync(fd)

    def rename(self, source: str, target: str) -> None:
        self._rename(source, target)
        parent = os.path.dirname(target)
        if parent == self.states or os.path.dirname(parent) == self.effects:  # a state or an effect
            self._step("rename", self._what(target))

    def unlink(self, path: str, **kwargs) -> None:
        if self._broken:
            raise OSError(errno.EROFS, "unlink")
        self._unlink(path, **kwargs)


def durable(what: str) -> list[tuple[str, str]]:
    return [("sync record", what), ("rename", what), ("sync directory", what)]


# ---- begin before the act, the effect before the reply --------------------------------------------


@pytest.mark.parametrize("verb", VERBS)
def test_begin_is_durable_before_the_signal_and_signalled_before_the_reply(
    node, signals, monkeypatch, verb: str
) -> None:
    launcher, child = node.live()
    disk = Disk(node, signals, monkeypatch)

    assert did(send(launcher, verb=verb)) == ("live", "signalled", None)

    assert disk.steps == [*durable("begin"), ("signal", ""), *durable("signalled")]
    assert disk.synced[0] == disk.effects  # the assignment's directory is an entry of it
    assert recorded(node) == ("signalled", None)


@pytest.mark.parametrize("verb", VERBS)
def test_begin_is_durable_before_the_never_started_decision_and_cancelled_after_it(
    node, signals, monkeypatch, verb: str
) -> None:
    launcher = node.open()
    disk = Disk(node, signals, monkeypatch)

    assert did(send(launcher, verb=verb)) == ("cancelled", "cancelled", None)

    assert disk.steps == [
        *durable("begin"), *durable("unconfirmed cancelled"), *durable("cancelled"), *durable("cancelled"),
    ]
    assert recorded(node) == ("cancelled", None) and signals.sent == []


def test_a_request_at_starting_is_not_acted_alone_with_no_begin(node, signals, monkeypatch) -> None:
    launcher, child = node.start()
    disk = Disk(node, signals, monkeypatch)

    assert did(send(launcher)) == ("starting", "not_acted", None)

    assert disk.steps == durable("not_acted")
    assert recorded(node) == ("not_acted", None) and signals.sent == []
    assert node.record()["state"] == "starting"


def test_not_acted_is_repeated_and_another_id_still_acts(node, signals) -> None:
    launcher, child = node.start()
    assert did(send(launcher))[1] == "not_acted"
    assert child.engine.start()

    assert did(send(launcher)) == ("live", "not_acted", None)
    assert signals.sent == []
    assert did(send(launcher, "c-2", "stop")) == ("live", "signalled", None)
    assert signals.sent == sent_to(child.pid)


def test_each_later_id_is_none_naming_the_acting_one(node, signals) -> None:
    launcher, child = node.live()
    assert did(send(launcher, "c-1")) == ("live", "signalled", None)

    assert did(send(launcher, "c-2", "stop")) == ("live", "none", "c-1")
    child.engine.kill()
    child.end(-signal.SIGTERM)
    assert did(send(launcher, "c-3")) == ("exited", "none", "c-1")

    assert signals.sent == sent_to(child.pid)
    assert recorded(node, "c-2") == recorded(node, "c-3") == ("none", "c-1")


@pytest.mark.parametrize("ending", ["succeeded", "refused", "ambiguous"])
def test_an_id_at_an_ended_assignment_is_none_naming_nobody(node, signals, ending: str) -> None:
    if ending == "succeeded":
        launcher, child = node.live()
        child.run()
        child.end(0)
        state = "exited"
    elif ending == "refused":
        launcher = node.open()
        assert launcher.handle({**start_request(), "payload": "x"})["state"] == "refused"
        state = "refused"
    else:
        launcher, child = node.start()
        child.die(1)
        state = "ambiguous"

    for command in ("c-1", "c-2"):
        assert did(send(launcher, command)) == (state, "none", None)
        assert recorded(node, command) == ("none", None)
    assert signals.sent == []


def test_a_never_started_decision_that_meets_a_held_lock_is_uncertain(node, signals) -> None:
    launcher = node.open()
    with try_lock(node.run_dir):
        assert did(send(launcher, "c-1")) == ("ambiguous", "uncertain", None)

    assert did(send(launcher, "c-2")) == ("ambiguous", "none", "c-1")
    assert did(send(launcher, "c-1")) == ("ambiguous", "uncertain", None)


def test_a_second_id_waits_for_the_first_ones_effect(node, signals) -> None:
    launcher, child = node.live()
    launcher.serial = Watched()
    answers: list[dict] = []
    second = threading.Thread(target=lambda: answers.append(send(launcher, "c-2")), daemon=True)

    def send_a_second() -> None:
        second.start()
        wait_for_event(
            lambda: bool(answers) or launcher.serial.waiting.is_set() or None,
            what="the second id to be answered or to wait",
        )

    signals.before = send_a_second
    assert did(send(launcher, "c-1")) == ("live", "signalled", None)
    second.join(wait_bound())

    assert [did(answer)[1:] for answer in answers] == [("none", "c-1")]
    assert signals.sent == sent_to(child.pid)


@pytest.mark.parametrize("kept", [False, True], ids=["put-back", "disk-gone"])
@pytest.mark.parametrize("step", ["sync record", "rename", "sync directory"])
def test_without_a_durable_begin_nothing_is_done(node, signals, monkeypatch, step: str, kept: bool) -> None:
    launcher, child = node.live()
    disk = Disk(node, signals, monkeypatch)
    disk.failing, disk.kept = (step, "begin"), kept

    assert send(launcher) == {"ok": False, "reason": "io_error"}
    assert signals.sent == []

    disk.kept = disk._broken = False
    assert did(send(launcher)) == ("live", "signalled", None)
    assert signals.sent == sent_to(child.pid)


@pytest.mark.parametrize("kept", [False, True], ids=["put-back", "disk-gone"])
@pytest.mark.parametrize("step", ["sync record", "rename", "sync directory"])
def test_an_effect_that_could_not_be_synced_is_never_answered(
    node, signals, monkeypatch, step: str, kept: bool
) -> None:
    launcher, child = node.live()
    disk = Disk(node, signals, monkeypatch)
    disk.failing, disk.kept = (step, "signalled"), kept

    assert send(launcher) == {"ok": False, "reason": "io_error"}

    disk.kept = disk._broken = False
    assert did(send(launcher))[1:] == ("signalled", None)  # it happened: written now (P.7.4)
    assert recorded(node) == ("signalled", None)
    assert signals.sent == sent_to(child.pid)


def test_a_new_launcher_syncs_the_effect_records_it_finds(node, signals, monkeypatch) -> None:
    write_effect(node, "signalled")
    disk = Disk(node, signals, monkeypatch)

    node.open()

    assert str(effect_file(node).parent) in disk.synced and disk.effects in disk.synced


# ---- an id never acts twice -----------------------------------------------------------------------


def test_a_retry_repeats_its_effect_and_never_acts_twice(node, signals) -> None:
    launcher, child = node.live()
    assert did(send(launcher, "c-1")) == ("live", "signalled", None)
    assert did(send(launcher, "c-2")) == ("live", "none", "c-1")
    written = [effect_file(node, c).stat().st_mtime_ns for c in ("c-1", "c-2")]

    assert did(send(launcher, "c-1", "stop")) == ("live", "signalled", None)
    child.engine.kill()  # the signal ended it
    again = node.open()
    for _ in range(2):
        assert did(send(again, "c-1")) == ("ambiguous", "signalled", None)
        assert did(send(again, "c-2", "stop")) == ("ambiguous", "none", "c-1")

    assert signals.sent == sent_to(child.pid)
    assert [effect_file(node, c).stat().st_mtime_ns for c in ("c-1", "c-2")] == written


def test_a_retry_of_a_cancel_repeats_cancelled(node, signals) -> None:
    launcher = node.open()
    for _ in range(2):
        assert did(send(launcher)) == ("cancelled", "cancelled", None)
    assert did(send(node.open())) == ("cancelled", "cancelled", None)


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_begin_alone_is_signalled_again_only_while_the_engine_lives(node, signals, when: str) -> None:
    launcher, child = node.live()

    def die() -> None:
        raise Died

    setattr(signals, when, die)
    with pytest.raises(Died):
        send(launcher)
    setattr(signals, when, lambda: None)
    sent = list(signals.sent)
    assert sent == ([] if when == "before" else sent_to(child.pid))
    assert recorded(node) == ("begin", None)
    if when == "after":
        child.engine.kill()  # the signal ended it

    again = node.open()
    # a `begin` is no stop: the engine that lives is signalled again under its id, the dead one is not
    if when == "before":
        assert signals.sent == sent_to(child.pid) and recorded(node) == ("signalled", None)
        assert child.process.wait(wait_bound()) == -signal.SIGTERM
        child.engine.kill()
    effect = "signalled" if when == "before" else "uncertain"
    assert did(send(again, "c-1")) == ("ambiguous", effect, None)
    assert recorded(node) == (effect, None)
    assert did(send(again, "c-2")) == ("ambiguous", "none", "c-1")
    assert did(send(again, "c-1")) == ("ambiguous", effect, None)
    assert signals.sent == (sent_to(child.pid) if when == "before" else sent)


@pytest.mark.parametrize("where", ["starting", "live", "exited", "cancelled"])
def test_a_begin_alone_is_uncertain_but_at_none_and_of_a_live_engine(node, signals, where: str) -> None:
    if where == "cancelled":
        launcher = node.open()
        assert did(send(launcher, "c-0"))[1] == "cancelled"
    else:
        launcher, child = node.start()
        if where != "starting":
            assert child.engine.start()
        if where == "exited":
            child.run()
            child.end(0)
    write_effect(node, "begin")
    effect = "signalled" if where == "live" else "uncertain"

    assert did(send(launcher)) == (where, effect, None)  # SIGTERM takes the stand-in a moment

    assert recorded(node) == (effect, None)
    assert signals.sent == (sent_to(child.pid) if where == "live" else [])


@pytest.mark.parametrize("held", [False, True], ids=["lock-free", "lock-held"])
def test_a_begin_alone_at_none_finishes_the_never_started_decision(node, signals, held: bool) -> None:
    launcher = node.open()
    write_effect(node, "begin")
    holder = try_lock(node.run_dir) if held else None

    answer = did(send(launcher))

    assert answer == (("ambiguous", "uncertain", None) if held else ("cancelled", "cancelled", None))
    assert recorded(node) == (answer[1], None)
    if holder is not None:
        holder.release()
    assert launcher.handle(start_request())["state"] == answer[0]
    assert node.spawned == [] and signals.sent == []


@pytest.mark.parametrize("other", [{"run": "run-2"}, {"epoch": 2}], ids=["run", "epoch"])
@pytest.mark.parametrize("command", ["c-1", "c-2"])
def test_an_assignment_id_stays_with_the_run_and_epoch_of_its_effects(
    node, signals, other: dict, command: str
) -> None:
    launcher = node.open()
    write_effect(node, "begin")  # no state record says whose the id is
    request = {"verb": "cancel", "run": "run-1", "assignment": "a-1", "epoch": 1, "command": command}

    assert launcher.handle({**request, **other}) == {"ok": False, "reason": "assignment_mismatch"}

    assert recorded(node) == ("begin", None) and ask(launcher)["state"] == "none"
    assert list(effect_file(node).parent.iterdir()) == [effect_file(node)]


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"{",
        codec.canonical_dumps({**OF_A1, "assignment": "a-9", "command": "c-1", "effect": "begin"}),
        codec.canonical_dumps({**OF_A1, "command": "c-9", "effect": "none"}),
    ],
    ids=["empty", "torn", "another-assignment", "another-command"],
)
@pytest.mark.parametrize("command", ["c-1", "c-2"])
def test_an_unreadable_effect_record_lets_nothing_act(node, signals, content: bytes, command: str) -> None:
    launcher, child = node.live()
    effect_file(node).parent.mkdir(parents=True)
    effect_file(node).write_bytes(content)

    assert did(send(launcher, command)) == ("live", "uncertain", None)

    assert effect_file(node).read_bytes() == content and signals.sent == []
    assert list(effect_file(node).parent.iterdir()) == [effect_file(node)]


# ---- the signal -----------------------------------------------------------------------------------


@pytest.mark.parametrize("verb", VERBS)
def test_a_live_engine_is_signalled_through_a_pidfd(node, signals, verb: str) -> None:
    launcher, child = node.live()

    assert did(send(launcher, verb=verb)) == ("live", "signalled", None)

    assert signals.sent == sent_to(child.pid)
    assert child.process.wait(wait_bound()) == -signal.SIGTERM
    child.engine.kill()
    child.status = -signal.SIGTERM
    answer = ask(launcher)
    assert (answer["state"], answer["outcome"], answer["evidence"]) == ("exited", "aborted", "child")


def test_the_start_time_is_read_once_the_pidfd_is_open(node, signals, monkeypatch) -> None:
    launcher, child = node.live()
    order: list[tuple[str, int]] = []
    opened, started = os.pidfd_open, engine_records.proc_start_time

    def pidfd_open(pid: int, *args) -> int:
        order.append(("open", pid))
        return opened(pid, *args)

    def proc_start_time(pid: int) -> int | None:
        order.append(("start time", pid))
        return started(pid)

    monkeypatch.setattr(os, "pidfd_open", pidfd_open)
    monkeypatch.setattr(engine_records, "proc_start_time", proc_start_time)

    assert did(send(launcher))[1] == "signalled"

    assert order == [("open", child.pid), ("start time", child.pid)]


@pytest.mark.parametrize("adopted", [False, True], ids=["child", "adopted"])
def test_a_pid_with_another_start_time_is_never_signalled(node, signals, monkeypatch, adopted: bool) -> None:
    launcher, child = node.live()
    if adopted:
        launcher = node.open()
    start_time = engine_records.proc_start_time(child.pid)
    # the pid is another process's by the time the pidfd is open
    monkeypatch.setattr(engine_records, "proc_start_time", lambda pid: start_time + 1)

    assert did(send(launcher)) == ("live", "uncertain", None)

    assert signals.sent == [] and child.process.poll() is None
    assert child.process.returncode is None and recorded(node) == ("uncertain", None)


@pytest.mark.parametrize(
    "changes",
    [{"start_time": 1}, {"assignment": "a-9"}, {"epoch": 2}, {"marker": MARKER + "x"}, "other-process", None],
    ids=["start-time", "assignment", "epoch", "marker", "other-process", "unreadable"],
)
def test_an_identity_that_does_not_show_the_engine_gets_no_signal(node, signals, changes) -> None:
    launcher, child = node.live()
    other = stand_in()
    try:
        if changes is None:
            Path(engine_records.identity_path(node.run_dir)).write_bytes(b"{")
        elif changes == "other-process":  # a sound identity of a process the launcher did not start
            write_identity(node, child, pid=other.pid, start_time=engine_records.proc_start_time(other.pid))
        else:
            write_identity(node, child, **changes)

        assert did(send(launcher)) == ("live", "uncertain", None)

        assert signals.sent == [] and child.process.poll() is None and other.poll() is None
    finally:
        end_process(other)


def test_a_process_that_is_gone_at_the_signal_is_uncertain(node, signals, monkeypatch) -> None:
    launcher, child = node.live()

    def gone(pid: int, *args) -> int:
        raise ProcessLookupError(errno.ESRCH, "no such process")

    monkeypatch.setattr(os, "pidfd_open", gone)

    assert did(send(launcher)) == ("live", "uncertain", None)
    assert signals.sent == []


# ---- real children --------------------------------------------------------------------------------


def kills(node: Node) -> int:
    return sum(record["record"] == "kill" for record in read_oracle(node.run_dir))


@pytest.mark.parametrize("verb", VERBS)
def test_a_real_engine_is_ended_once_and_aborted(node, children, signals, verb: str) -> None:
    launcher = real_live(node, children)

    assert did(send(launcher, verb=verb)) == ("live", "signalled", None)
    send(launcher, verb=verb)
    send(launcher, "c-2", verb)

    answer = ended(launcher)
    assert (answer["state"], answer["outcome"], answer["evidence"]) == ("exited", "aborted", "child")
    assert signals.sent == sent_to(children.processes[0].pid) and kills(node) == 1


def test_a_real_adopted_engine_is_signalled_once(node, children, signals) -> None:
    real_live(node, children)
    launcher = node.open()

    assert did(send(launcher)) == ("live", "signalled", None)
    send(launcher)
    children.processes[0].wait(wait_bound())

    assert about(ended(launcher)) == ("ambiguous", "no_exit_record")
    assert signals.sent == sent_to(children.processes[0].pid) and kills(node) == 1
