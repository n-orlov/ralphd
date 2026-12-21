"""The fake engine's command inbox, `note` counter and response barrier (Decision 10).

Commands go in through `engine_records.send_command`, to an engine stepped in process on a fake clock
or run as a child process.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys

import pytest

from ralphd.dist.protocol import codec, engine_records
from ralphd.dist.protocol.durable import UnreadableRecord, read_record
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.engine import (
    EXIT_FINISHED,
    FakeEngine,
    ScriptError,
    barrier_reached,
    barrier_release_path,
    oracle_path,
    parse_script,
    read_counter,
    read_oracle,
    release_barrier,
)
from tests.event_wait import wait_bound, wait_for_event

pytestmark = pytest.mark.component

HELD = '{"events":2,"hold_at":1}'  # waits in its hold until a `release` command
BARRIER = '{"events":2,"hold_at":1,"note_barrier":true}'


def make_engine(run_dir, payload: str = HELD, *, epoch: int = 1, assignment: str = "a-1", **kwargs):
    kwargs.setdefault("clock", FakeClock())
    engine = FakeEngine(run_dir, assignment=assignment, epoch=epoch, marker="root-1", payload=payload, **kwargs)
    assert engine.start()
    return engine


def drive(engine: FakeEngine) -> None:
    """Step until there is nothing to do now."""
    while engine.step():
        pass


def send(run_dir, command: str, kind: str = "note", *, assignment="a-1", epoch=1, inbox=1) -> None:
    engine_records.send_command(
        run_dir, inbox=inbox, command=command, assignment=assignment, epoch=epoch, kind=kind
    )


def answer(run_dir, command: str, epoch: int = 1) -> tuple | None:
    """(answer, result) of the reply to `command`, or None without one."""
    reply = read_record(engine_records.reply_path(run_dir, epoch, command), engine_records.REPLY_FIELDS)
    if reply is None:
        return None
    assert (reply["command"], reply["epoch"]) == (command, epoch)
    return reply["answer"], codec.decode(reply["result"])


def applied(run_dir) -> list[tuple[str, str]]:
    return [(r["command"], r["kind"]) for r in read_oracle(run_dir) if r["record"] == "command"]


def exited(run_dir) -> bool:
    record = read_record(engine_records.identity_path(run_dir), engine_records.IDENTITY_FIELDS)
    return record["exit"] is not None


# ---- the note counter -----------------------------------------------------------------------------


def test_each_note_adds_one_to_the_counter_returns_it_and_is_recorded_with_its_id(tmp_path) -> None:
    engine = make_engine(tmp_path)
    drive(engine)
    assert read_counter(tmp_path) == 0

    commands = ["c-1", "../any/id", "c-3"]
    for count, command in enumerate(commands, start=1):
        send(tmp_path, command)
        drive(engine)
        assert answer(tmp_path, command) == ("ok", count)
        assert read_counter(tmp_path) == count
    send(tmp_path, "c-4", "release")
    drive(engine)

    assert engine.done and read_counter(tmp_path) == 3
    assert applied(tmp_path) == [*((command, "note") for command in commands), ("c-4", "release")]


class Killed(BaseException):
    """Stands for a SIGKILL at a file operation: no code of the engine's runs after it but `finally`."""


def killed_at(monkeypatch, engine: FakeEngine, cut: int, *, torn: bool) -> bool:
    """Step `engine`, dead from its `cut`-th write, fsync or rename on; `torn`: half that write lands.

    False when the step takes fewer operations than that.
    """
    calls = 0

    def dying(name: str):
        real = getattr(os, name)

        def call(*args):
            nonlocal calls
            calls += 1
            if calls < cut:
                return real(*args)
            if torn and calls == cut and name == "write":
                real(args[0], bytes(args[1])[: len(args[1]) // 2])
            raise Killed

        return call

    with monkeypatch.context() as patch:
        for name in ("write", "fsync", "rename"):
            patch.setattr(os, name, dying(name))
        try:
            engine.step()
        except Killed:
            return True
    return False


@pytest.mark.parametrize("torn", [False, True])
@pytest.mark.parametrize("kind, payload", [("note", HELD), ("note", BARRIER), ("release", HELD)])
def test_a_kill_at_any_write_leaves_no_applied_command_without_its_durable_id(
    tmp_path, monkeypatch, kind: str, payload: str, torn: bool
) -> None:
    seen = set()
    for cut in range(1, 100):
        run_dir = tmp_path / str(cut)
        engine = make_engine(run_dir, payload)
        send(run_dir, "c-1")  # one applied and answered before
        release_barrier(run_dir, 1, "c-1")
        drive(engine)
        send(run_dir, "c-2", kind)
        died = killed_at(monkeypatch, engine, cut, torn=torn)

        ids = applied(run_dir)
        assert ids in ([("c-1", "note")], [("c-1", "note"), ("c-2", kind)])
        assert read_counter(run_dir) == [k for _, k in ids].count("note")
        recorded = ("c-2", kind) in ids
        reached, reply = barrier_reached(run_dir, 1, "c-2"), answer(run_dir, "c-2")
        if engine.released or reached is not None or reply is not None:
            assert recorded
        seen.add((recorded, reply is not None))

        engine.kill()  # the record of the kill changes nothing the file said before
        assert applied(run_dir) == ids
        later = make_engine(run_dir, epoch=2, assignment="a-2")
        send(run_dir, "c-3", assignment="a-2", epoch=2, inbox=2)
        drive(later)
        assert answer(run_dir, "c-3", epoch=2) == ("ok", read_counter(run_dir))
        assert applied(run_dir) == [*ids, ("c-3", "note")]
        assert read_counter(run_dir) == [k for _, k in ids].count("note") + 1
        later.kill()
        if not died:
            break
    assert not died  # every operation of the step was a cut
    assert {(False, False), (True, False)} <= seen


def test_a_note_sent_again_is_not_applied_again(tmp_path) -> None:
    engine = make_engine(tmp_path)
    send(tmp_path, "c-1")
    drive(engine)
    send(tmp_path, "c-1")
    drive(engine)
    assert read_counter(tmp_path) == 1 and applied(tmp_path) == [("c-1", "note")]


def test_the_counter_is_the_runs_and_outlives_an_engine(tmp_path) -> None:
    first = make_engine(tmp_path, '{"events":0,"hold_at":0}')
    send(tmp_path, "c-1")
    drive(first)
    send(tmp_path, "c-2", "release")
    drive(first)
    assert first.done

    second = make_engine(tmp_path, '{"events":0,"hold_at":0}', epoch=2, assignment="a-2")
    send(tmp_path, "c-3", assignment="a-2", epoch=2, inbox=2)
    drive(second)
    assert answer(tmp_path, "c-3", epoch=2) == ("ok", 2)


def test_a_counter_that_lost_a_note_is_never_taken_for_a_lower_count(tmp_path) -> None:
    engine = make_engine(tmp_path)
    send(tmp_path, "c-1")
    drive(engine)
    send(tmp_path, "c-2")
    drive(engine)
    with open(oracle_path(tmp_path), "rb") as handle:
        lines = handle.read().splitlines(keepends=True)
    with open(oracle_path(tmp_path), "wb") as handle:
        handle.writelines(line for line in lines if b'"c-1"' not in line)

    with pytest.raises(UnreadableRecord):
        read_counter(tmp_path)
    send(tmp_path, "c-3")
    with pytest.raises(UnreadableRecord):
        drive(engine)
    assert answer(tmp_path, "c-3") is None and applied(tmp_path) == [("c-2", "note")]
    engine.kill()


# ---- what the engine refuses ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "bound, word",
    [({"assignment": "a-2"}, "other_assignment"), ({"epoch": 2}, "other_epoch")],
)
def test_a_note_bound_elsewhere_is_refused_with_no_effect(tmp_path, bound: dict, word: str) -> None:
    engine = make_engine(tmp_path, BARRIER)
    drive(engine)
    send(tmp_path, "c-1", **bound)
    drive(engine)

    assert answer(tmp_path, "c-1") == ("refused", word)
    assert read_counter(tmp_path) == 0 and applied(tmp_path) == []
    assert not engine.at_barrier and barrier_reached(tmp_path, 1, "c-1") is None
    engine.kill()


def test_a_note_in_another_epochs_inbox_is_not_taken(tmp_path) -> None:
    engine = make_engine(tmp_path)
    send(tmp_path, "c-1", epoch=2, inbox=2)
    drive(engine)
    assert answer(tmp_path, "c-1") is None and answer(tmp_path, "c-1", epoch=2) is None
    assert read_counter(tmp_path) == 0
    engine.kill()


def test_a_note_sent_after_the_exit_record_is_neither_applied_nor_answered(tmp_path) -> None:
    engine = make_engine(tmp_path, '{"events":1}')
    drive(engine)
    assert exited(tmp_path)

    send(tmp_path, "c-1")
    assert not engine.step()
    assert answer(tmp_path, "c-1") is None
    assert read_counter(tmp_path) == 0 and applied(tmp_path) == []


def test_a_note_waiting_at_the_last_event_is_applied_before_the_exit_record(tmp_path) -> None:
    engine = make_engine(tmp_path, '{"events":1}')
    assert engine.step()  # the only event
    send(tmp_path, "c-1")
    drive(engine)

    assert answer(tmp_path, "c-1") == ("ok", 1)
    records = [r["record"] for r in read_oracle(tmp_path)]
    assert records.index("command") < records.index("exit")


# ---- the response barrier -------------------------------------------------------------------------


def test_the_barrier_marks_itself_reached_before_its_release_and_holds_the_reply_back(tmp_path) -> None:
    engine = make_engine(tmp_path, BARRIER)
    drive(engine)
    assert barrier_reached(tmp_path, 1, "c-1") is None
    send(tmp_path, "c-1")
    drive(engine)

    assert engine.at_barrier
    assert barrier_reached(tmp_path, 1, "c-1") == {
        "command": "c-1", "assignment": "a-1", "epoch": 1, "count": 1,
    }
    assert read_counter(tmp_path) == 1 and applied(tmp_path) == [("c-1", "note")]
    assert answer(tmp_path, "c-1") is None
    send(tmp_path, "c-2", "release")  # nothing else moves either
    assert not engine.step() and answer(tmp_path, "c-2") is None and not exited(tmp_path)

    release_barrier(tmp_path, 1, "c-1")
    assert engine.step()
    assert answer(tmp_path, "c-1") == ("ok", 1) and not engine.at_barrier
    drive(engine)
    assert engine.done and answer(tmp_path, "c-2") == ("ok", None)
    assert read_counter(tmp_path) == 1


def test_each_note_has_its_own_barrier_and_one_released_early_does_not_stop(tmp_path) -> None:
    engine = make_engine(tmp_path, BARRIER)
    release_barrier(tmp_path, 1, "c-2")
    send(tmp_path, "c-1")
    drive(engine)
    release_barrier(tmp_path, 1, "c-1")
    drive(engine)
    send(tmp_path, "c-2")
    drive(engine)

    assert answer(tmp_path, "c-2") == ("ok", 2) and not engine.at_barrier
    assert barrier_reached(tmp_path, 1, "c-2")["count"] == 2


def test_any_file_at_the_release_path_releases_the_barrier(tmp_path) -> None:
    engine = make_engine(tmp_path, BARRIER)
    send(tmp_path, "c-1")
    drive(engine)
    open(barrier_release_path(tmp_path, 1, "c-1"), "w").close()
    drive(engine)
    assert answer(tmp_path, "c-1") == ("ok", 1)
    engine.kill()


def test_a_release_command_is_not_held_at_the_note_barrier(tmp_path) -> None:
    engine = make_engine(tmp_path, BARRIER)
    drive(engine)
    send(tmp_path, "c-1", "release")
    drive(engine)
    assert engine.done and answer(tmp_path, "c-1") == ("ok", None)


def test_an_engine_killed_at_the_barrier_leaves_an_applied_note_unanswered(tmp_path) -> None:
    engine = make_engine(tmp_path, BARRIER)
    send(tmp_path, "c-1")
    drive(engine)
    engine.kill()
    release_barrier(tmp_path, 1, "c-1")

    assert not engine.at_barrier and not engine.step()
    assert read_counter(tmp_path) == 1 and answer(tmp_path, "c-1") is None


def test_the_async_run_waits_at_the_barrier_for_its_release(tmp_path) -> None:
    async def scenario() -> int:
        clock = FakeClock()
        send(tmp_path, "c-1")
        engine = FakeEngine(
            tmp_path, assignment="a-1", epoch=1, marker="root-1",
            payload='{"events":1,"note_barrier":true}', clock=clock,
        )
        running = asyncio.ensure_future(engine.run())
        while not engine.at_barrier or clock.next_deadline() is None:  # one turn of the loop at a time
            await asyncio.sleep(0)
        assert not running.done() and answer(tmp_path, "c-1") is None
        release_barrier(tmp_path, 1, "c-1")
        clock.advance_to_next_deadline()
        return await running

    assert asyncio.run(scenario()) == EXIT_FINISHED
    assert answer(tmp_path, "c-1") == ("ok", 1) and exited(tmp_path)


@pytest.mark.parametrize("value", ["1", "null", '"true"', "[]"])
def test_a_barrier_that_is_not_true_or_false_is_no_script(value: str) -> None:
    with pytest.raises(ScriptError):
        parse_script('{"events":1,"note_barrier":%s}' % value)


# ---- as a child process ---------------------------------------------------------------------------


def launch(run_dir, payload: str) -> list[str]:
    argument = engine_records.launch_argument(
        run_dir=str(run_dir), assignment="a-1", epoch=1, marker="root-1", payload=payload
    )
    return [sys.executable, "-m", "ralphd.testing.distfake.engine", argument]


def test_a_child_engine_marks_the_barrier_and_replies_once_the_scenario_releases_it(tmp_path) -> None:
    child = subprocess.Popen(launch(tmp_path, BARRIER))
    try:
        send(tmp_path, "c-1")
        marker = wait_for_event(
            lambda: barrier_reached(tmp_path, 1, "c-1"), what="the child's barrier marker"
        )
        assert marker["count"] == read_counter(tmp_path) == 1
        assert child.poll() is None and answer(tmp_path, "c-1") is None

        release_barrier(tmp_path, 1, "c-1")
        send(tmp_path, "c-2", "release")
        assert child.wait(timeout=wait_bound()) == EXIT_FINISHED
    finally:
        child.kill()

    assert answer(tmp_path, "c-1") == ("ok", 1)
    assert applied(tmp_path) == [("c-1", "note"), ("c-2", "release")]


def test_a_child_engine_signalled_at_the_barrier_never_replies(tmp_path) -> None:
    child = subprocess.Popen(launch(tmp_path, BARRIER))
    try:
        send(tmp_path, "c-1")
        wait_for_event(lambda: barrier_reached(tmp_path, 1, "c-1"), what="the child's barrier marker")
        child.send_signal(signal.SIGTERM)
        assert child.wait(timeout=wait_bound()) == -signal.SIGTERM
    finally:
        child.kill()

    assert read_counter(tmp_path) == 1 and answer(tmp_path, "c-1") is None
    assert not exited(tmp_path)


KILLED_AFTER_THE_COUNT = """
import os, signal, sys
from ralphd.testing.distfake import engine

fsync = os.fsync

def fsync_then_die(fd):
    fsync(fd)
    if engine.read_counter(sys.argv[1]):
        os.kill(os.getpid(), signal.SIGKILL)

os.fsync = fsync_then_die
engine.main(sys.argv[2:])
"""


def test_a_child_engine_sigkilled_as_the_count_becomes_durable_leaves_the_notes_id(tmp_path) -> None:
    send(tmp_path, "c-1")
    argument = launch(tmp_path, HELD)[-1]
    child = subprocess.Popen([sys.executable, "-c", KILLED_AFTER_THE_COUNT, str(tmp_path), argument])
    try:
        assert child.wait(timeout=wait_bound()) == -signal.SIGKILL
    finally:
        child.kill()

    assert read_counter(tmp_path) == 1 and applied(tmp_path) == [("c-1", "note")]
    assert answer(tmp_path, "c-1") is None and not exited(tmp_path)
