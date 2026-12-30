"""Every phase of a delayed trim has an end that neither appends nor committed positions move on without
bound: a trim is installed while both go on, in turns that are bounded by what the buffer held at the
start. A turn here is one step of the trim; what goes on comes after each step, so nothing is timed.
"""

from __future__ import annotations

import asyncio
import errno
import os
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.worker.records import WorkerRecords
from tests.component.distributed.test_dist_worker_buffer_facts import RUN, event, line
from tests.component.distributed.test_dist_worker_trim_pace import (
    FIRST,
    STEP,
    Unsynced,
    buffer_of,
    encoded,
    padded,
    settled,
)

pytestmark = pytest.mark.component

COPIED = 128 * 1024  # what a trim reads or copies in one step
HELD = 2400  # events at the start, more than 2 MiB
LONG = 700  # what each line here is longer by, so that a step holds few of them


def events_from(seq: int, count: int) -> list[dict]:
    return [padded(one, LONG) for one in range(seq, seq + count)]


PER_STEP = COPIED // len(encoded(events_from(FIRST, 1))) + 1  # the events that fill a step


class Stream:
    """A worker with a long buffer, and what goes on between the steps of its delayed trim until a trim
    is in place: `appends` events of the same run, and a committed position `moves` events further."""

    def __init__(self, root: Path, *, turns: int, appends: int, moves: int = 0) -> None:
        self.root, self.bound, self.appends, self.moves = root, turns, appends, moves
        self.all = events_from(FIRST, HELD)
        self.fs = Unsynced()
        self.steps: list[tuple[int, int]] = []  # bytes read and written in each
        self.installed: int | None = None  # after how many steps
        self.position = 0
        self.others = 0  # events of another run that were buffered meanwhile
        self.seen: list[int] = []  # of those, after each step before the trim was in place
        self.appending = False

    async def start(self, position: int) -> None:
        self.records, self.path = await buffer_of(self.root, self.all, fs=self.fs)
        self.size = self.path.stat().st_size
        assert self.size > 2 * 1024 * 1024
        self.position = position
        advance = self.records._trim_step

        def step(path: str, job) -> bool:
            inode = os.stat(self.path).st_ino
            read, written = self.fs.work["bytes_read"], self.fs.work["bytes_written"]
            more = advance(path, job)
            self.steps.append((self.fs.work["bytes_read"] - read, self.fs.work["bytes_written"] - written))
            if self.installed is None:
                if os.stat(self.path).st_ino != inode:
                    self.installed = len(self.steps)
                    self.stayed = self.path.read_bytes()
                elif len(self.steps) < self.bound:  # the stream stops there, so that the test ends
                    self.seen.append(self.others)
                    self.go_on()
            return more

        self.records._trim_step = step
        await self.records.move_watermark(RUN, 1, position)

    def go_on(self) -> None:
        self.appending = True
        for one in events_from(FIRST + len(self.all), self.appends):
            self.records._buffer_event(one)
            self.all.append(one)
        self.appending = False
        if self.moves:
            self.position = min(self.position + self.moves, self.all[-1]["seq"])
            self.records._move_watermark(RUN, 1, self.position, None)

    def check(self) -> None:
        """A trim was installed in time, no step was too long, and every event from the position on is
        there once and in order."""
        assert self.installed is not None and self.installed <= self.bound, len(self.steps)
        assert max(max(step) for step in self.steps) <= STEP, self.steps
        found = self.path.read_bytes()
        cut = len(self.all) - found.count(b"\n")
        assert found == encoded(self.all[cut:])
        assert 0 < cut and self.all[cut]["seq"] <= self.position  # nothing at or above it went
        assert [one.name for one in self.path.parent.iterdir() if one.name.startswith(".")] == []  # no new file
        assert self.records.buffer(RUN, 1) == self.all[cut:]
        assert not self.records.found_unreadable()


@pytest.mark.parametrize("rate", [1, 2, 4], ids=["a_copy_step", "two", "four"])
async def test_a_trim_is_installed_while_its_run_is_appended_to_at_every_turn(tmp_path, rate: int) -> None:
    size = len(encoded(events_from(FIRST, HELD)))
    stream = Stream(tmp_path, turns=6 * size // COPIED, appends=rate * PER_STEP)

    async def another() -> None:
        while stream.installed is None and len(stream.steps) < stream.bound and stream.records._trimming:
            await stream.records.buffer_event(event(stream.others + 1, run="run-2"))
            stream.others += 1
            await asyncio.sleep(0)  # a write that need not wait does not yield by itself

    await stream.start(FIRST + 1300)  # more than half of what is held
    other = asyncio.create_task(another())
    await settled(stream.records)
    await other
    stream.check()
    assert len(stream.all) > HELD + 10 * rate * PER_STEP  # the stream went on all the while
    assert all(one < two for one, two in zip(stream.seen[1:], stream.seen[2:], strict=False)), stream.seen
    assert stream.records.buffer("run-2", 1)[-1] == event(stream.others, run="run-2")


@pytest.mark.parametrize("appends", [0, 1, 3], ids=["none", "a_step", "three_steps"])
async def test_a_trim_is_installed_while_the_watermark_moves_as_fast_as_it_is_measured(tmp_path, appends) -> None:
    size = len(encoded(events_from(FIRST, HELD)))
    # less than half of what is held at first, and always steps ahead of what was measured
    stream = Stream(tmp_path, turns=6 * size // COPIED, appends=appends * PER_STEP, moves=PER_STEP)
    await stream.start(FIRST + 4 * PER_STEP)
    await settled(stream.records)
    stream.check()


async def test_what_is_appended_during_a_copy_is_read_by_no_step_of_it(tmp_path) -> None:
    """The steps copy as many bytes as there were when the copy started, and the appends the others."""
    stream = Stream(tmp_path, turns=100, appends=4 * PER_STEP)
    await stream.start(FIRST + 1300)
    await settled(stream.records)
    stream.check()
    copying = [step for step, (_, written) in enumerate(stream.steps[: stream.installed]) if written]
    meanwhile = encoded(stream.all[-len(copying[1:]) * 4 * PER_STEP :])  # appended before each later copy step
    written = sum(step[1] for step in stream.steps[: stream.installed])
    assert copying and written + len(meanwhile) == len(stream.stayed)


async def test_after_the_last_position_only_the_last_event_stays(tmp_path) -> None:
    """The first trim fixes its end short of the watermark; the next ones follow without a further one."""
    stream = Stream(tmp_path, turns=200, appends=0)
    await stream.start(FIRST + HELD - 1)
    await settled(stream.records)
    assert stream.stayed.count(b"\n") > 1
    assert stream.path.read_bytes() == encoded(stream.all[-1:])


async def test_a_committed_position_that_was_passed_is_reached_after_an_early_end(tmp_path) -> None:
    stream = Stream(tmp_path, turns=200, appends=0)
    await stream.start(FIRST + 1300)
    await settled(stream.records)
    assert stream.stayed.count(b"\n") > HELD - 1300  # the first one ended short of it
    assert stream.path.read_bytes() == encoded(stream.all[1300:])


@pytest.mark.parametrize("appending", [True, False], ids=["by_an_append", "by_a_copy_step"])
async def test_an_error_on_the_new_file_ends_the_trim_and_is_none_of_the_buffer(tmp_path, appending: bool) -> None:
    stream = Stream(tmp_path, turns=100, appends=3)
    failed = []
    real = stream.fs.write

    def failing(fd, data):
        name = os.readlink(f"/proc/self/fd/{fd}")
        new = "/events/" in name and name.endswith(".tmp")
        if new and stream.appending is appending and not failed:
            failed.append(len(stream.steps))
            raise OSError(errno.ENOSPC, "no space left")
        real(fd, data)

    stream.fs.write = failing
    await stream.start(FIRST + 1300)
    await settled(stream.records)
    assert failed and stream.installed is None
    assert stream.path.read_bytes() == encoded(stream.all)  # every append too, once
    assert [one.name for one in stream.path.parent.iterdir()] == [stream.path.name]
    assert not stream.records.found_unreadable()
    assert stream.records.last_buffered(RUN, 1) == stream.all[-1]

    stream.bound = len(stream.steps) + 100
    await stream.records.move_watermark(RUN, 1, FIRST + 1301)
    await settled(stream.records)
    stream.position = FIRST + 1301
    assert stream.path.read_bytes() == encoded(stream.all[1301:])


def long_lines(stream: Stream, sizes: list[int]) -> None:
    """At every turn `stream` appends one line that is longer by the next of `sizes`, around and around,
    and notes the bytes that are read and written beside it, for the trim."""
    stream.copied = []

    def go_on() -> None:
        one = padded(FIRST + len(stream.all), sizes[len(stream.copied) % len(sizes)])
        read, written = stream.fs.work["bytes_read"], stream.fs.work["bytes_written"]
        stream.records._buffer_event(one)
        stream.all.append(one)
        written += len(encoded([one]))
        stream.copied.append((stream.fs.work["bytes_read"] - read, stream.fs.work["bytes_written"] - written))

    stream.go_on = go_on


async def test_a_trim_is_installed_while_one_line_longer_than_a_copy_step_comes_at_every_turn(tmp_path) -> None:
    size = len(encoded(events_from(FIRST, HELD)))
    stream = Stream(tmp_path, turns=6 * size // COPIED, appends=0)
    long_lines(stream, [COPIED + 1000])
    await stream.start(FIRST + 1300)
    await settled(stream.records)
    stream.check()
    assert len(stream.all) > HELD + 10


@pytest.mark.parametrize(
    "sizes",
    [[STEP - 5000], [STEP - 1000], [STEP], [300 * 1024], [1, 300 * 1024], [300 * 1024, 1, 1000]],
    ids=["a_turn", "over_a_turn", "the_limit", "over_the_limit", "short_and_long", "long_and_short"],
)
async def test_a_trim_is_installed_while_one_long_line_comes_at_every_turn(tmp_path, sizes: list[int]) -> None:
    """What an append adds is copied by the appends, whatever the length of its line, and none copies more
    than a step may."""
    size = len(encoded(events_from(FIRST, HELD)))
    stream = Stream(tmp_path, turns=6 * size // COPIED, appends=0)
    long_lines(stream, sizes)
    await stream.start(FIRST + 1300)
    await settled(stream.records)
    stream.check()
    assert len(stream.all) > HELD + 10
    assert max(max(one) for one in stream.copied) <= STEP, stream.copied


@pytest.mark.parametrize("length", [600 * 1024, 1024 * 1024], ids=["600_kib", "1_mib"])
async def test_a_line_of_any_length_is_copied_in_turns_of_its_own(tmp_path, length: int) -> None:
    """One such line after the other, each as soon as the one before is buffered: at no turn of the
    serializer is more copied than a step may, and another run is served between two of them."""
    size = len(encoded(events_from(FIRST, HELD)))
    stream = Stream(tmp_path, turns=6 * size // COPIED, appends=0)
    stream.go_on = lambda: None
    fs, turns, copying = stream.fs, [], []
    others = 0

    def going_on() -> bool:
        return stream.installed is None and len(stream.steps) < stream.bound and bool(stream.records._trimming)

    async def long_ones() -> None:
        copy = stream.records._copy_after

        def counted(path: str, size: int) -> int:
            read, written = fs.work["bytes_read"], fs.work["bytes_written"]
            left = copy(path, size)
            if path == str(stream.path):  # and not the other run's buffer, which no trim copies
                turns.append((fs.work["bytes_read"] - read, fs.work["bytes_written"] - written))
                copying.append((left, others))
            return left

        stream.records._copy_after = counted
        while going_on():
            one = padded(FIRST + len(stream.all), length)
            await stream.records.buffer_event(one)
            stream.all.append(one)

    async def another() -> None:
        nonlocal others
        while going_on():
            await stream.records.buffer_event(event(others + 1, run="run-2"))
            others += 1
            await asyncio.sleep(0)

    await stream.start(FIRST + 1300)
    await asyncio.gather(long_ones(), another())
    await settled(stream.records)
    stream.check()
    assert max(max(one) for one in turns) <= STEP, turns
    waited = [(one, two) for (left, one), (_, two) in zip(copying, copying[1:], strict=False) if left]
    assert len(waited) > 10  # turns that copied on for a line which an earlier one had begun
    assert all(one < two for one, two in waited), waited


async def test_a_burst_of_appends_leaves_the_trim_and_other_runs_their_turns(tmp_path) -> None:
    """Events that are buffered one after the other, with nothing awaited between them, as those of one look
    of the ingestor: a trim that runs meanwhile takes its steps between them, and is in place before they end.
    What is copied for them between two turns of the loop is no more than a step may."""
    stream = Stream(tmp_path, turns=200, appends=0)
    stream.go_on = lambda: None
    await stream.start(FIRST + 1800)  # more than half, also with what comes before the trim's first step
    served = copied = 0
    block: list[int] = []  # the bytes copied for appends since the loop had a turn before
    copy = stream.records._copy_after

    def counted(path: str, size: int) -> int:
        nonlocal copied
        read = stream.fs.work["bytes_read"]
        left = copy(path, size)
        copied += stream.fs.work["bytes_read"] - read
        return left

    stream.records._copy_after = counted

    async def another() -> None:
        nonlocal served, copied
        while stream.installed is None:
            block.append(copied)
            copied = 0
            await stream.records.buffer_event(event(served + 1, run="run-2"))
            served += 1
            await asyncio.sleep(0)

    other = asyncio.create_task(another())
    turn = 0
    for one in events_from(FIRST + HELD, HELD):
        turn += 1
        if turn % 3 == 0:  # as long as one turn copies, between short ones
            one = padded(one["seq"], STEP - 5000)
        await stream.records.buffer_event(one)
        stream.all.append(one)
        if stream.installed is not None:
            break
    assert stream.installed is not None and len(stream.all) < HELD + 200
    assert 0 < max(block) <= STEP, block
    await asyncio.gather(other, settled(stream.records))
    stream.check()
    assert served >= stream.installed - 1


async def test_a_line_that_an_append_finds_damaged_when_it_copies_on_does_not_refuse_it(tmp_path) -> None:
    """The append was durable by then. The trim ends, and the next use finds the buffer unreadable."""
    stream = Stream(tmp_path, turns=100, appends=0)
    stream.go_on = lambda: None
    await stream.start(FIRST + 1300)
    while not any(job.fd is not None for job in stream.records._trims.values()):
        await asyncio.sleep(0)
    copy, left = stream.records._copy_after, []

    def damaged(path: str, size: int) -> int:
        if not left:
            data, one = stream.path.read_bytes(), encoded(stream.all[-1:])
            assert data.count(one) == 1
            left.append(data.replace(one, b"[" + one[1:]))
            stream.path.write_bytes(left[0])
        return copy(path, size)

    stream.records._copy_after = damaged
    await stream.records.buffer_event(padded(FIRST + HELD, 2 * 1024 * 1024))
    await settled(stream.records)
    assert left and stream.installed is None
    assert stream.path.read_bytes() == left[0]
    assert stream.records.found_unreadable(again=False)
    assert [one.name for one in stream.path.parent.iterdir()] == [stream.path.name]
    with pytest.raises(UnreadableRecord):
        await stream.records.buffer_event(padded(FIRST + HELD + 1, 1))
    assert stream.path.read_bytes() == left[0]


# ---- what is appended meanwhile is judged too ------------------------------------------------------------


@pytest.mark.parametrize("wanted", [b"[", b'{"seq":1,'], ids=["no_record", "another_record"])
@pytest.mark.parametrize("which", [0, PER_STEP // 2, PER_STEP - 1], ids=["first", "middle", "last"])
@pytest.mark.parametrize("found_by", ["a_step", "an_append"])
async def test_an_event_appended_during_a_copy_and_damaged_since_stops_the_trim(
    tmp_path, which: int, wanted: bytes, found_by: str
) -> None:
    """A step of the trim finds it where nothing else is appended, and refuses nothing. An append finds it
    where so much is appended at once that the copy gets there, and the next one is refused."""
    stream = Stream(tmp_path, turns=100, appends=PER_STEP)
    left: list[bytes] = []  # the file when it was damaged, or the append was refused
    on = stream.go_on

    def go_on() -> None:
        copying = any(one.name.startswith(".") for one in stream.path.parent.iterdir())
        if left:
            return
        on()
        if not copying:
            return
        one = encoded(stream.all[-PER_STEP:][which : which + 1])
        data = stream.path.read_bytes()
        assert data.count(one) == 1
        left.append(data.replace(one, (wanted + one[1:])[: len(one) - 1] + b"\n"))
        stream.path.write_bytes(left[0])
        if found_by == "an_append":
            with pytest.raises(UnreadableRecord):
                for _ in range(100):
                    on()
            left[0] = stream.path.read_bytes()
            assert left[0].endswith(encoded(stream.all[-1:])) and left[0].count(b"\n") == len(stream.all)

    stream.go_on = go_on
    await stream.start(FIRST + 1300)
    await settled(stream.records)
    assert left and stream.installed is None
    assert stream.path.read_bytes() == left[0]
    assert stream.records.found_unreadable(again=False)
    assert [one.name for one in stream.path.parent.iterdir()] == [stream.path.name]


# ---- the work of a whole drain ---------------------------------------------------------------------------


@pytest.mark.parametrize("appends", [0, 1], ids=["alone", "while_appending"])
@pytest.mark.parametrize("length", [COPIED, 5000], ids=["of_a_step", "short"])
async def test_a_position_after_each_installation_makes_a_drain_no_dearer(tmp_path, length: int, appends: int) -> None:
    """Each trim finds, once it is in place, that the watermark has moved on by some 128 KiB. What each byte
    costs does not grow with the backlog."""
    per_byte = []
    for size in (3 * 1024 * 1024, 12 * 1024 * 1024):
        events = [padded(FIRST + one, length) for one in range(size // length)]
        records, path = await buffer_of(tmp_path / str(size), events, fs=(fs := Unsynced()))
        enough = 3 * len(events) // 2
        position, moved, installed = FIRST, 0, 0

        def move() -> None:
            nonlocal position, moved
            if appends and len(events) < enough:
                for _ in range(max(1, COPIED // length // 2)):
                    events.append(padded(FIRST + len(events), length))
                    records._buffer_event(events[-1])
            position, moved = min(position + max(1, COPIED // length), events[-1]["seq"]), moved + 1
            records._move_watermark(RUN, 1, position, None)

        def step(path_: str, job) -> bool:
            nonlocal installed
            inode = os.stat(path).st_ino
            more = advance(path_, job)
            if os.stat(path).st_ino != inode:
                installed += 1
                move()  # before the trim's next step
            return more

        advance, records._trim_step = records._trim_step, step
        before = fs.work["bytes_read"] + fs.work["bytes_written"]
        while position < events[-1]["seq"]:
            move()  # where none is due
            await settled(records)
        assert path.read_bytes() == encoded(events[-1:])
        work = fs.work["bytes_read"] + fs.work["bytes_written"] - before
        per_byte.append(work / len(encoded(events)))
        assert installed > 2 and moved > installed
    assert per_byte[1] <= 1.5 * per_byte[0], per_byte
