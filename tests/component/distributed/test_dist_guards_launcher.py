"""F.2 rows of the launcher: each scenario passes on the real code and reaches its guard."""

from __future__ import annotations

import os
import signal
from collections import Counter

import pytest

from ralphd.dist.launcher.launcher import Launcher
from ralphd.dist.protocol import authority_dir, engine_records, seam
from ralphd.dist.protocol.authority_dir import AuthorityDir
from ralphd.dist.protocol.durable import write_record
from ralphd.testing.distfake import manifests, nominated
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed.test_dist_launcher_evidence import Node, write_effect

pytestmark = pytest.mark.component


class Died(BaseException):
    """The launcher process ends here; nothing in it handles this."""


class Child:
    """A spawned process: running, or ended with the status given."""

    pid = os.getpid()

    def __init__(self, status: int | None = None) -> None:
        self.status = status

    def poll(self) -> int | None:
        return self.status


@pytest.fixture(autouse=True)
def fresh_hits():
    seam.reset_hits()


def open_launcher(root, spawn) -> Launcher:
    launcher = Launcher(
        run_root=root, engine_command=["engine"], launch_timeout=10, clock=FakeClock(), spawn=spawn
    )
    launcher.open()
    return launcher


@pytest.mark.parametrize("variant", ["no_wal_double_spawn"])
def test_guard_starting_before_spawn(tmp_path, variant: str) -> None:
    """J1: the launcher dies as its spawn returns, before the engine has the run's lock, and the
    worker asks the restarted launcher to start again: the assignment is spawned once."""
    write_record(engine_records.run_root_marker_path(tmp_path), {"identity": "install-1"})
    spawned: Counter[str] = Counter()

    def spawn(argv):
        spawned[engine_records.read_launch_argument(argv[-1])["assignment"]] += 1
        raise Died

    def answer(argv):
        spawned[engine_records.read_launch_argument(argv[-1])["assignment"]] += 1
        return Child()

    request = {"verb": "start", "run": "run-1", "assignment": "a-1", "epoch": 1, "payload": '{"events":1}'}
    first = open_launcher(tmp_path, spawn)
    with pytest.raises(Died):
        first.handle(request)
    first.close()  # its death frees its lock
    assert spawned == {"a-1": 1}

    open_launcher(tmp_path, answer).handle(request)

    assert spawned == {"a-1": 1}, "J1: the assignment was spawned twice"
    assert seam.hits()["starting_before_spawn"] > 0


@pytest.mark.parametrize("variant", ["exit_before_identity"])
def test_guard_unmatched_exit_ambiguous(tmp_path, variant: str) -> None:
    """J5: the engine ends before it has written an identity record; no end is proven."""
    write_record(engine_records.run_root_marker_path(tmp_path), {"identity": "install-1"})
    launcher = open_launcher(tmp_path, lambda argv: Child(1))
    request = {"verb": "start", "run": "run-1", "assignment": "a-1", "epoch": 1, "payload": '{"events":1}'}
    launcher.handle(request)

    answer = launcher.handle({"verb": "query", "run": "run-1", "assignment": "a-1"})

    assert (answer["state"], answer["reason"]) == ("ambiguous", "identity_unmatched"), \
        "J5: an unmatched exit was taken for an end"
    assert seam.hits()["unmatched_exit_ambiguous"] > 0


@pytest.mark.parametrize("variant", ["an_old_commit_after_a_new_number"])
def test_guard_request_bound(tmp_path, variant: str) -> None:
    """J1: the worker asked anew while a request was armed; the `commit` of the old one arrives."""
    write_record(engine_records.run_root_marker_path(tmp_path), {"identity": "install-1"})
    spawned: list = []
    launcher = Launcher(
        run_root=tmp_path, engine_command=["engine"], launch_timeout=10, clock=FakeClock(),
        spawn=lambda argv: spawned.append(argv) or Child(), numbered_starts=True,
    )
    launcher.open()
    about = {"run": "run-1", "assignment": "a-1", "epoch": 1}

    def permit(number: int, state: str) -> None:
        with AuthorityDir(tmp_path).locked() as held:
            held.write(authority_dir.PERMIT, {**about, "number": number, "state": state, "reason": None})

    permit(1, "asked")
    start = {"verb": "start", **about, "payload": '{"events":1}', "number": 1, "stop_timeout_seconds": 30}
    assert launcher.handle(start)["armed"]
    permit(2, "committed")

    with nominated.transition():
        launcher.handle({"verb": "commit", **about, "number": 1})

    assert spawned == [], "J1: an engine was started for a request that had been replaced"
    assert seam.hits()["request_bound"] > 0


def armed_and_committed(tmp_path, spawned: list) -> tuple[Launcher, dict]:
    """A launcher with request 1 armed and its permit ``committed``, and what names the assignment."""
    write_record(engine_records.run_root_marker_path(tmp_path), {"identity": "install-1"})
    launcher = Launcher(
        run_root=tmp_path, engine_command=["engine"], launch_timeout=10, clock=FakeClock(),
        spawn=lambda argv: spawned.append(argv) or Child(), numbered_starts=True,
    )
    launcher.open()
    about = {"run": "run-1", "assignment": "a-1", "epoch": 1}
    with AuthorityDir(tmp_path).locked() as held:
        held.assign(manifests.assignment_frame(1))
        number = held.request("run-1", "a-1")["number"]
    start = {"verb": "start", **about, "payload": '{"events":1}', "number": number, "stop_timeout_seconds": 30}
    assert launcher.handle(start)["armed"]
    with AuthorityDir(tmp_path).locked() as held:
        held.write(authority_dir.PERMIT, {**about, "number": number, "state": "committed", "reason": None})
    return launcher, {**about, "number": number}


@pytest.mark.parametrize("variant", ["a_new_request_after_the_engine_was_started"])
def test_guard_permit_consumed_once(tmp_path, variant: str) -> None:
    """J1: an engine was started; whatever becomes of the launcher, its permit starts nothing more."""
    spawned: list = []
    launcher, about = armed_and_committed(tmp_path, spawned)

    with nominated.transition():
        launcher.handle({"verb": "commit", **about})
    with AuthorityDir(tmp_path).locked() as held:
        anew = held.request("run-1", "a-1")

    assert len(spawned) == 1 and anew is None, \
        "J1: a new request was made for an assignment whose engine had been started"
    assert seam.hits()["permit_consumed_once"] > 0


@pytest.mark.parametrize("variant", ["an_abort_stored_before_the_commit"])
def test_guard_spawn_checks_refusals(tmp_path, variant: str) -> None:
    """J1: an abort is stored while the request is armed, its permit not yet marked; the `commit`
    arrives."""
    spawned: list = []
    launcher, about = armed_and_committed(tmp_path, spawned)
    with AuthorityDir(tmp_path).locked() as held:
        held.refuse(manifests.refusal("abort"))

    with nominated.transition():
        launcher.handle({"verb": "commit", **about})

    assert spawned == [], "J1: an engine was started for a refused assignment"
    assert seam.hits()["spawn_checks_refusals"] > 0


@pytest.mark.parametrize("variant", ["a_launcher_that_died_before_the_signal"])
def test_guard_unfinished_stop_goes_on(tmp_path, monkeypatch, variant: str) -> None:
    """J1: a stop wrote its `begin` and its launcher died before the signal; the engine runs, and
    another launcher starts."""
    node = Node(tmp_path)
    try:
        _, child = node.live()
        write_effect(node, "begin")
        sent: list[int] = []
        sending = signal.pidfd_send_signal
        monkeypatch.setattr(
            signal, "pidfd_send_signal", lambda handle, number, *args: (sent.append(number), sending(handle, number))
        )

        with nominated.transition():
            node.open()

        assert sent == [signal.SIGTERM], "J1: an engine that an unfinished stop had not reached was left running"
        assert seam.hits()["unfinished_stop_goes_on"] > 0
    finally:
        node.close()
