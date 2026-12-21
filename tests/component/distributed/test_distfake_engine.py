"""The fake engine's records, events and exit (Decision 10, P.1, P.2 line 4).

The engine runs in process on a real temporary run dir, a fake clock and a filesystem seam that
records the order of its durable steps; the last tests run it as a child process.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import signal
import subprocess
import sys

import pytest

from ralphd.dist.lock import LockState, read_lock, try_lock
from ralphd.dist.protocol import codec, engine_records, seam
from ralphd.dist.protocol.durable import read_record
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.engine import (
    EXIT_BAD_LAUNCH,
    EXIT_FINISHED,
    EXIT_REFUSED,
    FakeEngine,
    ScriptError,
    parse_script,
    read_oracle,
    record_kill,
)
from ralphd.testing.distfake.fs import RecordingFilesystem
from tests.event_wait import wait_bound, wait_for_event

pytestmark = pytest.mark.component

ENGINE = [sys.executable, "-m", "ralphd.testing.distfake.engine"]


def make_engine(run_dir, payload: str, *, clock=None, epoch: int = 1, assignment: str = "a-1", **kwargs):
    return FakeEngine(
        run_dir, assignment=assignment, epoch=epoch, marker="root-1", payload=payload,
        clock=clock or FakeClock(), **kwargs,
    )


def drive(engine: FakeEngine) -> None:
    """Step until there is nothing to do now."""
    while engine.step():
        pass


def identity(run_dir) -> dict:
    return read_record(engine_records.identity_path(run_dir), engine_records.IDENTITY_FIELDS)


def mark(run_dir, epoch: int = 1) -> dict:
    return read_record(engine_records.mark_path(run_dir, epoch), engine_records.MARK_FIELDS)


def source_lines(run_dir, epoch: int = 1) -> list[bytes]:
    with open(engine_records.source_path(run_dir, epoch), "rb") as handle:
        return handle.read().splitlines(keepends=True)


def expected_mark(run_dir, lines: list[bytes], epoch: int = 1) -> dict:
    """The mark for `lines`, computed here from the PRD's words and not with the engine's helper."""
    status = os.stat(engine_records.source_path(run_dir, epoch))
    chain = hashlib.sha256(b"").digest()
    for line in lines:
        chain = hashlib.sha256(chain + line).digest()
    return {
        "device": str(status.st_dev),
        "inode": str(status.st_ino),
        "length": sum(len(line) for line in lines),
        "count": len(lines),
        "chain": chain.hex(),
    }


def steps(fs: RecordingFilesystem, run_dir) -> list[tuple[str, str]]:
    """The seam's steps with each path relative to the run dir; a temporary file as `tmp:<record>`."""

    def name(path: str) -> str:
        relative = os.path.relpath(path, run_dir)
        head, tail = os.path.split(relative)
        if tail.startswith(".") and tail.endswith(".tmp"):
            tail = "tmp:" + tail[1:].rsplit(".", 2)[0]
        return os.path.join(head, tail)

    return [(op.op, name(op.path)) for op in fs.ops]


def replaced(record: str) -> list[tuple[str, str]]:
    """The steps of one atomic replacement of `record`."""
    directory, base = os.path.split(record)
    temp = os.path.join(directory, "tmp:" + base)
    return [
        ("create_temp", temp), ("write", temp), ("fsync", temp), ("close", temp), ("rename", temp),
        ("fsync_dir", directory or "."),
    ]


CREATE_SOURCE = [
    ("make_dir", "events"),
    ("fsync_dir", "."),
    ("fsync_dir", ".."),
    ("create", "events/1.jsonl"),
    ("fsync", "events/1.jsonl"),
    ("fsync_dir", "events"),
    *replaced("events/1.mark"),
]
EMIT = [("write", "events/1.jsonl"), ("fsync", "events/1.jsonl"), *replaced("events/1.mark")]
EXIT = [("close", "events/1.jsonl"), *replaced("identity.json"), ("unlock", ".")]


# ---- the order of the records ---------------------------------------------------------------------


def test_the_records_are_written_in_order_through_the_filesystem_seam(tmp_path) -> None:
    run = str(tmp_path / "run-1")
    fs = RecordingFilesystem()
    engine = make_engine(run, '{"events":2}', fs=fs)

    assert engine.start()
    assert steps(fs, run) == [("lock", "."), *CREATE_SOURCE, *replaced("identity.json")]
    assert engine.step()
    assert steps(fs, run)[-len(EMIT):] == EMIT
    assert engine.step()
    assert engine.step()  # the exit
    assert engine.done and not engine.step()

    assert steps(fs, run) == [
        ("lock", "."), *CREATE_SOURCE, *replaced("identity.json"), *EMIT, *EMIT, *EXIT,
    ]


def test_the_zero_mark_and_the_identity_record_name_the_engine(tmp_path) -> None:
    engine = make_engine(tmp_path, '{"events":1}', epoch=3, assignment="a-7")
    assert engine.start()

    assert source_lines(tmp_path, 3) == []
    zero = mark(tmp_path, 3)
    assert zero == expected_mark(tmp_path, [], 3)
    assert zero["chain"] == engine_records.EMPTY_CHAIN and zero["length"] == zero["count"] == 0
    record = identity(tmp_path)
    assert record == {
        "pid": os.getpid(),
        "start_time": engine_records.proc_start_time(os.getpid()),
        "argv": list(sys.orig_argv),
        "assignment": "a-7",
        "epoch": 3,
        "marker": "root-1",
        "exit": None,
    }
    assert read_lock(tmp_path) is LockState.HELD
    engine.kill()


def test_each_event_writes_the_line_and_then_the_mark_over_it(tmp_path) -> None:
    engine = make_engine(tmp_path, '{"events":3}')
    assert engine.start()
    for count in (1, 2, 3):
        assert engine.step()
        lines = source_lines(tmp_path)
        assert len(lines) == count
        assert codec.decode_canonical(lines[-1][:-1]) == {"assignment": "a-1", "epoch": 1, "n": count}
        assert mark(tmp_path) == expected_mark(tmp_path, lines)
    engine.kill()


@pytest.mark.parametrize("outcome", ["succeeded", "failed"])
def test_the_exit_record_carries_the_final_mark_before_the_lock_is_free(tmp_path, outcome: str) -> None:
    seen: list[tuple[dict, LockState]] = []

    class Watching(RecordingFilesystem):
        def unlock(self, lock) -> None:
            seen.append((identity(tmp_path), read_lock(tmp_path)))
            super().unlock(lock)

    engine = make_engine(tmp_path, '{"events":2,"outcome":"%s"}' % outcome, fs=Watching())
    assert engine.start()
    drive(engine)

    [(record, held)] = seen
    assert held is LockState.HELD
    assert record["exit"] == {"assignment": "a-1", "outcome": outcome, "mark": mark(tmp_path)}
    assert record["exit"]["mark"] == expected_mark(tmp_path, source_lines(tmp_path))
    assert identity(tmp_path) == record
    assert read_lock(tmp_path) is LockState.FREE


def test_disabling_the_guard_writes_the_identity_before_the_source(tmp_path) -> None:
    run = str(tmp_path / "run-1")
    fs = RecordingFilesystem()
    engine = make_engine(run, '{"events":0}', fs=fs)
    seam.reset_hits()

    with seam.disabled("source_before_identity"):
        assert engine.start()

    assert seam.bypassed() == {"source_before_identity": 1}
    assert steps(fs, run) == [("lock", "."), *replaced("identity.json"), *CREATE_SOURCE]
    engine.kill()


# ---- an engine that may not start -----------------------------------------------------------------


def test_a_held_lock_refuses_the_engine_and_nothing_is_written(tmp_path) -> None:
    fs = RecordingFilesystem()
    with try_lock(tmp_path):
        engine = make_engine(tmp_path, '{"events":1}', fs=fs)
        assert not engine.start()
    assert engine.done and not engine.step()
    assert fs.ops == []
    assert not os.path.exists(engine_records.events_dir(tmp_path))
    assert not os.path.exists(engine_records.identity_path(tmp_path))
    assert [r["record"] for r in read_oracle(tmp_path)] == ["start", "lock_refused"]


def test_an_engine_is_never_restarted_over_its_source(tmp_path) -> None:
    first = make_engine(tmp_path, '{"events":2}', pid=1, start_time=5)
    assert first.start()
    drive(first)
    before = (identity(tmp_path), mark(tmp_path), source_lines(tmp_path))

    again = make_engine(tmp_path, '{"events":2}')
    assert not again.start()

    assert again.done
    assert (identity(tmp_path), mark(tmp_path), source_lines(tmp_path)) == before
    assert read_lock(tmp_path) is LockState.FREE
    assert read_oracle(tmp_path)[-1]["record"] == "source_exists"


# ---- scripts --------------------------------------------------------------------------------------


@pytest.mark.parametrize("events", [0, 1, 5])
def test_a_script_without_a_hold_ends(tmp_path, events: int) -> None:
    engine = make_engine(tmp_path, '{"events":%d}' % events)
    assert engine.start()
    drive(engine)
    assert engine.done and not engine.held
    assert identity(tmp_path)["exit"]["mark"]["count"] == events == len(source_lines(tmp_path))


@pytest.mark.parametrize(
    "script, held_at",
    [
        ('{"events":4,"hold_at":2}', 2),
        ('{"events":4,"hold_at":0}', 0),
        ('{"events":4,"hold_at":4}', 4),
        ('{"events":4,"hold_at":1,"during_hold":2}', 3),
    ],
)
def test_a_hold_stops_the_engine_until_it_is_released(tmp_path, script: str, held_at: int) -> None:
    clock = FakeClock()
    engine = make_engine(tmp_path, script, clock=clock)
    assert engine.start()
    drive(engine)

    assert engine.held and not engine.done and engine.count == held_at
    assert read_lock(tmp_path) is LockState.HELD and identity(tmp_path)["exit"] is None
    assert clock.next_deadline() is None  # nothing but a release ends this hold
    engine.release()
    engine.release()
    drive(engine)

    assert engine.done and identity(tmp_path)["exit"]["mark"]["count"] == 4


def test_a_hold_releases_itself_after_its_timeout_on_the_clock(tmp_path) -> None:
    clock = FakeClock()
    engine = make_engine(tmp_path, '{"events":3,"hold_at":1,"hold_timeout":30}', clock=clock)
    assert engine.start()
    drive(engine)
    assert engine.held and clock.next_deadline() == 30

    clock.advance(29)
    assert not engine.step() and engine.held
    clock.advance(1)
    assert engine.released
    drive(engine)

    assert engine.done and identity(tmp_path)["exit"]["mark"]["count"] == 3


def test_the_timeout_runs_from_the_hold_point_while_events_are_still_emitted(tmp_path) -> None:
    clock = FakeClock()
    engine = make_engine(
        tmp_path, '{"events":3,"hold_at":1,"during_hold":2,"hold_timeout":10}', clock=clock
    )
    assert engine.start()
    assert engine.step()
    assert clock.next_deadline() == 10 and not engine.held
    clock.advance(10)
    drive(engine)
    assert engine.done and engine.count == 3


@pytest.mark.parametrize("payload", ['{"events":3,"hold_at":2}', '{"events":3,"hold_at":2,"hold_timeout":5}'])
def test_a_release_before_the_hold_point_leaves_no_hold_and_no_timer(tmp_path, payload: str) -> None:
    clock = FakeClock()
    engine = make_engine(tmp_path, payload, clock=clock)
    assert engine.start()
    engine.release()
    drive(engine)
    assert engine.done and clock.next_deadline() is None


def test_a_release_cancels_the_holds_timer(tmp_path) -> None:
    clock = FakeClock()
    engine = make_engine(tmp_path, '{"events":1,"hold_at":1,"hold_timeout":5}', clock=clock)
    assert engine.start()
    drive(engine)
    engine.release()
    assert clock.next_deadline() is None


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        "[]",
        "{}",
        '{"events":-1}',
        '{"events":2.0}',
        '{"events":"2"}',
        '{"events":2,"hold_at":null}',
        '{"events":2,"hold_at":3}',
        '{"events":2,"hold_at":1,"during_hold":2}',
        '{"events":2,"during_hold":1}',
        '{"events":2,"hold_timeout":1}',
        '{"events":2,"outcome":"done"}',
        '{"events":2,"outcome":[[[1]]]}',
        '{"events":2,"sleep":1}',
    ],
)
def test_what_is_not_a_script_is_refused(payload: str) -> None:
    with pytest.raises(ScriptError):
        parse_script(payload)


# ---- the oracles' records -------------------------------------------------------------------------


def test_the_oracles_read_each_event_per_epoch_with_start_lock_and_exit_times(tmp_path) -> None:
    clock = FakeClock(start=100)
    first = make_engine(tmp_path, '{"events":2,"hold_at":1,"hold_timeout":7}', clock=clock, pid=1, start_time=2)
    assert first.start()
    drive(first)
    clock.advance(7)
    drive(first)
    second = make_engine(tmp_path, '{"events":1}', clock=clock, epoch=2, assignment="a-2")
    assert second.start()
    drive(second)

    records = read_oracle(tmp_path)
    assert [(r["record"], r["epoch"], r["at"]) for r in records] == [
        ("start", 1, 100), ("lock", 1, 100), ("event", 1, 100), ("event", 1, 107), ("exit", 1, 107),
        ("start", 2, 107), ("lock", 2, 107), ("event", 2, 107), ("exit", 2, 107),
    ]
    events = [(r["epoch"], r["seq"], r["content"]) for r in records if r["record"] == "event"]
    assert events == [
        (epoch, codec.decode(line)["n"], codec.decode(line))
        for epoch in (1, 2)
        for line in source_lines(tmp_path, epoch)
    ]


def test_the_oracles_events_survive_a_truncated_source(tmp_path) -> None:
    engine = make_engine(tmp_path, '{"events":2}')
    assert engine.start()
    drive(engine)
    os.truncate(engine_records.source_path(tmp_path, 1), 0)
    assert [r["seq"] for r in read_oracle(tmp_path) if r["record"] == "event"] == [1, 2]


def test_a_killed_engine_frees_the_lock_with_no_exit_record_and_a_kill_time(tmp_path) -> None:
    clock = FakeClock()
    engine = make_engine(tmp_path, '{"events":3,"hold_at":1,"hold_timeout":9}', clock=clock)
    assert engine.start()
    drive(engine)
    clock.advance(4)
    engine.kill()
    engine.kill()

    assert engine.done and not engine.step()
    assert read_lock(tmp_path) is LockState.FREE
    assert identity(tmp_path)["exit"] is None
    assert clock.next_deadline() is None
    assert [(r["record"], r["at"]) for r in read_oracle(tmp_path)][-1] == ("kill", 4)
    assert [r["record"] for r in read_oracle(tmp_path)].count("kill") == 1


def test_a_torn_oracle_line_costs_only_itself(tmp_path) -> None:
    record_kill(tmp_path, assignment="a-1", epoch=1, clock=FakeClock())
    with open(tmp_path / "oracle.jsonl", "ab") as handle:
        handle.write(b'{"record":"ev')
    assert [r["record"] for r in read_oracle(tmp_path)] == ["kill"]
    record_kill(tmp_path, assignment="a-2", epoch=2, clock=FakeClock())
    assert [r["assignment"] for r in read_oracle(tmp_path)] == ["a-1", "a-2"]


# ---- as a child process ---------------------------------------------------------------------------


def launch(run_dir, payload: str) -> list[str]:
    argument = engine_records.launch_argument(
        run_dir=str(run_dir), assignment="a-1", epoch=1, marker="root-1", payload=payload
    )
    return [*ENGINE, argument]


def test_a_child_engine_names_its_own_process_and_ends(tmp_path) -> None:
    argv = launch(tmp_path, '{"events":20,"outcome":"failed"}')
    child = subprocess.Popen(argv)
    try:
        assert child.wait(timeout=wait_bound()) == EXIT_FINISHED
    finally:
        child.kill()

    record = identity(tmp_path)
    assert (record["pid"], record["argv"], record["marker"]) == (child.pid, argv, "root-1")
    assert record["start_time"] > 0
    assert record["exit"] == {
        "assignment": "a-1", "outcome": "failed", "mark": expected_mark(tmp_path, source_lines(tmp_path)),
    }
    assert read_lock(tmp_path) is LockState.FREE


def test_a_child_engine_signalled_in_its_hold_dies_by_the_signal(tmp_path) -> None:
    def at_hold_point() -> bool | None:
        if not os.path.exists(engine_records.identity_path(tmp_path)):
            return None
        return True if mark(tmp_path)["count"] == 1 else None

    child = subprocess.Popen(launch(tmp_path, '{"events":2,"hold_at":1}'))
    try:
        wait_for_event(at_hold_point, what="the child at its hold point")
        assert engine_records.proc_start_time(child.pid) == identity(tmp_path)["start_time"]
        assert read_lock(tmp_path) is LockState.HELD
        child.send_signal(signal.SIGTERM)
        assert child.wait(timeout=wait_bound()) == -signal.SIGTERM
    finally:
        child.kill()

    assert identity(tmp_path)["exit"] is None
    assert read_lock(tmp_path) is LockState.FREE
    assert read_oracle(tmp_path)[-1]["record"] == "kill"


def test_a_child_engine_refuses_a_held_lock_and_a_bad_launch(tmp_path) -> None:
    with try_lock(tmp_path):
        refused = subprocess.run(launch(tmp_path, '{"events":1}'), timeout=wait_bound())
    assert refused.returncode == EXIT_REFUSED

    for argv in ([*ENGINE, "{}"], ENGINE, launch(tmp_path / "other", "{}")):
        bad = subprocess.run(argv, capture_output=True, timeout=wait_bound())
        assert bad.returncode == EXIT_BAD_LAUNCH, bad.stderr
    assert not os.path.exists(tmp_path / "other")


def test_the_async_run_waits_out_a_hold(tmp_path) -> None:
    async def scenario() -> int:
        clock = FakeClock()
        engine = make_engine(tmp_path, '{"events":2,"hold_at":1,"hold_timeout":60}', clock=clock)
        running = asyncio.ensure_future(engine.run())
        while not engine.held:  # one turn of the loop at a time
            await asyncio.sleep(0)
        assert not running.done()
        clock.advance(60)
        return await running

    assert asyncio.run(scenario()) == EXIT_FINISHED
    assert identity(tmp_path)["exit"]["mark"]["count"] == 2
