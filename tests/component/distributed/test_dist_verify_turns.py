"""A long source is verified in steps (PRD C.3): at most 64 KiB of it is read before the link and the
other runs have a turn, what the steps find is what one read finds, no line is buffered before the
source is verified up to its mark, and what changes between two steps is found.

The worker is that of ``test_dist_worker_looks``: the one `serve_forever` wires, on a fake clock. The
sources are written here, long lines with their mark, and the launcher reads their engines as asked.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec, engine_records
from ralphd.dist.protocol.durable import Filesystem, write_record
from ralphd.dist.worker.ingest import CASES, HistoryUnavailable, read_history
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.counting import passes
from ralphd.testing.distfake.launcher_answers import live, reply
from tests.component.distributed.test_dist_worker_looks import Wired

pytestmark = pytest.mark.component

STEP = 64 * 1024  # the bound of C.3
PAD = 4000  # a line of a long source is a little longer
LINE = PAD + 100  # and no longer than this
LENGTHS = (48, 144)  # lines: some 192 KiB and 576 KiB


@pytest.fixture
async def wired(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "fsync", lambda fd: None)  # hundreds of records: durability is not asked
    found = Wired(tmp_path, monkeypatch)
    found.tasks = set()
    yield found
    for task in found.tasks:
        task.cancel()
    await found.stop()


# ---- sources -----------------------------------------------------------------------------------------


def lines_of(first: int, last: int, pad: int = PAD) -> list[bytes]:
    return [codec.canonical_dumps({"n": n, "pad": "x" * pad}) + b"\n" for n in range(first, last + 1)]


def source_of(run_dir: Path) -> Path:
    return Path(engine_records.source_path(run_dir, 1))


def mark_to(run_dir: Path, lines: list[bytes]) -> dict:
    """Mark `lines`, the whole of what the source is to hold durably."""
    status = os.stat(source_of(run_dir))
    chain = engine_records.EMPTY_CHAIN
    for line in lines:
        chain = engine_records.chain_hash(chain, line)
    mark = {
        "device": str(status.st_dev), "inode": str(status.st_ino),
        "length": sum(map(len, lines)), "count": len(lines), "chain": chain,
    }
    write_record(engine_records.mark_path(run_dir, 1), mark)
    return mark


def written(run_dir: Path, lines: list[bytes]) -> dict:
    """A source of `lines` with the mark that covers it."""
    source_of(run_dir).parent.mkdir(parents=True, exist_ok=True)
    source_of(run_dir).write_bytes(b"".join(lines))
    return mark_to(run_dir, lines)


def extended(run_dir: Path, lines: list[bytes]) -> dict:
    """The engine writes the lines of `lines` that the source does not hold yet, and marks all."""
    held = source_of(run_dir).stat().st_size
    with open(source_of(run_dir), "ab") as handle:
        handle.write(b"".join(lines)[held:])
    return mark_to(run_dir, lines)


async def accepted(wired: Wired, n: int, lines: list[bytes]) -> Path:
    """An accepted assignment of run `n`, its source written and its engine read ``live``."""
    await wired.records.accept(manifests.assignment_frame(n))
    written(wired.runs / f"run-{n}", lines)
    wired.launcher.readings[f"a-{n}"] = live(f"a-{n}")
    return wired.runs / f"run-{n}"


class Reads(Filesystem):
    """What is read of each run's source, and what a test does once a read has returned."""

    def __init__(self) -> None:
        self.bytes: Counter[str] = Counter()
        self.then: Callable[[str], None] | None = None

    def read_range(self, fd: int, start: int, stop: int) -> bytes:
        data = super().read_range(fd, start, stop)
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if path.parent.name == engine_records.EVENTS_DIR:
            run = path.parent.parent.name
            self.bytes[run] += len(data)
            if self.then is not None:
                self.then(run)
        return data


def once(reads: Reads, run: str, when: Callable[[], bool], act: Callable[[], None]) -> list[int]:
    """Do `act` after the first read of the source of `run` after which `when` holds; the bytes of it
    read by then are in the list that is returned."""
    done: list[int] = []

    def then(read: str) -> None:
        if read == run and not done and when():
            done.append(reads.bytes[run])
            act()

    reads.then = then
    return done


def is_open(path: Path) -> bool:
    for name in os.listdir("/proc/self/fd"):
        with contextlib.suppress(OSError):
            if os.readlink(f"/proc/self/fd/{name}").removesuffix(" (deleted)") == str(path):
                return True
    return False


def task(wired: Wired, coroutine) -> None:
    started = asyncio.ensure_future(coroutine)
    wired.tasks.add(started)


def buffered(wired: Wired, n: int) -> list[int]:
    return [event["seq"] for event in wired.records.buffer(f"run-{n}", 1)]


def lost(wired: Wired) -> list[str]:
    return [entry["body"]["case"] for entry in wired.records.evidence()]


# ---- (1) the link and the other runs have their turn -------------------------------------------------


class Turns:
    """The most that is read of the source of `run` between two turns of the event loop."""

    def __init__(self, reads: Reads, run: str) -> None:
        self.reads, self.run = reads, run
        self.most = 0
        self._task = asyncio.ensure_future(self._watch())

    async def _watch(self) -> None:
        last = self.reads.bytes[self.run]
        for _ in passes(200_000, f"the source of {self.run} is read"):
            await asyncio.sleep(0)
            now = self.reads.bytes[self.run]
            self.most, last = max(self.most, now - last), now

    def stop(self) -> int:
        assert not self._task.done(), "the watch ended early"
        self._task.cancel()
        return self.most


@pytest.mark.parametrize("count", LENGTHS)
async def test_a_short_run_that_waits_has_its_turn_after_one_step_of_a_long_source(wired, count: int) -> None:
    reads = Reads()
    await wired.open(reads)
    await accepted(wired, 9, lines_of(1, count))  # first in the order of the records
    await accepted(wired, 2, lines_of(1, 5, pad=0))
    at: list[int] = []
    wired.launcher.on_query = lambda: at.append(reads.bytes["run-9"]) if wired.launcher.asked[-1] == "a-2" else None
    turns = Turns(reads, "run-9")
    await wired.serve()

    assert 0 < at[0] <= STEP
    assert turns.stop() <= STEP
    assert buffered(wired, 9) == list(range(1, count + 1)) and buffered(wired, 2) == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("ack", ["link_ack", "event_ack"])
@pytest.mark.parametrize("count", LENGTHS)
async def test_a_run_accepted_and_an_ack_that_arrives_while_a_long_source_is_verified_have_their_turn(
    wired, count: int, ack: str
) -> None:
    reads = Reads()
    await wired.open(reads)
    await accepted(wired, 9, [])
    await accepted(wired, 3, lines_of(1, 3, pad=0))  # something sent, for the ack to acknowledge
    await wired.serve()
    await wired.link()
    [sent, *_] = wired.of("events")
    extended(wired.runs / "run-9", lines_of(1, count))
    written(wired.runs / "run-2", lines_of(1, 5, pad=0))
    wired.launcher.readings["a-2"] = live("a-2")
    heard: list[int] = []  # read by when the link took up the ack
    ready: list[int] = []  # and when the short run became ready
    turn: list[int] = []  # and when its turn came
    handle = wired.session.handle

    async def noted(message: str) -> None:
        if codec.decode(message)["type"] == ack:
            heard.append(reads.bytes["run-9"])
        await handle(message)

    wired.session.handle = noted

    async def arrives() -> None:
        await wired.records.accept(manifests.assignment_frame(2))
        ready.append(reads.bytes["run-9"])
        wired.ingestor.wake("a-2")

    fields = (
        {"dispositions": [{"number": sent["number"], "disposition": "applied"}]}
        if ack == "link_ack"
        else {"run": "run-3", "epoch": 1, "position": 3, "generation": 6}
    )

    def both() -> None:
        task(wired, wired.handle(ack, **fields))
        task(wired, arrives())

    arrived = once(reads, "run-9", lambda: True, both)
    wired.launcher.on_query = lambda: turn.append(reads.bytes["run-9"]) if wired.launcher.asked[-1] == "a-2" else None
    turns = Turns(reads, "run-9")
    wired.ingestor.wake()
    await wired.idle()

    size = source_of(wired.runs / "run-9").stat().st_size
    assert heard[0] <= STEP and arrived[0] <= STEP < size
    assert turn[0] - ready[0] <= STEP and ready[0] < size
    assert turns.stop() <= STEP
    assert buffered(wired, 9) == list(range(1, count + 1)) and buffered(wired, 2) == [1, 2, 3, 4, 5]
    if ack == "event_ack":
        assert wired.records.watermark("run-3", 1) == 3


async def test_a_line_longer_than_a_step_is_read_over_several(wired) -> None:
    reads = Reads()
    await wired.open(reads)
    lines = [*lines_of(1, 2), *lines_of(3, 3, pad=3 * STEP), *lines_of(4, 6), *lines_of(7, 7, pad=2 * STEP)]
    await accepted(wired, 9, lines)
    turns = Turns(reads, "run-9")
    await wired.serve()

    assert turns.stop() <= STEP
    assert buffered(wired, 9) == list(range(1, 8))
    assert wired.records.last_buffered("run-9", 1)["end"] == sum(map(len, lines))


# ---- (2) the steps find what one read finds ----------------------------------------------------------


def records_of(run_dir: Path, lines: list[bytes], after: int) -> list[dict]:
    """The buffer records that the lines past the first `after` are to give, worked out here."""
    status, chain, end, found = os.stat(source_of(run_dir)), engine_records.EMPTY_CHAIN, 0, []
    for seq, line in enumerate(lines, 1):
        chain = engine_records.chain_hash(chain, line)
        found.append(
            {
                "run": "run-1", "epoch": 1, "seq": seq, "device": str(status.st_dev), "inode": str(status.st_ino),
                "start": end, "end": end + len(line), "sha256": hashlib.sha256(line).hexdigest(), "chain": chain,
            }
        )
        end += len(line)
    return found[after:]


def result(run_dir: Path, step: int | None, **asked):
    """What `read_history` gives with that step: the records, or the case."""
    try:
        records, identity = read_history(str(run_dir), "run-1", 1, step=step, **asked)
        steps = passes(10_000, "the source is verified")
        while identity is None:
            next(steps)
            try:
                next(records)
            except StopIteration as verified:
                records, identity = verified.value
    except HistoryUnavailable as unavailable:
        return unavailable.case
    return records


class FailsPast(Filesystem):
    def __init__(self, offset: int) -> None:
        self.offset = offset

    def read_range(self, fd: int, start: int, stop: int) -> bytes:
        if stop > self.offset:
            raise OSError(5, "input/output error")
        return super().read_range(fd, start, stop)


def changed(run_dir: Path, line: int) -> None:
    """Line `line` of the source, changed in place, its length kept."""
    lines = source_of(run_dir).read_bytes().splitlines(keepends=True)
    with open(source_of(run_dir), "r+b") as handle:
        handle.seek(sum(map(len, lines[: line - 1])))
        handle.write(lines[line - 1].replace(b"x", b"y", 1))


def replaced(run_dir: Path) -> None:
    other = source_of(run_dir).with_suffix(".other")
    other.write_bytes(source_of(run_dir).read_bytes())
    os.replace(other, source_of(run_dir))


def marked_elsewhere(run_dir: Path, lines: list[bytes]) -> None:
    mark = mark_to(run_dir, lines)
    write_record(engine_records.mark_path(run_dir, 1), {**mark, "inode": str(int(mark["inode"]) + 1)})


def appended(run_dir: Path, data: bytes) -> None:
    with open(source_of(run_dir), "ab") as handle:
        handle.write(data)


BUFFERED = 2
TOTAL = 40  # some 160 KiB
FAR = 30 * LINE  # past the second step of 64 KiB

# the damage, the case one read reports for it, and what else is asked of the reader
CASE_OF: dict[str, tuple[str, Callable[[Path, list[bytes]], dict | None]]] = {
    "no_source": ("source_missing", lambda run_dir, _: source_of(run_dir).unlink()),
    "another_file": ("source_replaced", lambda run_dir, _: replaced(run_dir)),
    "cut_below_the_offset": ("shorter_than_offset", lambda run_dir, _: os.truncate(source_of(run_dir), 10)),
    "cut_below_the_mark": ("shorter_than_mark", lambda run_dir, _: os.truncate(source_of(run_dir), FAR)),
    "the_last_buffered_line_changed": ("hash_differs", lambda run_dir, _: changed(run_dir, BUFFERED)),
    "a_new_line_changed": ("hash_differs", lambda run_dir, _: changed(run_dir, TOTAL - 1)),
    "the_source_fails_far_in": ("unreadable", lambda run_dir, _: {"fs": FailsPast(FAR)}),
    "the_mark_cannot_be_read": (
        "unreadable", lambda run_dir, _: Path(engine_records.mark_path(run_dir, 1)).write_bytes(b"{") and None
    ),
    # one read fails before it looks at what it read
    "a_changed_line_and_a_failure_far_in": (
        "unreadable", lambda run_dir, _: changed(run_dir, BUFFERED) or {"fs": FailsPast(FAR)}
    ),
    "a_partial_line_after_the_exit": (
        "longer_after_exit", lambda run_dir, _: appended(run_dir, b"{") or {"exited": True}
    ),
    "no_mark": ("mark_missing", lambda run_dir, _: Path(engine_records.mark_path(run_dir, 1)).unlink()),
    "a_mark_of_another_file": ("mark_other_source", lambda run_dir, lines: marked_elsewhere(run_dir, lines)),
    "another_final_mark": (
        "final_mark_differs",
        lambda run_dir, _: {"exited": True, "final": {"length": 0, "count": 0, "chain": engine_records.EMPTY_CHAIN}},
    ),
}
STEPS = (STEP, 1000, None)  # the worker's, one far shorter than a line, and one read


def test_the_damages_give_each_of_the_cases() -> None:
    assert {case for case, _ in CASE_OF.values()} == set(CASES) and len(CASES) == 10


@pytest.mark.parametrize("name", CASE_OF)
def test_steps_report_the_case_that_one_read_reports(tmp_path, name: str) -> None:
    case, damage = CASE_OF[name]
    lines = lines_of(1, TOTAL)
    written(tmp_path, lines)
    last = records_of(tmp_path, lines, 0)[BUFFERED - 1]
    asked = damage(tmp_path, lines)
    asked = asked if isinstance(asked, dict) else {}

    assert [result(tmp_path, step, last=last, **asked) for step in STEPS] == [case] * len(STEPS)


class Furthest(Filesystem):
    """How far the source is read; a read past `mark` fails."""

    def __init__(self, mark: int) -> None:
        self.mark, self.stop, self.bytes = mark, 0, 0

    def read_range(self, fd: int, start: int, stop: int) -> bytes:
        self.stop = max(self.stop, stop)
        if stop > self.mark:
            raise OSError(5, "input/output error")
        data = super().read_range(fd, start, stop)
        self.bytes += len(data)
        return data


# where a damaged mark ends, for a last buffered line of three steps that follows a short one
SHORT = lines_of(1, 1)[0]
LONG = lines_of(2, 2, pad=3 * STEP)[0]
MARKS = {
    "before_the_last_buffered_line": len(SHORT) - 1,
    "within_its_first_step": len(SHORT) + 1,
    "one_step_into_it": len(SHORT) + STEP,
    "a_byte_past_a_step_into_it": len(SHORT) + STEP + 1,
    "a_byte_before_its_end": len(SHORT) + len(LONG) - 1,
    "at_its_end_with_another_chain": len(SHORT) + len(LONG),
    "within_a_new_line": len(SHORT) + len(LONG) + 1,
}


@pytest.mark.parametrize("name", MARKS)
def test_no_step_reads_past_a_mark_that_ends_within_what_is_buffered(tmp_path, name: str) -> None:
    lines = [SHORT, LONG, *lines_of(3, 5)]
    mark = {**written(tmp_path, lines), "length": MARKS[name]}
    write_record(engine_records.mark_path(tmp_path, 1), mark)
    last = records_of(tmp_path, lines, 0)[1]

    for step in STEPS:
        reads = Furthest(mark["length"])
        assert result(tmp_path, step, last=last, fs=reads) == "hash_differs", step
        assert reads.stop <= mark["length"], step
        # what the steps found wrong is not read again
        assert reads.bytes == max(0, mark["length"] - len(SHORT)), step


@pytest.mark.parametrize("state", ["live", "nothing_new"])
def test_the_line_that_is_read_again_lies_before_the_mark(tmp_path, state: str) -> None:
    lines = [SHORT, LONG, *lines_of(3, 5)][: 2 if state == "nothing_new" else None]
    mark = written(tmp_path, lines)
    appended(tmp_path, b"".join(lines_of(6, 40)))

    reads = Furthest(mark["length"])
    found = result(tmp_path, STEP, last=records_of(tmp_path, lines, 0)[1], fs=reads)
    assert found == records_of(tmp_path, lines, 2)
    assert reads.stop == mark["length"]
    assert reads.bytes == mark["length"] - len(SHORT) + len(LONG)  # the last buffered line twice


@pytest.mark.parametrize("after", [0, BUFFERED, TOTAL], ids=["from_the_start", "after_two", "nothing_new"])
@pytest.mark.parametrize("state", ["live", "live_with_more_than_the_mark", "exited", "exited_with_its_final_mark"])
def test_steps_give_the_records_that_one_read_gives(tmp_path, state: str, after: int) -> None:
    lines = lines_of(1, TOTAL)
    mark = written(tmp_path, lines)
    expected = records_of(tmp_path, lines, after)
    asked: dict = {"last": records_of(tmp_path, lines, 0)[after - 1] if after else None}
    if state == "live_with_more_than_the_mark":
        appended(tmp_path, b"".join(lines_of(TOTAL + 1, TOTAL + 20)))
    elif state.startswith("exited"):
        asked["exited"] = True
        asked["final"] = mark if state == "exited_with_its_final_mark" else None

    for step in STEPS:
        assert result(tmp_path, step, **asked) == expected, step


# ---- (3) nothing is buffered before the source is verified, and it is read once ----------------------


async def test_a_line_is_buffered_once_the_mark_is_reached_and_the_bytes_read_grow_with_the_length(
    wired, monkeypatch
) -> None:
    constant = 4 * LINE
    reads = Reads()
    await wired.open(reads)
    await wired.serve()
    first: dict[str, int] = {}  # read of each source when the first new line of it was buffered
    append = wired.records.buffer_event

    async def noted(event, **asked) -> bool:
        if event["seq"] > BUFFERED:
            first.setdefault(event["run"], reads.bytes[event["run"]])
        return await append(event, **asked)

    monkeypatch.setattr(wired.records, "buffer_event", noted)
    total: dict[int, int] = {}
    for n, count in ((1, TOTAL), (2, 2 * TOTAL)):
        run_dir = await accepted(wired, n, lines_of(1, BUFFERED))
        wired.ingestor.wake()
        await wired.idle()
        reads.bytes.clear()
        mark = extended(run_dir, lines_of(1, count))
        wired.ingestor.wake()
        await wired.idle()

        assert buffered(wired, n) == list(range(1, count + 1))
        unread = mark["length"] - sum(map(len, lines_of(1, BUFFERED)))
        assert first[f"run-{n}"] >= unread
        total[n] = reads.bytes[f"run-{n}"]
        del wired.launcher.readings[f"a-{n}"]  # nothing more of it
    assert total[2] <= 2 * total[1] + constant


# ---- (4) what changes between two steps --------------------------------------------------------------


def cut(run_dir: Path, lines: int) -> None:
    os.truncate(source_of(run_dir), sum(map(len, lines_of(1, lines))))


# what is done to the source between two steps, and the case that is reported
BETWEEN: dict[str, tuple[str, Callable[[Path], None]]] = {
    "replaced": ("source_replaced", replaced),
    "removed": ("source_missing", lambda run_dir: source_of(run_dir).unlink()),
    "cut_below_the_mark": ("shorter_than_mark", lambda run_dir: cut(run_dir, BUFFERED + 1)),
    "cut_below_the_offset": ("shorter_than_offset", lambda run_dir: cut(run_dir, BUFFERED - 1)),
    "the_last_buffered_line_changed": ("hash_differs", lambda run_dir: changed(run_dir, BUFFERED)),
}


async def midway(wired: Wired, reads: Reads, when: str, act: Callable[[Path], None], **reading) -> list[int]:
    """Two lines of run 9 are buffered, and the rest is verified in a look in which `act` is done to
    its source after the first step, or after the last."""
    await wired.open(reads)
    run_dir = await accepted(wired, 9, lines_of(1, BUFFERED))
    await wired.serve()
    assert buffered(wired, 9) == [1, 2]
    mark = extended(run_dir, lines_of(1, TOTAL))
    if reading:
        wired.launcher.readings["a-9"] = reply("exited", outcome="succeeded", evidence="child", mark=mark)
    reads.bytes.clear()
    # from the last buffered line to the mark
    unread = mark["length"] - len(lines_of(1, 1)[0])
    done = once(reads, "run-9", lambda: when == "first" or reads.bytes["run-9"] >= unread, lambda: act(run_dir))
    wired.ingestor.wake()
    await wired.idle()
    assert done == [STEP if when == "first" else unread]
    return done


@pytest.mark.parametrize("when", ["first", "last"])
@pytest.mark.parametrize("name", BETWEEN)
async def test_a_source_changed_between_two_steps_is_unavailable(wired, name: str, when: str) -> None:
    case, act = BETWEEN[name]
    await midway(wired, Reads(), when, act)

    assert lost(wired) == [case]
    assert buffered(wired, 9) == [1, 2]
    assert not is_open(source_of(wired.runs / "run-9"))


@pytest.mark.parametrize("when", ["first", "last"])
async def test_a_source_that_grows_past_its_mark_after_the_exit_is_unavailable(wired, when: str) -> None:
    await midway(wired, Reads(), when, lambda run_dir: appended(run_dir, b"{"), exited=True)

    assert lost(wired) == ["longer_after_exit"] and buffered(wired, 9) == [1, 2]


@pytest.mark.parametrize("when", ["first", "last"])
async def test_what_a_live_engine_writes_between_two_steps_is_no_loss(wired, when: str) -> None:
    await midway(wired, Reads(), when, lambda run_dir: appended(run_dir, b"".join(lines_of(TOTAL + 1, TOTAL + 2))))

    assert lost(wired) == [] and buffered(wired, 9) == list(range(1, TOTAL + 1))


async def test_a_buffer_that_moved_between_two_steps_has_the_source_verified_anew(wired) -> None:
    reads = Reads()

    def moved(run_dir: Path) -> None:
        task(wired, wired.records.buffer_event(records_of(run_dir, lines_of(1, TOTAL), BUFFERED)[0] | {"run": "run-9"}))

    await midway(wired, reads, "first", moved)

    assert lost(wired) == [] and buffered(wired, 9) == list(range(1, TOTAL + 1))
    assert reads.bytes["run-9"] > sum(map(len, lines_of(1, TOTAL)))  # read again, from the new last line
    assert not is_open(source_of(wired.runs / "run-9"))


async def test_a_history_found_lost_between_two_steps_ends_the_verification(wired) -> None:
    def found_lost(run_dir: Path) -> None:
        with wired.ingestor.history_lost("a-9"):
            pass

    await midway(wired, Reads(), "first", found_lost)

    assert buffered(wired, 9) == [1, 2]
    assert not is_open(source_of(wired.runs / "run-9"))


async def test_a_look_that_is_cancelled_between_two_steps_closes_the_source(wired) -> None:
    reads = Reads()
    await wired.open(reads)
    run_dir = await accepted(wired, 9, [])
    await wired.serve()
    extended(run_dir, lines_of(1, TOTAL))
    opened: list[bool] = []

    def cancel() -> None:
        opened.append(is_open(source_of(run_dir)))
        wired.task.cancel()

    once(reads, "run-9", lambda: True, cancel)
    wired.ingestor.wake()
    for _ in passes(1000, "the worker has ended"):
        await asyncio.sleep(0)
        if wired.task.done():
            break

    assert opened == [True] and wired.task.cancelled()
    assert reads.bytes["run-9"] == STEP and buffered(wired, 9) == []
    assert not is_open(source_of(run_dir))
    wired.task = None
