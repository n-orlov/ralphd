"""The last line that a delayed trim copies is the last event that was appended, field for field. A record
that can be read, of the same seq, but another one stops the trim as a damaged line does.
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec
from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.worker.records import _Trim
from ralphd.testing.distfake.counting import passes
from tests.component.distributed.test_dist_worker_trim_pace import encoded, padded, settled
from tests.component.distributed.test_dist_worker_trim_pace_ends import (
    BELOW,
    PASSES,
    TURN,
    Stream,
    copying_long_lines,
    damaged,
    refused_and_untouched,
)

pytestmark = pytest.mark.component

ONE_STEP = 130 * 1024  # a line that the first copy step ends with, so that the next one starts after it
FIELDS = ["device", "inode", "start", "end", "sha256", "chain"]  # all that says nothing of a line's place


def last_line(stream: Stream) -> int:
    """Where the last line of the buffer starts."""
    return stream.path.read_bytes().rindex(b"\n", 0, -1) + 1


def up_to_the_last_line(stream: Stream, job: _Trim) -> None:
    """Let steps copy all that stays before the last line, which none has judged yet then."""
    at = last_line(stream)
    stream.step_until(job, at, "the last line is next")
    assert job.at - job.of.gone == at and not job.carry and stream.installed is None


def another_record(stream: Stream, field: str, *, near_end: bool = False) -> bytes:
    """Change one byte of `field` in the last line so that it is a canonical record of the same seq still."""
    data = stream.path.read_bytes()
    start = last_line(stream)
    value = data.index(f'"{field}":'.encode(), start) + len(field) + 3
    if data[value : value + 1] == b'"':
        where = data.index(b'"', value + 1) - 1 if near_end else value + 1
    else:
        where = min(at for at in (data.find(b",", value), data.find(b"}", value)) if at >= 0) - 1
    left = damaged(stream, where, b"7" if data[where : where + 1] != b"7" else b"8")
    before, after = codec.decode_canonical(data[start:-1]), codec.decode_canonical(left[start:-1])
    assert before["seq"] == after["seq"] and before != after
    return left


def by_steps(stream: Stream, job: _Trim) -> None:
    for _ in passes(PASSES, "a step has judged the last line"):
        if not stream.records._trim_step(str(stream.path), job):
            return


async def refused(stream: Stream, job: _Trim, found_by: str, left: bytes) -> None:
    inode = stream.path.stat().st_ino
    with pytest.raises(UnreadableRecord):
        if found_by == "a_step":
            by_steps(stream, job)
        else:
            length = 1 if found_by == "a_short_append" else 600 * 1024
            await stream.records.buffer_event(padded(stream.all[-1]["seq"] + 1, length))
    refused_and_untouched(stream, left)
    assert stream.path.stat().st_ino == inode
    stream.resumed()
    stream.gate.set()
    await settled(stream.records)
    refused_and_untouched(stream, left)


FOUND_BY = ["a_step", "a_short_append", "a_long_append"]


@pytest.mark.parametrize("found_by", FOUND_BY)
@pytest.mark.parametrize("field", FIELDS)
async def test_another_record_of_the_same_seq_in_place_of_the_last_one_stops_the_trim(
    tmp_path, field: str, found_by: str
) -> None:
    stream, job = await copying_long_lines(tmp_path, [ONE_STEP, 5000])
    up_to_the_last_line(stream, job)
    await refused(stream, job, found_by, another_record(stream, field))


@pytest.mark.parametrize("found_by", FOUND_BY)
async def test_the_last_record_as_it_was_appended_is_trimmed_to(tmp_path, found_by: str) -> None:
    stream, job = await copying_long_lines(tmp_path, [ONE_STEP, 5000])
    up_to_the_last_line(stream, job)
    if found_by == "a_step":
        by_steps(stream, job)
    else:
        one = padded(stream.all[-1]["seq"] + 1, 1 if found_by == "a_short_append" else 600 * 1024)
        await stream.records.buffer_event(one)
        stream.all.append(one)
    assert stream.installed is not None
    stream.resumed()
    stream.gate.set()
    await settled(stream.records)
    stream.check()
    assert stream.path.read_bytes() == encoded(stream.all[BELOW:])


@pytest.mark.parametrize("found_by", FOUND_BY)
async def test_an_event_appended_during_the_copy_is_the_one_that_is_compared(tmp_path, found_by: str) -> None:
    stream, job = await copying_long_lines(tmp_path, [5000, ONE_STEP])  # the last one here does not stay the last
    one = padded(stream.all[-1]["seq"] + 1, 2000)
    await stream.records.buffer_event(one)
    stream.all.append(one)
    up_to_the_last_line(stream, job)
    await refused(stream, job, found_by, another_record(stream, "chain"))


@pytest.mark.parametrize("found_by", ["a_step", "a_long_append"])
async def test_a_last_record_of_some_turns_is_compared_whole(tmp_path, found_by: str) -> None:
    """The byte that is changed is one that no turn has read yet, of a line that a turn has begun."""
    stream, job = await copying_long_lines(tmp_path, [ONE_STEP, 3 * TURN])
    for _ in passes(PASSES, "the last line is begun"):
        if job.carry:
            break
        assert stream.records._trim_step(str(stream.path), job)
    assert stream.installed is None
    left = another_record(stream, "device", near_end=True)
    await refused(stream, job, found_by, left)
