"""An event buffer whose recovery is owed: nothing of it is changed before the looks at its directory
ran, a use rests on the one reading that recovers it, and no outcome goes out until it did.
"""

from __future__ import annotations

import errno
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec
from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.launcher_answers import ScriptedLauncher, reply
from tests.component.distributed.test_dist_worker_buffer_facts import RUN, Link, event, line
from tests.component.distributed.test_dist_worker_buffer_facts_faults import first_effect, torn_and_held
from tests.component.distributed.test_dist_worker_unreadable_faults import worker

pytestmark = pytest.mark.component


def another_run_goes_on(records) -> None:
    records._buffer_event(event(1, run="run-2"))
    records._buffer_event(event(2, run="run-2"))
    assert records.last_buffered("run-2", 1)["seq"] == 2


def read_and_made_durable(ops: list, path: str) -> None:
    """One reading of the buffer at `path`, then its sync, then its directory's, before anything else."""
    wanted = [("read_open", path), ("fsync", path), ("fsync_dir", str(Path(path).parent))]
    at = [ops.index(one) for one in wanted]
    assert at == sorted(at) and ops.count(("read_open", path)) == 1, ops


async def test_a_failed_look_at_the_directory_leaves_a_torn_buffer_as_it_was(tmp_path) -> None:
    clean = await torn_and_held(tmp_path / "clean")
    look = ("lstat", str(Path(clean.path).parent))
    start = len(clean.fs.tried)
    await clean.records.buffer_event(event(3))
    looks = clean.fs.tried[start:].count(look)
    assert looks >= 2  # before the reading, and as part of it
    reading = clean.fs.tried[start:].index(("open_read", clean.path))
    assert look not in clean.fs.tried[start + reading :]

    for nth in range(1, looks + 1):
        world = await torn_and_held(tmp_path / str(nth))
        records, fs, path = world.records, world.fs, Path(world.path)
        held = path.read_bytes()
        fs.fail_once("lstat", str(path.parent), nth, errno.EIO)
        with pytest.raises((OSError, UnreadableRecord)):
            await records.buffer_event(event(3))
        assert fs.failed is not None and path.read_bytes() == held, f"look {nth}"
        assert world.path not in records._held and records.found_unreadable(again=False), f"look {nth}"
        another_run_goes_on(records)

        start = len(fs.tried)
        await records.buffer_event(event(3))
        ops = fs.tried[start:]
        read_and_made_durable(ops[: first_effect(fs.tried, start) - start], world.path)
        assert records.last_buffered(RUN, 1)["seq"] == 3 and not records.found_unreadable(again=False)


OWED = {  # what leaves the buffer owed -> (the operation that fails, of the write)
    "trim_dir_sync": ("fsync_dir", lambda records: records.move_watermark(RUN, 1, 2)),
    "append_part": ("write", lambda records: records.buffer_event(event(4))),
    "append_sync": ("fsync", lambda records: records.buffer_event(event(4))),
}


@pytest.mark.parametrize("use", ["append", "look_up", "trim"])
@pytest.mark.parametrize("owed", OWED)
async def test_one_look_that_finds_nothing_is_no_absence_of_a_directory_that_is_there(
    tmp_path, owed: str, use: str
) -> None:
    """Nothing was moved away: the look at the directory failed, whatever its error says."""
    records, fs = await worker(tmp_path)
    for seq in (1, 2, 3):
        await records.buffer_event(event(seq))
    path = Path(records._buffer_path(RUN, 1))
    step, write = OWED[owed]
    target = str(path.parent) if step == "fsync_dir" else str(path)
    fs.failing = lambda found, where: (found, where) == (step, target)
    with pytest.raises(OSError):
        await write(records)
    fs.failing = lambda found, where: False
    if owed == "append_part":
        with open(path, "ab") as file:
            file.write(line(4)[:40])
    held = path.read_bytes()
    after = [codec.decode(one)["seq"] for one in held.split(b"\n")[:-1]][-1] + 1

    async def attempt() -> None:
        if use == "append":
            await records.buffer_event(event(after))
        elif use == "look_up":
            assert records.last_buffered(RUN, 1)["seq"] == after - 1
        else:
            await records.move_watermark(RUN, 1, 3)

    fs.fail_once("lstat", str(path.parent), 1, errno.ENOENT)
    start = len(fs.tried)
    if use != "look_up":  # that look ends what writes
        with pytest.raises((OSError, UnreadableRecord)):
            await attempt()
        assert fs.failed is not None and path.read_bytes() == held
        assert ("open_read", str(path)) not in fs.tried[start:], "it was not read after the look failed"
        assert str(path) not in records._held and records.found_unreadable(again=False)
        another_run_goes_on(records)
        start = len(fs.tried)
    await attempt()  # a use that only reads recovers the buffer after it, before it uses anything of it
    assert fs.failed is not None
    read_and_made_durable(fs.tried[max(start, fs.failed) :], str(path))
    assert not records.found_unreadable(again=False)


async def reported(root: Path):
    """A link that sent the report of a finished run beside a run with two buffered events."""
    records, fs = await worker(root)
    for number in (1, 2):
        await records.accept(manifests.assignment_frame(number))
    outcome = {"assignment": "a-2", "epoch": 1, "outcome": "succeeded", "evidence": "child", "final": 0}
    await records.finish("a-2", outcome)
    for seq in (1, 2):
        await records.buffer_event(event(seq))
    launcher = ScriptedLauncher()
    launcher.answers("run-2", "a-2", reply("exited", outcome="succeeded", evidence="child"))
    link = Link(records, sent=fs.sent)
    link.session.read_launcher = launcher.query
    await link.welcome()
    (report,) = [frame for frame in link.sent if frame["type"] == "finished"]
    return records, fs, link, report


FAILS = {  # what leaves the buffer of run-1 owed -> (the write that fails, the step, of the directory)
    "trim_write": (lambda records: records.move_watermark(RUN, 1, 2), "write", False),
    "trim_rename": (lambda records: records.move_watermark(RUN, 1, 2), "rename", False),
    "trim_dir_sync": (lambda records: records.move_watermark(RUN, 1, 2), "fsync_dir", True),
    "append_write": (lambda records: records.buffer_event(event(3)), "write", False),
    "append_sync": (lambda records: records.buffer_event(event(3)), "fsync", False),
    "repeat_sync": (lambda records: records.buffer_event(event(2)), "fsync", False),
}


async def fail(records, fs, name: str) -> str:
    write, step, of_directory = FAILS[name]
    path = records._buffer_path(RUN, 1)
    directory = str(Path(path).parent)
    target = directory if of_directory else path
    failed = []
    fs.failing = lambda found, where: (
        found == step
        and (where == target or (where.startswith(directory) and where.endswith(".tmp")))
        and not failed.append(where)
    )
    with pytest.raises(OSError):
        await write(records)
    assert failed
    fs.failing = lambda found, where: False
    return path


@pytest.mark.parametrize("then_a_look_fails", [False, True])
@pytest.mark.parametrize("name", FAILS)
async def test_no_outcome_is_repeated_while_a_buffer_is_owed_its_recovery(
    tmp_path, name: str, then_a_look_fails: bool
) -> None:
    records, fs, link, report = await reported(tmp_path)
    path = await fail(records, fs, name)
    if then_a_look_fails:
        fs.fail_once("lstat", str(Path(path).parent), 1, errno.EIO)
        with pytest.raises((OSError, UnreadableRecord)):
            await records.buffer_event(event(3))
    fs.failing = lambda found, where: (found, where) == ("open_read", path)
    link.sent.clear()
    await link.handle("nack", missing=report["number"])
    await link.session._repeat()
    assert not [frame for frame in link.sent if frame["type"] == "finished"], link.sent
    another_run_goes_on(records)

    fs.failing = lambda found, where: False
    link.sent.clear()
    start = len(fs.tried)
    await link.handle("nack", missing=report["number"])
    assert link.sent == [report]
    ops = fs.tried[start:]
    read_and_made_durable(ops[: ops.index(("sent", "finished"))], path)


@pytest.mark.parametrize("name", FAILS)
async def test_no_first_report_goes_out_while_a_buffer_cannot_be_recovered(tmp_path, name: str) -> None:
    records, fs, link, report = await reported(tmp_path)
    path = await fail(records, fs, name)
    fs.failing = lambda found, where: (found, where) == ("fsync", path)  # it reads, and cannot be synced
    later = Link(records, sent=fs.sent)
    later.session.read_launcher = link.session.read_launcher
    await later.welcome()
    assert not [frame for frame in later.sent if frame["type"] == "finished"], later.sent

    fs.failing = lambda found, where: False
    await later.session.publish()
    assert [frame["tuple"] for frame in later.sent if frame["type"] == "finished"] == [report["tuple"]]


@pytest.mark.parametrize("use", ["send", "trim"])
async def test_one_reading_recovers_an_owed_buffer_and_serves_the_use(tmp_path, use: str) -> None:
    records, fs = await worker(tmp_path)
    await records.accept(manifests.assignment_frame(1))
    for seq in (1, 2, 3):
        await records.buffer_event(event(seq))
    path = records._buffer_path(RUN, 1)
    fs.failing = lambda found, where: (found, where) == ("fsync", path)
    with pytest.raises(OSError):
        await records.buffer_event(event(3))  # a repeat of the last one, whose sync fails
    fs.failing = lambda found, where: False
    start = len(fs.tried)
    if use == "send":
        link = Link(records, sent=fs.sent, window=1)
        await link.welcome()
        assert link.events() == [1]
        ops = fs.tried[start:]
        read_and_made_durable(ops[: ops.index(("sent", "events"))], path)
        await link.ack()
        await link.ack()
        assert link.events() == [1, 2, 3]
    else:
        await records.move_watermark(RUN, 1, 2)
        ops = fs.tried[start:]
        # the trimmed file is the last temporary one: the watermark's comes before it
        read_and_made_durable(ops[: max(at for at, one in enumerate(ops) if one[0] == "create_temp")], path)
        assert [record["seq"] for record in records.buffer(RUN, 1)] == [2, 3]
