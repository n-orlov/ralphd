"""Every phase of a delayed trim has an end that neither appends nor committed positions move on without
bound: a trim is installed while both go on, in turns that are bounded by what the buffer held at the
start. A turn here is one step of the trim; what goes on comes after each step, so nothing is timed.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.worker.records import WorkerRecords, _Trim
from ralphd.testing.distfake.counting import passes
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
PASSES = 1000  # more than any loop here needs that waits for a state, and any trim has steps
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
        self.stepping = False  # whether a step of the trim is running

    async def start(self, position: int) -> None:
        self.records, self.path = await buffer_of(self.root, self.all, fs=self.fs)
        self.size = self.path.stat().st_size
        assert self.size > 2 * 1024 * 1024
        self.position = position
        advance = self.records._trim_step

        def step(path: str, job) -> bool:
            read, written = self.fs.work["bytes_read"], self.fs.work["bytes_written"]
            self.stepping = True
            more = advance(path, job)
            self.stepping = False
            self.steps.append((self.fs.work["bytes_read"] - read, self.fs.work["bytes_written"] - written))
            assert len(self.steps) <= PASSES, f"{PASSES} steps of a trim, and no end"
            if self.installed is None and len(self.steps) < self.bound:  # the stream stops there, so that the test ends
                self.seen.append(self.others)
                self.go_on()
            return more

        install = self.records._install_trim

        def installing(path: str, held, job) -> None:  # by a step, or before an append
            install(path, held, job)
            if self.installed is None and path == str(self.path):
                self.installed = len(self.steps) + self.stepping  # the step that does it counts
                self.stayed = self.path.read_bytes()

        self.records._trim_step, self.records._install_trim = step, installing
        await self.records.move_watermark(RUN, 1, position)

    def append(self, one: dict) -> None:
        """Buffer `one` as `buffer_event` does, turn after turn."""
        self.append_the_rest(one, None)

    def append_the_rest(self, one: dict, owed: int | None) -> int:
        """Go on with an append of which `owed` bytes are still to be copied for. How many turns copied alone."""
        turns = passes(PASSES, "the event is buffered")
        while owed := self.records._buffer_event(one, owed):
            next(turns)
        return next(turns)

    def step_until(self, job: _Trim, at: int, awaited: str) -> None:
        """Take steps of the trim until its copy has come to the byte `at` of the buffer as it is now."""
        turns, at = passes(PASSES, awaited), at + job.of.gone
        while job.at < at:
            next(turns)
            assert self.records._trims.get(str(self.path)) is job and self.installed is None, f"the end before {awaited}"
            self.records._trim_step(str(self.path), job)

    def go_on(self) -> None:
        self.appending = True
        for one in events_from(FIRST + len(self.all), self.appends):
            self.append(one)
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


# "four" appends more than two steps' worth at every turn, and no more than keeps it within the time of an item
@pytest.mark.parametrize("rate", [1, 2, 2.365], ids=["a_copy_step", "two", "four"])
async def test_a_trim_is_installed_while_its_run_is_appended_to_at_every_turn(tmp_path, rate: float) -> None:
    size = len(encoded(events_from(FIRST, HELD)))
    stream = Stream(tmp_path, turns=6 * size // COPIED, appends=int(rate * PER_STEP))

    async def another() -> None:
        turns = passes(100 * PASSES, "a trim is in place, or has ended")
        while stream.installed is None and len(stream.steps) < stream.bound and stream.records._trimming:
            next(turns)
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


async def test_what_is_appended_during_a_copy_makes_its_steps_copy_no_more(tmp_path) -> None:
    """The steps copy no more than there was when the copy started, whatever the appends add, and every byte
    of the new file is written once."""
    stream = Stream(tmp_path, turns=100, appends=2 * PER_STEP)
    at_start: list[int] = []  # the buffer's length when the copy started
    beside: list[int] = []  # the bytes written by each turn that copied on before an append
    await stream.start(FIRST + 1300)
    copy, above = stream.records._copy_for, stream.records._copy_above

    def counted(path: str, size: int) -> int:
        before, done = stream.fs.work["bytes_written"], stream.installed is not None
        left = copy(path, size)
        if not done:
            beside.append(stream.fs.work["bytes_written"] - before)
        return left

    def started(path: str, held, job) -> None:
        if job.fd is None and not at_start:
            at_start.append(held.size - job.judged.size)
        above(path, held, job)

    stream.records._copy_for, stream.records._copy_above = counted, started
    await settled(stream.records)
    stream.check()
    by_steps = [step[1] for step in stream.steps[: stream.installed] if step[1]]
    assert by_steps and sum(by_steps) <= at_start[0] and len(by_steps) <= at_start[0] // COPIED + 1, by_steps
    assert sum(by_steps) + sum(beside) == len(stream.stayed)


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
    and notes the bytes that each of its turns reads and writes beside it, for the trim."""
    stream.copied = []
    events = 0

    def go_on() -> None:
        nonlocal events
        one = padded(FIRST + len(stream.all), sizes[events % len(sizes)])
        events += 1
        owed = None
        for _ in passes(PASSES, "the event is buffered"):
            read, written = stream.fs.work["bytes_read"], stream.fs.work["bytes_written"]
            owed = stream.records._buffer_event(one, owed)
            written += 0 if owed else len(encoded([one]))
            stream.copied.append((stream.fs.work["bytes_read"] - read, stream.fs.work["bytes_written"] - written))
            if not owed:
                break
        stream.all.append(one)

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
        copy = stream.records._copy_for

        def counted(path: str, size: int) -> int:
            read, written = fs.work["bytes_read"], fs.work["bytes_written"]
            left = copy(path, size)
            if path == str(stream.path):  # and not the other run's buffer, which no trim copies
                turns.append((fs.work["bytes_read"] - read, fs.work["bytes_written"] - written))
                copying.append((left, others))
            return left

        stream.records._copy_for = counted
        rounds = passes(PASSES, "a trim is in place, or has ended")
        while going_on():
            next(rounds)
            one = padded(FIRST + len(stream.all), length)
            await stream.records.buffer_event(one)
            stream.all.append(one)

    async def another() -> None:
        nonlocal others
        rounds = passes(100 * PASSES, "a trim is in place, or has ended")
        while going_on():
            next(rounds)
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
    copy = stream.records._copy_for

    def counted(path: str, size: int) -> int:
        nonlocal copied
        read = stream.fs.work["bytes_read"]
        left = copy(path, size)
        copied += stream.fs.work["bytes_read"] - read
        return left

    stream.records._copy_for = counted

    async def another() -> None:
        nonlocal served, copied
        turns = passes(100 * PASSES, "a trim is in place")
        while stream.installed is None:
            next(turns)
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


async def copying(stream: Stream) -> _Trim:
    """Start a trim of `stream` and hold it once a step has copied a piece: its task takes no further step
    until `resumed`, so that only an append goes on with it."""
    stream.go_on = lambda: None
    await stream.start(FIRST + 1300)
    stream.gate = asyncio.Event()
    write = stream.records.serializer.write
    stream.resumed = lambda: setattr(stream.records.serializer, "write", write)

    async def held_back(step):
        job = stream.records._trims.get(str(stream.path))
        if "_run_trim" in getattr(step, "__qualname__", "") and job is not None and job.fd is not None:
            await stream.gate.wait()
        return await write(step)

    stream.records.serializer.write = held_back
    turns = passes(PASSES, "a trim has its new file open")
    while (job := stream.records._trims.get(str(stream.path))) is None or job.fd is None:
        next(turns)
        await asyncio.sleep(0)
    return job


def refused_and_untouched(stream: Stream, left: bytes) -> None:
    """The append was refused: the buffer holds what it held before, and no trim of it is left."""
    assert stream.path.read_bytes() == left
    assert stream.installed is None and not stream.records._trims
    assert stream.records.found_unreadable(again=False)
    assert [one.name for one in stream.path.parent.iterdir()] == [stream.path.name]  # no new file


def cursor(stream: Stream, job: _Trim) -> int:
    """The index in `stream.all` of the line that the copy stops in, or before."""
    return stream.path.read_bytes()[: job.at - job.of.gone].count(b"\n")


@pytest.mark.parametrize(
    ("damaged", "length"),
    [("begun", 1), ("last_of_the_append", 1)]
    + [(damaged, length) for length in (5000, 200 * 1024) for damaged in ("begun", "next", "last_of_the_append")],
)
async def test_an_append_that_meets_a_damaged_line_on_the_way_is_refused(tmp_path, damaged: str, length: int) -> None:
    """The line was damaged between two steps of the trim, and the append would copy it: the one that comes
    next, whose start the last step may have read, the one after it, and the last one that the append needs."""
    stream = Stream(tmp_path, turns=100, appends=0)
    job = await copying(stream)
    one = padded(FIRST + HELD, length)
    at = cursor(stream, job)
    assert not job.carry  # a step puts no line together from what two of them read
    if damaged == "next":
        at += 1
    elif damaged == "last_of_the_append":
        end = job.at - job.of.gone + len(encoded([one]))
        at = stream.path.read_bytes()[: end - 1].count(b"\n")
    data, wrong = stream.path.read_bytes(), encoded(stream.all[at : at + 1])
    assert data.count(wrong) == 1
    # the end of the line, which no step has read
    left = data.replace(wrong, wrong[:-3] + b"]" + wrong[-2:])
    stream.path.write_bytes(left)

    with pytest.raises(UnreadableRecord):
        await stream.records.buffer_event(one)
    refused_and_untouched(stream, left)
    stream.resumed()
    stream.gate.set()
    await settled(stream.records)
    refused_and_untouched(stream, left)
    with pytest.raises(UnreadableRecord):
        await stream.records.buffer_event(one)
    assert stream.path.read_bytes() == left


TURN = 253_952  # the most of a buffer that one turn reads: a longer line takes some
BELOW = 120  # lines of some 20 KiB, before the ones that stay


async def copying_long_lines(root: Path, lengths: list[int]) -> tuple[Stream, _Trim]:
    """`copying` for a buffer whose lines that stay are longer than usual by `lengths`."""
    stream = Stream(root, turns=200, appends=0)
    stream.all = [padded(FIRST + index, 20 * 1024) for index in range(BELOW)]
    below = len(encoded(stream.all))
    stream.all += [padded(FIRST + BELOW + index, length) for index, length in enumerate(lengths)]
    assert 2 * below > len(encoded(stream.all))
    start, stream.start = stream.start, lambda position: start(FIRST + BELOW)
    return stream, await copying(stream)


@pytest.mark.parametrize("place", ["start", "read_last", "read_next", "end"])
@pytest.mark.parametrize("appended", [1, 300 * 1024], ids=["short", "long"])
@pytest.mark.parametrize("length", [200 * 1024, 500 * 1024], ids=["of_one_turn", "of_some"])
async def test_an_append_judges_a_line_as_the_file_holds_it_by_then(
    tmp_path, length: int, appended: int, place: str
) -> None:
    """What a step has read of a long line, and may have copied, is not taken for what the line is: whichever
    byte of it was damaged since, the append is refused."""
    stream, job = await copying_long_lines(tmp_path, [1000, length, 1000])
    at = stream.path.read_bytes().index(encoded(stream.all[BELOW + 1 : BELOW + 2]))
    stream.step_until(job, at + (TURN if length > TURN else 0), "the copy has come to the line")
    assert bool(job.carry) is (length > TURN)  # a step stopped in the line, or before it
    read = job.at - job.of.gone
    where = {"start": at, "read_last": max(at, read - 1), "read_next": read, "end": at + length}[place]
    left = bytearray(stream.path.read_bytes())
    left[where] = 0xFF
    stream.path.write_bytes(left)

    one = padded(stream.all[-1]["seq"] + 1, appended)
    with pytest.raises(UnreadableRecord):
        await stream.records.buffer_event(one)
    refused_and_untouched(stream, bytes(left))
    stream.resumed()
    stream.gate.set()
    await settled(stream.records)
    refused_and_untouched(stream, bytes(left))


@pytest.mark.parametrize("operation", ["write", "fsync", "close"])
@pytest.mark.parametrize("which", ["first", "next", "last"])
@pytest.mark.parametrize(
    ("length", "before"),
    [(1000, True), (200 * 1024, False), (200 * 1024, True), (500 * 1024, False), (500 * 1024, True)],
    ids=["short", "of_one_turn", "of_one_turn_after_others", "of_some", "of_some_after_others"],
)
async def test_a_failure_on_the_new_file_admits_no_append_after_a_damaged_line_that_was_read(
    tmp_path, length: int, before: bool, which: str, operation: str
) -> None:
    """Every write, sync or close of the new file fails from the append on. The line it reads is judged all
    the same, also where its first turn reads others `before` that line, which can be written; one that it
    never came to is not, as where no trim runs."""
    stream, job = await copying_long_lines(tmp_path, [1000, length, 1000])
    at = stream.path.read_bytes().index(encoded(stream.all[BELOW + 1 : BELOW + 2]))
    # a step more could copy the short line and all after it
    stream.step_until(job, at - (COPIED if before else 0), "the copy has come to the line")
    assert (job.at < job.of.gone + at) is before
    size = len(encoded(stream.all[BELOW + 1 : BELOW + 2]))
    left = bytearray(stream.path.read_bytes())
    left[at + {"first": 1, "next": size // 2, "last": size - 2}[which]] = 0xFF
    stream.path.write_bytes(left)

    def failing(fd, *given, real=getattr(stream.fs, operation), new=job.fd):
        if fd == new:
            raise OSError(errno.ENOSPC, "no space left")
        return real(fd, *given)

    setattr(stream.fs, operation, failing)
    with pytest.raises(UnreadableRecord):
        await stream.records.buffer_event(padded(stream.all[-1]["seq"] + 1, 350 * 1024))
    refused_and_untouched(stream, bytes(left))


@pytest.mark.parametrize("length", [1000, 500 * 1024], ids=["short", "of_some_turns"])
async def test_a_failure_on_the_new_file_between_the_turns_of_an_append_refuses_nothing(tmp_path, length: int) -> None:
    """The trim's own step fails on the new file while an append is copied for in turns: the buffer is well."""
    stream, job = await copying_long_lines(tmp_path, [1000, length, length, 1000])
    one = padded(stream.all[-1]["seq"] + 1, 700 * 1024)
    owed = stream.records._buffer_event(one)
    assert owed
    real = stream.fs.write

    def failing(fd, data):
        if fd == job.fd:
            raise OSError(errno.ENOSPC, "no space left")
        real(fd, data)

    stream.fs.write = failing
    with pytest.raises(OSError, match="no space left"):
        for _ in passes(PASSES, "a step has failed"):
            stream.records._trim_step(str(stream.path), job)
    assert not job.carry and not stream.records._trims
    stream.append_the_rest(one, owed)
    assert stream.path.read_bytes() == encoded([*stream.all, one])
    assert not stream.records.found_unreadable(again=False) and stream.installed is None


LINES = [1000, 400 * 1024, 100 * 1024, 300 * 1024, 1000, 5000]  # what stays


@pytest.mark.parametrize("appended", [1, 600 * 1024], ids=["short", "long"])
@pytest.mark.parametrize("between", [False, True], ids=["alone", "with_steps"])
@pytest.mark.parametrize("written", [None, 0, 1], ids=lambda one: f"written_{one}")
async def test_no_append_goes_through_after_it_read_a_damaged_byte(
    tmp_path, written: int | None, between: bool, appended: int
) -> None:
    """The copy is a number of steps on its way through `LINES`, the line that comes next or the one after it
    is damaged, and all writes on the new file fail but the first `written`. The append meets the first of
    the two, unless the new file fails before that is read, on what a step left to be written. The
    other one refuses it if it read of that. Where the trim takes a step `between` each two turns of the
    append, that may meet it too."""
    for steps in range(4):
        for ahead in (0, 1):
            for place in ("start", "end"):
                case = f"{steps}-{ahead}-{place}"
                stream, job = await copying_long_lines(tmp_path / case, LINES)
                stream.step_until(job, len(encoded(stream.all[:BELOW])) - COPIED, "the copy is near the lines")
                for _ in range(steps):
                    assert stream.records._trim_step(str(stream.path), job)
                wrong = cursor(stream, job) + ahead
                assert wrong < len(stream.all) - 1
                data = bytearray(stream.path.read_bytes())
                at = len(encoded(stream.all[:wrong]))
                # not in the first bytes: a read that looks for the end of a line finds the next one's there
                where = at + (600 if place == "start" else len(encoded(stream.all[wrong : wrong + 1])) - 2)
                data[where] = 0xFF
                stream.path.write_bytes(data)

                reads, writes, new = [], [], job.fd
                before = -(-(len(job.out) - job.wrote) // TURN)  # the writes that come before it reads on
                meets = not ahead and (written is None or before <= written)
                read, write = stream.fs.read_range, stream.fs.write

                def noted(fd, start, stop, read=read, reads=reads):
                    reads.append((start, stop))
                    return read(fd, start, stop)

                def failing(fd, given, write=write, writes=writes, new=new, stream=stream):
                    if fd == new and stream.records._trims:
                        writes.append(len(given))
                        if written is not None and len(writes) > written:
                            raise OSError(errno.ENOSPC, "no space left")
                    write(fd, given)

                stream.fs.write = failing
                one, owed, refused = padded(stream.all[-1]["seq"] + 1, appended), None, False
                for _ in passes(PASSES, "the append has ended"):
                    stream.fs.read_range = noted
                    try:
                        owed = stream.records._buffer_event(one, owed)
                    except UnreadableRecord:
                        refused = True
                        break
                    finally:
                        stream.fs.read_range = read
                    if not owed:
                        break
                    if between:
                        with contextlib.suppress(OSError, UnreadableRecord):  # as `_run_trim`: it ends the trim
                            stream.records._trim_step(str(stream.path), job)
                assert stream.installed is None, case  # a new file has only what was judged
                assert refused or not meets, case
                assert refused or not any(start <= where < stop for start, stop in reads), case
                assert stream.path.read_bytes() == (data if refused else data + encoded([one])), case


PENDING = 1200 * 1024  # a line that is written in some turns after it was judged


async def judged_and_waiting(root: Path, last: bool, written: int) -> tuple[Stream, _Trim, int, int]:
    """A trim held where a line was judged and `written` of its turns are written: where the line starts in the
    buffer, and how far it is written. `last`: it is the buffer's last one."""
    stream, job = await copying_long_lines(root, [1000, PENDING, *([] if last else [1000, 5000])])
    at = len(encoded(stream.all[: BELOW + 1]))
    stream.step_until(job, at + PENDING, "the line is judged")
    assert not job.carry and job.at - job.of.gone == len(encoded(stream.all[: BELOW + 2]))
    turns = passes(PASSES, "so much of the line is written")
    new = Path(job.temp)
    before = len(encoded(stream.all[BELOW : BELOW + 1]))
    while (size := new.stat().st_size - before) < written * TURN:
        next(turns)
        assert stream.records._trim_step(str(stream.path), job)
    assert 0 <= size < PENDING - TURN and job.out and stream.installed is None
    return stream, job, at, at + size


def damaged(stream: Stream, where: int, wanted: bytes) -> bytes:
    data = bytearray(stream.path.read_bytes())
    assert data[where : where + len(wanted)] != wanted
    data[where : where + len(wanted)] = wanted
    stream.path.write_bytes(data)
    return bytes(data)


WAITS = ["to_write", "amid_the_rest", "end"]


@pytest.mark.parametrize("last", [False, True], ids=["amid", "last"])
@pytest.mark.parametrize("written", [1, 2])
@pytest.mark.parametrize(
    ("found_by", "place"),
    [(one, place) for one in ("short", "long") for place in (*WAITS, "written")] + [("a_step", one) for one in WAITS],
)
async def test_a_judged_line_that_waits_to_be_written_is_read_again_before_it_is(
    tmp_path, place: str, written: int, last: bool, found_by: str
) -> None:
    """The line was read whole and judged, a part of it is in the new file and the rest waits. A byte that is
    damaged by then refuses the next append, whatever its length, also where it is in the part that is written:
    the append finishes that line. A step of the trim finds it in what it writes. Nothing is put in place."""
    stream, job, at, done = await judged_and_waiting(tmp_path, last, written)
    end = at + len(encoded(stream.all[BELOW + 1 : BELOW + 2]))
    where = {"to_write": done, "amid_the_rest": (done + end) // 2, "end": end - 2, "written": at + 600}[place]
    left = damaged(stream, where, b"\xff")
    if found_by == "a_step":
        with pytest.raises(UnreadableRecord):
            for _ in passes(PASSES, "a step has met the damage"):
                stream.records._trim_step(str(stream.path), job)
    else:
        one = padded(stream.all[-1]["seq"] + 1, 1 if found_by == "short" else 600 * 1024)
        with pytest.raises(UnreadableRecord):
            await stream.records.buffer_event(one)
    refused_and_untouched(stream, left)
    stream.resumed()
    stream.gate.set()
    await settled(stream.records)
    refused_and_untouched(stream, left)


@pytest.mark.parametrize("how", ["another_record", "cut_short", "made_longer", "read_error"])
async def test_an_append_does_not_finish_a_line_that_the_buffer_does_not_end_with_any_more(tmp_path, how: str) -> None:
    """What waits to be written is the end of the buffer, and the file is not what was read of it: it holds a
    record that can be read but another one, or less, or more, or it cannot be read."""
    stream, job, at, _ = await judged_and_waiting(tmp_path, True, 1)
    data = left = stream.path.read_bytes()
    if how == "another_record":
        field = data.index(b'"start":', at) + len(b'"start":')
        left = damaged(stream, field, b"7" if data[field : field + 1] != b"7" else b"8")
    elif how == "read_error":
        real = stream.fs.read_range

        def failing(fd, start, stop):
            if stop > len(data) - 1000:
                raise OSError(errno.EIO, "unreadable")
            return real(fd, start, stop)

        stream.fs.read_range = failing
    else:
        left = data[:-1] if how == "cut_short" else data + b"{"
        stream.path.write_bytes(left)
    with pytest.raises(UnreadableRecord):
        await stream.records.buffer_event(padded(stream.all[-1]["seq"] + 1, 1))
    refused_and_untouched(stream, left)


@pytest.mark.parametrize("place", ["lines_before", "start", "read_last"])
async def test_an_append_of_some_turns_writes_nothing_that_was_damaged_between_them(tmp_path, place: str) -> None:
    """Its first turn reads short lines and begins a long one. Either is damaged before its next turn."""
    stream, job = await copying_long_lines(tmp_path, [1000, 5000, 5000, PENDING, 1000])
    at = len(encoded(stream.all[: BELOW + 1]))
    stream.step_until(job, at - COPIED, "the copy is near the lines")
    one = padded(stream.all[-1]["seq"] + 1, 600 * 1024)
    begun = len(encoded(stream.all[: BELOW + 3]))
    owed, where = stream.records._buffer_event(one), job.at - job.of.gone
    assert owed and job.carry and job.out and begun < where < begun + PENDING
    left = damaged(stream, {"lines_before": at + 600, "start": begun + 600, "read_last": where - 1}[place], b"\xff")
    with pytest.raises(UnreadableRecord):
        stream.append_the_rest(one, owed)
    refused_and_untouched(stream, left)


@pytest.mark.parametrize("appended", [0, 1, 200 * 1024, 600 * 1024], ids=["alone", "short", "a_turn", "long"])
async def test_what_a_turn_writes_to_the_new_file_it_has_read_from_the_buffer_itself(tmp_path, appended: int) -> None:
    """Lines of many lengths, and an append after each step or none: no turn writes a byte on what another one
    has read, so none that was damaged between two of them."""
    lengths = [1000, PENDING, 5000, 200 * 1024, 300 * 1024, 1000, TURN - 100, TURN + 6000, 5000]
    stream, job = await copying_long_lines(tmp_path, lengths)
    first = len(encoded(stream.all[:BELOW]))
    base, path, turn, written = job.of.gone, str(stream.path), [], []
    size = Path(job.temp).stat().st_size  # what is written of the buffer from `first` on
    read, write = stream.fs.read_range, stream.fs.write

    def reading(fd, start, stop):
        if os.readlink(f"/proc/self/fd/{fd}") == path:
            turn.append((start, stop))
        return read(fd, start, stop)

    def writing(fd, data):
        nonlocal size
        if fd == job.fd:
            at, size = first + size, size + len(data)
            for start, stop in sorted(turn):
                if start <= at:
                    at = max(at, stop)
            assert at >= first + size, (written, turn)
            written.append(len(data))
        write(fd, data)

    stream.fs.read_range, stream.fs.write = reading, writing
    for _ in passes(PASSES, "the trim is in place"):
        turn.clear()
        stream.records._trim_step(path, job)
        if appended and stream.installed is None:
            one, owed = padded(stream.all[-1]["seq"] + 1, appended), None
            for _ in passes(PASSES, "the event is buffered"):
                turn.clear()
                if not (owed := stream.records._buffer_event(one, owed)):
                    break
            stream.all.append(one)
        if stream.installed is not None:
            break
    assert base == 0 and len(written) > 5 and max(written) <= STEP
    stream.fs.read_range, stream.fs.write = read, write
    assert stream.path.read_bytes() == encoded(stream.all[BELOW:])


@pytest.mark.parametrize("last", [False, True], ids=["amid", "last"])
@pytest.mark.parametrize("appended", [1, 600 * 1024], ids=["short", "long"])
async def test_an_append_finishes_a_line_that_waits_to_be_written(tmp_path, appended: int, last: bool) -> None:
    """What waits is as it was judged: the append goes through, and the trim ends with each event once."""
    stream, _, _, _ = await judged_and_waiting(tmp_path, last, 2)
    one = padded(stream.all[-1]["seq"] + 1, appended)
    await stream.records.buffer_event(one)
    stream.all.append(one)
    stream.resumed()
    stream.gate.set()
    await settled(stream.records)
    stream.check()
    assert stream.path.read_bytes() == encoded(stream.all[BELOW:])


@pytest.mark.parametrize("place", ["start", "read_last"])
@pytest.mark.parametrize("phase", ["measuring", "judging", "copying"])
async def test_a_step_judges_a_line_as_the_file_holds_it_by_then(tmp_path, phase: str, place: str) -> None:
    """A step that stops in a line leaves it to the next one, whole: a damage of what it had read stops the
    trim like any other."""
    stream = Stream(tmp_path, turns=100, appends=0)
    left = b""
    looked: list[int] = []  # the end of the last read of a piece of the buffer
    real = stream.fs.read_range

    def noted(fd, start, stop):
        looked.append(stop)
        return real(fd, start, stop)

    stream.fs.read_range = noted

    def go_on() -> None:
        nonlocal left
        job = stream.records._trims.get(str(stream.path))
        if left or job is None or job.of is None:
            return
        now = "measuring" if job.until is None else "copying" if job.fd is not None else "judging"
        front = {"measuring": job.of.below, "judging": job.judged}.get(now)
        if now != phase or (front is not None and not front.lines) or (front is job.judged and len(stream.steps) < 2):
            return
        at = front.size if front is not None else job.at - job.of.gone
        data = bytearray(stream.path.read_bytes())
        data[at if place == "start" else max(at, looked[-1] - 1)] = 0xFF
        left = bytes(data)
        stream.path.write_bytes(left)

    stream.go_on = go_on
    await stream.start(FIRST + 1300)
    await settled(stream.records)
    assert left
    refused_and_untouched(stream, left)


@pytest.mark.parametrize("length", [130 * 1024, 200 * 1024, TURN + 1000, 600 * 1024])
@pytest.mark.parametrize("appended", [0, 1, 300 * 1024], ids=["alone", "short", "long"])
async def test_a_buffer_of_long_lines_is_trimmed_while_events_are_appended_at_every_turn(
    tmp_path, length: int, appended: int
) -> None:
    """A line that an append starts over, because the trim had begun it, is read whole by that append: so the
    trim still ends, no turn is too long and what is copied stays in proportion to what is held."""
    stream = Stream(tmp_path, turns=0, appends=0)
    stream.all = [padded(FIRST + one, length) for one in range(5 * 1024 * 1024 // length)]
    size = len(encoded(stream.all))
    stream.bound = 6 * size // COPIED
    long_lines(stream, [appended])
    if not appended:
        stream.go_on = lambda: None
    await stream.start(FIRST + len(stream.all) * 2 // 3)
    before = stream.fs.work["bytes_read"] + stream.fs.work["bytes_written"]
    await settled(stream.records)
    stream.check()
    assert max(map(max, stream.copied), default=0) <= STEP, stream.copied
    work = stream.fs.work["bytes_read"] + stream.fs.work["bytes_written"] - before
    assert work <= 8 * len(encoded(stream.all)), work / len(encoded(stream.all))


@pytest.mark.parametrize("how", ["read_error", "cut_short", "made_longer"])
async def test_an_append_that_cannot_read_the_buffer_on_the_way_is_refused(tmp_path, how: str) -> None:
    """A read that fails, and a file that is not as long as what was appended to it."""
    stream = Stream(tmp_path, turns=100, appends=0)
    job = await copying(stream)
    data = stream.path.read_bytes()
    # as long as what is left to copy, where the end of the file is what is wrong
    one = padded(FIRST + HELD, 1 if how == "read_error" else 2 * len(data))
    left = data
    if how == "cut_short":
        left = data[: -len(encoded(stream.all[-1:]))]
    elif how == "made_longer":
        left = data + encoded(stream.all[-1:])
    stream.path.write_bytes(left)
    real = stream.fs.read_range
    if how == "read_error":

        def failing(fd, start, stop):
            if start >= job.at - job.of.gone:
                raise OSError(errno.EIO, "unreadable")
            return real(fd, start, stop)

        stream.fs.read_range = failing

    with pytest.raises(UnreadableRecord):
        stream.append(one)
    refused_and_untouched(stream, left)
    stream.fs.read_range = real
    stream.resumed()
    stream.gate.set()
    await settled(stream.records)


@pytest.mark.parametrize("operation", ["write", "fsync", "close"])
async def test_an_append_that_reaches_the_end_installs_the_new_file_or_gives_it_up(tmp_path, operation: str) -> None:
    """What is left to copy is no more than the append adds: the new file takes the buffer's place before the
    event is written. Where that fails on the new file, the event is buffered in the old one."""
    for failing in (False, True):
        stream = Stream(tmp_path / str(failing), turns=100, appends=0)
        job = await copying(stream)
        one = padded(FIRST + HELD, 2 * stream.size)
        real, failed = getattr(stream.fs, operation), []

        def fail(fd, *given, real=real, failed=failed, fs=stream.fs, job=job):
            if fd == job.fd or (operation == "close" and not failed and job.fd is None and job.temp):
                failed.append(fd)
                raise OSError(errno.ENOSPC, "no space left")
            return real(fd, *given)

        if failing:
            setattr(stream.fs, operation, fail)
        turns = stream.append_the_rest(one, None)
        stream.all.append(one)
        assert turns == 0 if failing and operation == "write" else turns > 1  # longer than one turn copies
        setattr(stream.fs, operation, real)
        assert not stream.records.found_unreadable(again=False)
        found = stream.path.read_bytes()
        if failing:
            assert failed and stream.installed is None and found == encoded(stream.all)
        else:
            assert stream.installed is not None and found == stream.stayed + encoded([one])
            assert found == encoded(stream.all[len(stream.all) - found.count(b"\n") :])
        assert [name.name for name in stream.path.parent.iterdir()] == [stream.path.name]
        stream.resumed()
        stream.gate.set()
        await settled(stream.records)
        assert stream.records.buffer(RUN, 1)[-1] == one


# ---- what is appended meanwhile is judged too ------------------------------------------------------------


@pytest.mark.parametrize("wanted", [b"[", b'{"seq":1,'], ids=["no_record", "another_record"])
@pytest.mark.parametrize("which", [0, PER_STEP // 2, PER_STEP - 1], ids=["first", "middle", "last"])
@pytest.mark.parametrize("found_by", ["a_step", "an_append"])
async def test_an_event_appended_during_a_copy_and_damaged_since_stops_the_trim(
    tmp_path, which: int, wanted: bytes, found_by: str
) -> None:
    """A step of the trim finds it where nothing else is appended, and refuses nothing. An append finds it
    where so much is appended at once that the copy gets there, and is refused."""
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
        steps = passes(10 * PASSES, "the trims have ended")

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
            next(steps)
            if os.stat(path).st_ino != inode:
                installed += 1
                move()  # before the trim's next step
            return more

        advance, records._trim_step = records._trim_step, step
        before = fs.work["bytes_read"] + fs.work["bytes_written"]
        rounds = passes(PASSES, "the last event is committed")
        while position < events[-1]["seq"]:
            next(rounds)
            move()  # where none is due
            await settled(records)
        assert path.read_bytes() == encoded(events[-1:])
        work = fs.work["bytes_read"] + fs.work["bytes_written"] - before
        per_byte.append(work / len(encoded(events)))
        assert installed > 2 and moved > installed
    assert per_byte[1] <= 1.5 * per_byte[0], per_byte
