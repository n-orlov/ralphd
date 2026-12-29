"""A buffer file of more than 64 KiB is trimmed later, in bounded steps of a task of its own, so that
the drain of a backlog reads and writes in proportion to it and no step holds the serializer long.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.serializer import Serializer
from tests.component.distributed.test_dist_worker_buffer_facts import RUN, Watching, event, line

pytestmark = pytest.mark.component

AT_ONCE = 64 * 1024  # the largest buffer file that is trimmed by the ack itself
STEP = 256 * 1024  # what no step of a trim may read, or write, more than
FIRST = 10_000  # so that every seq here has the same width, and every line the same length


async def settled(records: WorkerRecords) -> None:
    """Until no delayed trim runs."""
    while running := getattr(records, "_trimming", None):
        await asyncio.wait(running)


def padded(seq: int, length: int) -> dict:
    """A buffered event whose line is longer by `length` than the usual one."""
    return {**event(seq), "device": "6" * length}


def encoded(events: list[dict]) -> bytes:
    return b"".join(codec.canonical_dumps(one) + b"\n" for one in events)


async def buffer_of(
    root: Path, events: list[dict], *, fs: Watching | None = None, serializer: Serializer | None = None
) -> tuple[WorkerRecords, Path]:
    """A worker that knows its buffer of `events` of `RUN`."""
    (root / "state" / "events").mkdir(parents=True)
    path = Path(WorkerRecords(root / "state")._buffer_path(RUN, 1))
    path.write_bytes(encoded(events))
    records = WorkerRecords(root / "state", serializer=serializer, **({} if fs is None else {"fs": fs}))
    assert records.buffer(RUN, 1)[-1] == events[-1]  # which recovers it
    return records, path


def usual(count: int) -> list[dict]:
    return [event(seq) for seq in range(FIRST, FIRST + count)]


# ---- the work of a whole drain ------------------------------------------------------------------------


class Unsynced(Watching):
    """Counts the syncs and does none: a drain has thousands, and their time is not what is measured."""

    def fsync(self, fd):
        self.work["files_synced"] += 1

    def fsync_dir(self, directory):
        self.work["directories_synced"] += 1


@pytest.mark.parametrize("group", [1, 50])
async def test_the_drain_of_a_backlog_costs_the_same_per_event_at_500_and_4000(tmp_path, group: int) -> None:
    per_event = []
    for count in (500, 4000):
        fs = Unsynced()
        records, path = await buffer_of(tmp_path / str(count), usual(count), fs=fs)
        before = fs.work["bytes_read"] + fs.work["bytes_written"]
        last = FIRST + count - 1
        for position in [*range(FIRST + group - 1, last, group), last]:
            await records.move_watermark(RUN, 1, position)
            await settled(records)
        per_event.append((fs.work["bytes_read"] + fs.work["bytes_written"] - before) / count)
        assert path.read_bytes() == line(last)
        assert [one.name for one in path.parent.iterdir()] == [path.name]
    assert per_event[1] <= 1.5 * per_event[0], per_event


# ---- when -------------------------------------------------------------------------------------------


async def test_a_file_of_at_most_64_kib_is_trimmed_by_the_ack_itself(tmp_path) -> None:
    events = usual(AT_ONCE // len(line(FIRST)))
    records, path = await buffer_of(tmp_path, events)
    assert path.stat().st_size <= AT_ONCE
    await records.move_watermark(RUN, 1, FIRST + 3)
    assert path.read_bytes() == encoded(events[3:])


async def test_a_long_file_is_trimmed_once_half_of_it_lies_below_the_watermark(tmp_path) -> None:
    events = usual(1000)  # lines of one length: half of the bytes are half of the lines
    records, path = await buffer_of(tmp_path, events)
    assert path.stat().st_size > 4 * AT_ONCE
    await records.move_watermark(RUN, 1, FIRST + 499)
    await settled(records)
    assert path.read_bytes() == encoded(events)
    await records.move_watermark(RUN, 1, FIRST + 500)
    await settled(records)  # no further position comes
    assert path.read_bytes() == encoded(events[500:])


async def test_a_last_event_longer_than_half_of_the_file_is_all_that_stays(tmp_path) -> None:
    events = [*usual(300), padded(FIRST + 300, 300_000)]
    records, path = await buffer_of(tmp_path, events)
    assert 2 * len(encoded(events[-1:])) > path.stat().st_size
    await records.move_watermark(RUN, 1, FIRST + 299)
    await settled(records)
    assert path.read_bytes() == encoded(events)  # less than half is below, and more than the last stays
    await records.move_watermark(RUN, 1, FIRST + 300)
    await settled(records)
    assert path.read_bytes() == encoded(events[-1:])
    assert records.buffer(RUN, 1) == events[-1:]


async def test_the_watermark_is_looked_at_again_when_a_trim_is_in_place(tmp_path) -> None:
    events = usual(4000)
    records, path = await buffer_of(tmp_path, events)
    await records.move_watermark(RUN, 1, FIRST + 2100)
    await copying(records, path)
    await records.move_watermark(RUN, 1, FIRST + 3999)  # while the trim copies, and no ack after it
    assert path.read_bytes() == encoded(events)
    await settled(records)
    assert path.read_bytes() == encoded(events[-1:])


# ---- in bounded steps -------------------------------------------------------------------------------


class Stepping(Serializer):
    """Notes the bytes read and written in each turn that a write holds."""

    def __init__(self, fs: Watching) -> None:
        super().__init__()
        self.fs = fs
        self.steps: list[tuple[int, int]] = []

    async def write(self, step):
        def noted():
            read, written = self.fs.work["bytes_read"], self.fs.work["bytes_written"]
            try:
                return step()
            finally:
                self.steps.append((self.fs.work["bytes_read"] - read, self.fs.work["bytes_written"] - written))

        return await super().write(noted)


@pytest.mark.parametrize("position", [1300, 2199])
async def test_no_step_of_a_trim_reads_or_writes_more_than_256_kib(tmp_path, position: int) -> None:
    events = [padded(seq, 700) for seq in range(FIRST, FIRST + 2200)]
    events[1000] = padded(FIRST + 1000, 300_000)  # a line that is longer than a step, below the watermark
    fs = Watching()
    serializer = Stepping(fs)
    records, path = await buffer_of(tmp_path, events, fs=fs, serializer=serializer)
    assert path.stat().st_size > 2 * 1024 * 1024
    read, written = fs.work["bytes_read"], fs.work["bytes_written"]
    await records.move_watermark(RUN, 1, FIRST + position)
    await settled(records)
    assert path.read_bytes() == encoded(events[position:])
    assert max(max(step) for step in serializer.steps) <= STEP, serializer.steps
    # nothing of it was read or written outside those turns
    assert sum(step[0] for step in serializer.steps) == fs.work["bytes_read"] - read
    assert sum(step[1] for step in serializer.steps) == fs.work["bytes_written"] - written


async def copying(records: WorkerRecords, path: Path) -> None:
    """Until a step of the trim has started the new file, which is not in place yet."""
    for _ in range(10_000):
        if any(one.name != path.name for one in path.parent.iterdir() if one.name.startswith(".")):
            return
        await asyncio.sleep(0)
    raise AssertionError("no trim writes a new file")


async def test_another_run_is_buffered_and_acknowledged_between_two_steps_of_a_trim(tmp_path) -> None:
    events = usual(4000)
    records, path = await buffer_of(tmp_path, events)
    await records.move_watermark(RUN, 1, FIRST + 2100)
    assert path.read_bytes() == encoded(events) and records._trimming  # the ack did not wait for it
    await copying(records, path)

    await records.buffer_event(event(1, run="run-2"))
    await records.buffer_event(event(2, run="run-2"))
    await records.move_watermark("run-2", 1, 2)
    assert records.buffer("run-2", 1) == [event(2, run="run-2")]
    await records.buffer_event(event(FIRST + 4000))  # and the trimmed buffer's own next event
    assert records._trimming and path.read_bytes() == encoded([*events, event(FIRST + 4000)])

    await settled(records)
    assert path.read_bytes() == encoded([*events[2100:], event(FIRST + 4000)])
    assert records.last_buffered(RUN, 1) == event(FIRST + 4000)


async def test_a_scan_waits_for_the_running_step_alone(tmp_path) -> None:
    events = usual(4000)
    records, path = await buffer_of(tmp_path, events)
    await records.move_watermark(RUN, 1, FIRST + 2100)
    await copying(records, path)
    async with records.scan() as scan:
        found = scan.snapshot()
        for _ in range(100):
            await asyncio.sleep(0)
        assert path.read_bytes() == encoded(events)  # no step runs while the scan holds the turn
    assert [one["seq"] for one in found.buffered[RUN, 1]] == list(range(FIRST, FIRST + 4000))
    await settled(records)
    assert path.read_bytes() == encoded(events[2100:])


async def test_a_damaged_line_that_a_trim_would_remove_stops_it_and_holds_outcomes(tmp_path) -> None:
    events = usual(1000)
    records, path = await buffer_of(tmp_path, events)
    damaged = encoded(events).replace(b'"seq":10300', b'"seq":90300')
    path.write_bytes(damaged)
    await records.move_watermark(RUN, 1, FIRST + 800)
    await settled(records)
    assert path.read_bytes() == damaged and [one.name for one in path.parent.iterdir()] == [path.name]
    assert records.found_unreadable()


def damage(path: Path, seq: int, wanted: bytes | None = None) -> bytes:
    """Write another seq over the one of the line of `seq`, or `wanted` over the line; the whole file then."""
    found, wanted = line(seq), wanted or line(seq).replace(b'"seq":1', b'"seq":9')
    data = path.read_bytes()
    assert data.count(found) == 1 and wanted != found
    path.write_bytes(data.replace(found, wanted))
    return path.read_bytes()


@pytest.mark.parametrize("seq", [FIRST, FIRST + 300, FIRST + 499])
async def test_a_line_that_an_earlier_ack_passed_is_judged_again_by_the_trim_that_removes_it(tmp_path, seq) -> None:
    events = usual(1000)
    records, path = await buffer_of(tmp_path, events)
    await records.move_watermark(RUN, 1, FIRST + 499)
    await settled(records)
    assert path.read_bytes() == encoded(events)  # less than half of it is below
    damaged = damage(path, seq)
    await records.move_watermark(RUN, 1, FIRST + 501)
    await settled(records)
    assert path.read_bytes() == damaged and [one.name for one in path.parent.iterdir()] == [path.name]
    assert records.found_unreadable()

    path.write_bytes(encoded(events))
    assert not records.found_unreadable()
    await records.move_watermark(RUN, 1, FIRST + 502)
    await settled(records)
    assert path.read_bytes() == encoded(events[502:])


async def test_a_line_damaged_before_a_running_trim_copies_it_stops_that_trim(tmp_path) -> None:
    events = usual(4000)
    records, path = await buffer_of(tmp_path, events)
    await records.move_watermark(RUN, 1, FIRST + 2100)
    await copying(records, path)
    damaged = damage(path, FIRST + 3500)
    await records.move_watermark(RUN, 1, FIRST + 3999)
    await settled(records)
    assert path.read_bytes() == damaged and [one.name for one in path.parent.iterdir()] == [path.name]
    assert records.found_unreadable()


COPIED = 128 * 1024  # what a trim copies in one step


@pytest.mark.parametrize(
    "wanted",
    [
        line(FIRST).replace(b"{", b"[", 1),  # no record
        line(FIRST + 5000),  # not next in order
        encoded([event(FIRST, run="run-2")]),  # of another run
    ],
    ids=["torn", "out_of_order", "other_run"],
)
@pytest.mark.parametrize("where", ["first", "across_two_steps", "in_a_later_step", "last_but_one"])
async def test_a_damaged_line_that_would_stay_stops_the_trim(tmp_path, where: str, wanted: bytes) -> None:
    events = usual(4000)
    size = len(line(FIRST))
    assert len(wanted) == size and COPIED % size
    seq = {
        "first": 2100,
        "across_two_steps": 2100 + COPIED // size,
        "in_a_later_step": 2100 + COPIED // size + 20,
        "last_but_one": 3998,
    }[where]
    records, path = await buffer_of(tmp_path, events)
    damaged = damage(path, FIRST + seq, wanted.replace(b'"seq":10000', b'"seq":%d' % (FIRST + seq)))
    await records.move_watermark(RUN, 1, FIRST + 2100)
    await settled(records)
    assert path.read_bytes() == damaged and [one.name for one in path.parent.iterdir()] == [path.name]
    assert records.found_unreadable()

    path.write_bytes(encoded(events))
    assert not records.found_unreadable()
    await records.move_watermark(RUN, 1, FIRST + 2101)
    await settled(records)
    assert path.read_bytes() == encoded(events[2101:])


@pytest.mark.parametrize("count", [1000, 4000])
@pytest.mark.parametrize("found, wanted", [(b"{", b"["), (b"}\n", b"}}")], ids=["no_record", "no_newline"])
async def test_the_last_ack_keeps_the_last_event_that_can_be_read(tmp_path, count: int, found, wanted) -> None:
    """The last line is damaged after it was buffered, and nothing has read it since."""
    events = usual(count)
    last = FIRST + count - 1
    records, path = await buffer_of(tmp_path, events)
    damaged = damage(path, last, line(last).replace(found, wanted))
    assert len(damaged) == len(encoded(events))
    await records.move_watermark(RUN, 1, last)
    await settled(records)
    assert path.read_bytes() == damaged and [one.name for one in path.parent.iterdir()] == [path.name]
    assert records.found_unreadable(again=False)

    assert records.last_buffered(RUN, 1) == events[-2]  # as after any torn last line
    await records.move_watermark(RUN, 1, last)
    await settled(records)
    assert path.read_bytes() == encoded(events[-2:-1])


@pytest.mark.parametrize("seq", [FIRST + 300, FIRST + 900])  # one that goes and one that stays
@pytest.mark.parametrize("longer", [1, -1])
async def test_a_file_of_another_length_than_was_appended_is_left_as_it_is(tmp_path, seq: int, longer: int) -> None:
    """The lines are ones that can be read: what a trim would cut off by its length is the last event."""
    events = usual(1000)
    records, path = await buffer_of(tmp_path, events)
    device = event(seq)["device"]
    other = {**event(seq), "device": device + "6" if longer > 0 else device[:-1]}
    changed = damage(path, seq, encoded([other]))
    assert len(changed) == len(encoded(events)) + longer
    await records.move_watermark(RUN, 1, FIRST + 501)
    await settled(records)
    assert path.read_bytes() == changed and [one.name for one in path.parent.iterdir()] == [path.name]


# ---- a torn line, and what is left short ---------------------------------------------------------------


@pytest.mark.parametrize("before", [0, 300])
async def test_the_last_ack_leaves_no_torn_line_after_a_long_last_event(tmp_path, before: int) -> None:
    events = [*usual(before), padded(FIRST + before, 70_000)]
    _, path = await buffer_of(tmp_path, events)
    path.write_bytes(encoded(events) + b'{"chain"')
    records = WorkerRecords(tmp_path / "state")
    await records.move_watermark(RUN, 1, FIRST + before)
    await settled(records)
    assert path.read_bytes() == encoded(events[-1:])
    await records.buffer_event(event(FIRST + before + 1))
    assert path.read_bytes() == encoded([events[-1], event(FIRST + before + 1)])


@pytest.mark.parametrize("torn, readable", [(line(FIRST + 1000), True), (b'{"chain"\n{"chain"\n', False)])
async def test_a_torn_line_that_is_none_any_more_stops_the_trim(tmp_path, torn: bytes, readable: bool) -> None:
    """The trim takes off what is torn, never an event that can be read again, nor what a read refuses."""
    events = usual(1000)
    _, path = await buffer_of(tmp_path, events)
    path.write_bytes(encoded(events) + torn.replace(b"{", b"[").replace(b"\n", b" "))
    records = WorkerRecords(tmp_path / "state")
    assert records.last_buffered(RUN, 1) == events[-1]
    path.write_bytes(encoded(events) + torn)
    await records.move_watermark(RUN, 1, FIRST + 600)
    await settled(records)
    assert path.read_bytes() == encoded(events) + torn
    assert [one.name for one in path.parent.iterdir()] == [path.name]
    assert records.found_unreadable() is not readable
    if readable:
        assert records.last_buffered(RUN, 1) == event(FIRST + 1000)


async def test_a_buffer_that_a_trim_made_short_is_trimmed_to_the_watermark_without_a_further_ack(tmp_path) -> None:
    events = usual(1000)
    assert len(encoded(events[800:])) <= AT_ONCE
    during = 0
    for turns in range(20):  # of the event loop before the second position: it comes at every step
        records, path = await buffer_of(tmp_path / str(turns), events)
        await records.move_watermark(RUN, 1, FIRST + 800)
        for _ in range(turns):
            await asyncio.sleep(0)
        during += path.read_bytes() == encoded(events)
        await records.move_watermark(RUN, 1, FIRST + 830)  # less than half of what the trim leaves
        await settled(records)
        assert path.read_bytes() == encoded(events[830:]), turns
    assert 1 < during < 20
