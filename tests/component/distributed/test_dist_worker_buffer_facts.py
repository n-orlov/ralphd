"""What a worker knows of an event buffer without reading it, and that it sends one by reading it
forward: a line is judged when it is read, and what memory holds does not grow with the buffer.
"""

from __future__ import annotations

import errno
import os
import sys
from collections import Counter
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec, engine_records, frames
from ralphd.dist.protocol.durable import UnreadableRecord, read_record
from ralphd.dist.worker.ingest import Ingestor
from ralphd.dist.worker.records import ScanFailed, WorkerRecords
from ralphd.dist.worker.scan import Scanner
from ralphd.dist.worker.session import Session
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.counting import CountingFilesystem, counted, passes
from ralphd.testing.distfake.engine import FakeEngine
from ralphd.testing.distfake.faults import FaultingFilesystem
from ralphd.testing.distfake.launcher_answers import ScriptedLauncher, drive, live, reply
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

RUN = "run-1"
KEPT = 64 * 1024  # the largest buffer file whose judged lines a worker may keep


def event(seq: int, run: str = RUN, epoch: int = 1) -> dict:
    """A buffered event of about 300 bytes."""
    return {
        "run": run, "epoch": epoch, "seq": seq, "device": "64768000000000", "inode": "1234567890123",
        "start": 100_000 + seq * 10, "end": 100_010 + seq * 10, "sha256": "a" * 64, "chain": "c" * 64,
    }


def line(seq: int, **names) -> bytes:
    return codec.canonical_dumps(event(seq, **names)) + b"\n"


class Watching(CountingFilesystem):
    """Counts the syncs, renames and bytes written too, and the bytes read of each file."""

    def __init__(self) -> None:
        super().__init__()
        self.read_of: Counter[str] = Counter()  # path -> bytes read
        self.opened_of: Counter[str] = Counter()  # path -> times opened to read
        self._paths: dict[int, str] = {}
        self.looked = lambda: None  # told at each read and rename

    def open_read(self, path):
        fd, status = super().open_read(path)
        self._paths[fd] = path
        self.opened_of[path] += 1
        return fd, status

    def read(self, path):
        data = super().read(path)
        self.read_of[path] += len(data)
        self.looked()
        return data

    def read_range(self, fd, start, stop):
        data = super().read_range(fd, start, stop)
        self.read_of[self._paths.get(fd, "")] += len(data)
        self.looked()
        return data

    def write(self, fd, data):
        self.work["bytes_written"] += len(data)
        super().write(fd, data)

    def fsync(self, fd):
        self.work["files_synced"] += 1
        super().fsync(fd)

    def fsync_dir(self, directory):
        self.work["directories_synced"] += 1
        super().fsync_dir(directory)

    def rename(self, source, target):
        self.work["files_renamed"] += 1
        super().rename(source, target)
        self.looked()


async def backlog(root: Path, count: int, *, first: int = 1, fs=None) -> tuple[WorkerRecords, Path]:
    """A worker that starts over a buffer of `count` events from `first`, assigned `a-1`."""
    (root / "state").mkdir(parents=True)
    setup = WorkerRecords(root / "state")
    await setup.bind(manifests.CATALOGUE, 5)
    await setup.accept(manifests.assignment_frame(1))
    path = Path(setup._buffer_path(RUN, 1))
    path.parent.mkdir()
    path.write_bytes(b"".join(line(seq) for seq in range(first, first + count)))
    return journalled.opened(WorkerRecords(root / "state", **({} if fs is None else {"fs": fs}))), path


class Link:
    """One welcomed link of the worker, acknowledging every frame it is handed."""

    def __init__(self, records: WorkerRecords, *, window: int = 32, sent=None) -> None:
        self.sent: list[dict] = []
        self.unacked: list[int] = []
        self.noted = sent or (lambda frame: None)
        self.session = Session(
            store=records, launches=None, send=self.send, node="node-a", identity="inst-a", clock=FakeClock(),
            retransmit_interval=5, window=window, read_event=lambda record: {"n": record["seq"]},
        )

    async def send(self, message: str) -> None:
        frame = codec.decode(message)
        self.sent.append(frame)
        self.noted(frame["type"])
        if "number" in frame:
            self.unacked.append(frame["number"])

    async def handle(self, frame_type: str, **fields) -> None:
        await self.session.handle(frames.encode_frame(frame_type, link=1, attempt=1, **fields).decode())

    async def welcome(self) -> None:
        await self.handle(
            "welcome", version=frames.PROTOCOL_VERSION, catalogue=manifests.CATALOGUE, generation=5, positions=[]
        )

    async def ack(self) -> None:
        numbers, self.unacked = self.unacked, []
        await self.handle("link_ack", dispositions=[{"number": n, "disposition": "applied"} for n in numbers])

    async def drain(self) -> None:
        await self.welcome()
        turn = passes(10_000, "every frame is acknowledged")
        while self.unacked:
            next(turn)
            await self.ack()

    def events(self) -> list[int]:
        return [one["events"][0]["seq"] for one in self.sent if one["type"] == "events"]


# ---- the last event, without a read ----------------------------------------------------------------


@pytest.mark.parametrize("use", ["one_more", "one_more_after_a_trim", "range_check"])
async def test_a_use_of_the_last_event_costs_the_same_at_10_and_1000_buffered(tmp_path, use: str) -> None:
    found = []
    for count in (10, 1000):
        fs = Watching()
        first = 10_000  # so that every seq here has the same width
        records, _ = await backlog(tmp_path / str(count), count - 1, first=first, fs=fs)
        await records.buffer_event(event(first + count - 1))
        link = Link(records)
        if use == "one_more_after_a_trim":
            await records.move_watermark(RUN, 1, first + 1)
        with counted(fs) as work:
            if use != "range_check":
                await records.buffer_event(event(first + count))
            else:
                assert link.session._out_of_range(RUN, 1, first + count - 1) is None
                assert link.session._out_of_range(RUN, 1, first + count) == "above_produced"
        found.append(+work)
    assert found[0] == found[1] and found[0], found


async def test_the_resume_point_and_a_completions_final_are_known_without_a_read_of_the_buffer(tmp_path) -> None:
    (tmp_path / "state").mkdir()
    fs = Watching()
    records = journalled.opened(WorkerRecords(tmp_path / "state", fs=fs))
    await records.bind(manifests.CATALOGUE, 5)
    await records.accept(manifests.assignment_frame(1))
    run_dir = str(tmp_path / "runs" / RUN)
    engine = FakeEngine(
        run_dir, assignment="a-1", epoch=1, marker="inst-a",
        payload=codec.canonical_dumps({"events": 4}).decode(), clock=FakeClock(),
    )
    assert engine.start()

    async def query(run: str, assignment: str) -> dict:
        ended = read_record(engine_records.identity_path(run_dir), engine_records.IDENTITY_FIELDS)["exit"]
        if ended is None:
            return live(assignment)
        return reply("exited", outcome=ended["outcome"], evidence="record", mark=ended["mark"])

    async def report(entry) -> None:
        raise AssertionError(entry)

    ingestor = Ingestor(store=records, query=query, report=report, run_root=tmp_path / "runs", clock=FakeClock())
    buffer = records._buffer_path(RUN, 1)

    def emitted(count: int) -> None:
        while engine.count < count:
            assert engine.step()

    emitted(2)
    await ingestor.ingest()
    fs.opened_of.clear()
    emitted(4)
    await ingestor.ingest()  # resumes after the second event
    assert fs.opened_of[buffer] == 0
    assert [one["seq"] for one in WorkerRecords.buffer(records, RUN, 1)] == [1, 2, 3, 4]

    turn = passes(1000, "the engine has ended")
    while engine.step():
        next(turn)
    fs.opened_of.clear()
    await ingestor.ingest()
    assert records.assignment("a-1")["completion"]["final"] == 4
    assert fs.opened_of[buffer] == 0


# ---- sending reads forward -------------------------------------------------------------------------


async def test_a_backlog_is_sent_by_reading_the_buffer_a_fixed_number_of_times(tmp_path) -> None:
    fs = Watching()
    records, path = await backlog(tmp_path, 1000, fs=fs)
    size = path.stat().st_size
    first = Link(records)
    await first.drain()
    assert first.events() == list(range(1, 1001))
    # once before its facts are held, and once forward, each line with a little past it
    assert fs.read_of[str(path)] <= 3 * size, (fs.read_of[str(path)], size)

    fs.read_of.clear()
    again = Link(records)  # a later connection reads it once more
    await again.drain()
    assert again.events() == list(range(1, 1001))
    assert fs.read_of[str(path)] <= 2 * size, (fs.read_of[str(path)], size)


def not_canonical(held: bytes) -> bytes:
    return held.replace(b'"run":', b'"run": ')


PLANTED = {
    "not_canonical": not_canonical,
    "another_run": lambda held: line(5, run="run-2"),
    "another_epoch": lambda held: line(5, epoch=2),
    "out_of_order": lambda held: line(7),
}


async def assert_the_planted_line_is_not_sent(records: WorkerRecords, path: Path, damage, at: int) -> None:
    link = Link(records, window=2)
    await link.welcome()
    lines = path.read_bytes().split(b"\n")
    lines[at - 1] = damage(lines[at - 1] + b"\n").rstrip(b"\n")
    path.write_bytes(b"\n".join(lines))
    turn = passes(1000, "every frame is acknowledged")
    while link.unacked:
        next(turn)
        await link.ack()
    assert link.events() == list(range(1, at))
    assert records.found_unreadable()


async def test_a_line_that_is_not_canonical_is_found_and_not_sent(tmp_path) -> None:
    records, path = await backlog(tmp_path, 10)
    await assert_the_planted_line_is_not_sent(records, path, PLANTED["not_canonical"], 5)


@pytest.mark.parametrize("kind", ["another_run", "another_epoch"])
async def test_a_line_of_another_run_or_epoch_is_found_and_not_sent(tmp_path, kind: str) -> None:
    records, path = await backlog(tmp_path, 10)
    await assert_the_planted_line_is_not_sent(records, path, PLANTED[kind], 5)


async def test_a_line_out_of_order_is_found_and_not_sent(tmp_path) -> None:
    records, path = await backlog(tmp_path, 10)
    await assert_the_planted_line_is_not_sent(records, path, PLANTED["out_of_order"], 5)


async def test_a_first_line_out_of_order_is_found_by_a_later_link(tmp_path) -> None:
    records, path = await backlog(tmp_path, 10)
    await Link(records, window=2).welcome()
    path.write_bytes(line(7) + path.read_bytes().partition(b"\n")[2])
    later = Link(records)
    await later.drain()
    assert later.events() == []
    assert records.found_unreadable()


async def test_a_line_longer_than_one_read_is_sent(tmp_path) -> None:
    records, _ = await backlog(tmp_path, 1)
    long = event(2)
    long["device"] = "6" * 3000
    await records.buffer_event(long)
    await records.buffer_event(event(3))
    link = Link(records)
    await link.drain()
    assert link.events() == [1, 2, 3]


async def test_an_event_buffered_and_a_trim_between_two_sends_lose_no_place(tmp_path) -> None:
    fs = Watching()
    records, _ = await backlog(tmp_path, 10, fs=fs)
    link = Link(records, window=2)
    await link.welcome()
    await records.move_watermark(RUN, 1, 2)  # trims what was read
    await records.buffer_event(event(11))
    await link.ack()
    await records.move_watermark(RUN, 1, 8)  # trims past what was read
    turn = passes(1000, "every frame is acknowledged")
    while link.unacked:
        next(turn)
        await link.ack()
    assert link.events() == [1, 2, 3, 4, 9, 10, 11]  # nothing below the watermark gets a frame
    assert not records.found_unreadable()


# ---- what memory holds -----------------------------------------------------------------------------


def stored(records: WorkerRecords) -> int:
    """The bytes of what `records` itself stores, the collaborators it calls apart."""
    seen: set[int] = set()
    left = [value for name, value in vars(records).items() if name not in ("fs", "serializer")]
    total = 0
    while left:
        value = left.pop()
        if id(value) in seen:
            continue
        seen.add(id(value))
        total += sys.getsizeof(value)
        if isinstance(value, dict):
            left.extend(value)
            left.extend(value.values())
        elif isinstance(value, (list, tuple, set)):
            left.extend(value)
        elif hasattr(value, "__dict__"):
            left.append(vars(value))
    return total


async def test_what_the_records_store_does_not_grow_with_the_buffered_events(tmp_path) -> None:
    peaks, kept_large = [], []
    for count in (1000, 4000):
        fs = Watching()
        records, path = await backlog(tmp_path / str(count), count - 1, fs=fs)
        seen = [0]

        def look(records=records, path=path, seen=seen) -> None:
            seen.append(stored(records))
            if path.stat().st_size > KEPT and str(path) in records._lines:
                kept_large.append(path.stat().st_size)  # judged lines of a large buffer

        await records.buffer_event(event(count))
        look()
        link = Link(records)
        await link.welcome()
        committed, turn = 0, passes(10 * count, "every frame is acknowledged")
        while link.unacked:
            next(turn)
            await link.ack()
            look()
            if link.events()[-1] >= committed + 100:
                committed += 100
                await link.handle("event_ack", run=RUN, epoch=1, position=committed, generation=5)
                look()
        assert link.events() == list(range(1, count + 1)) and committed == count
        peaks.append(max(seen))
    assert peaks[1] <= peaks[0] + 4096, peaks
    assert not kept_large


async def test_judged_lines_go_when_an_append_takes_the_file_past_64_kib(tmp_path) -> None:
    records, path = await backlog(tmp_path, 1)
    seq, turn = 1, passes(KEPT, "the file has 64 KiB")
    while path.stat().st_size + len(line(seq + 1)) <= KEPT:
        next(turn)
        seq += 1
        await records.buffer_event(event(seq))
    records.buffer(RUN, 1)
    assert str(path) in records._lines
    await records.buffer_event(event(seq + 1))
    assert path.stat().st_size > KEPT and str(path) not in records._lines


# ---- a failed append -------------------------------------------------------------------------------


async def hello(records: WorkerRecords, fs: FaultingFilesystem, root: Path) -> list[dict]:
    """The entries of the hello a scan of `records` sends."""
    clock = FakeClock()
    sent: list[dict] = []

    async def send(message: str) -> None:
        sent.append(codec.decode(message))
        fs.sent("hello")

    (root / "runs").mkdir(exist_ok=True)
    answers = ScriptedLauncher()
    answers.answers(RUN, "a-1", reply("none"))
    scanner = Scanner(
        store=records, bind=answers.bind, query=answers.query, run_root=root / "runs", node="node-a",
        identity="inst-a", clock=clock,
    )
    await drive(clock, scanner.hello(1, send))
    return [entry for one in sent for entry in one.get("entries", ())]


async def next_use(records: WorkerRecords, fs: FaultingFilesystem, root: Path, use: str, held: int) -> None:
    if use == "append":
        await records.buffer_event(event(held + 1))
    elif use == "hello":
        (entry,) = await hello(records, fs, root)
        assert entry["buffered"] == {"first": 1, "last": held}
    else:
        link = Link(records, sent=fs.sent)
        await link.welcome()
        assert link.events() == list(range(1, held + 1))


async def assert_read_and_made_durable_before_the_next_use(
    tmp_path: Path, use: str, step: str, *, before: int, held: int
) -> None:
    """Fail `step` in the append that follows `before` events; the file then holds `held` of them."""
    fs = FaultingFilesystem()
    records, path = await backlog(tmp_path, 0, fs=fs)
    path.unlink()
    for seq in range(1, before + 1):
        await records.buffer_event(event(seq))
    directory = str(path.parent)
    target = directory if step == "fsync_dir" else str(path)
    if step == "fsync_dir":  # the recovery of the buffer syncs the directory first, then the append does
        fs.fail_once(step, target, 2, errno.EIO)
    else:
        fs.failing = lambda found, where: found == step and where == target
    with pytest.raises((OSError, UnreadableRecord, ScanFailed)) as raised:
        await records.buffer_event(event(before + 1))
    assert getattr(raised.value, "errno", None) == errno.EIO
    fs.failing = lambda found, where: False
    assert os.path.exists(path)

    start = len(fs.tried)
    await next_use(records, fs, tmp_path, use, held)
    done = fs.tried[start:]
    effects = [n for n, (found, _) in enumerate(done) if found in ("write", "create", "sent")]
    assert effects, done
    first = done[: effects[0]]
    wanted = [("open_read", str(path)), ("fsync", str(path)), ("fsync_dir", directory)]
    at = [first.index(one) for one in wanted]  # each is there, before anything leaves or is appended
    assert at == sorted(at), done


@pytest.mark.parametrize("use", ["append", "hello", "send"])
async def test_the_use_after_a_failed_write_reads_the_buffer_and_makes_it_durable(tmp_path, use: str) -> None:
    await assert_read_and_made_durable_before_the_next_use(tmp_path, use, "write", before=2, held=2)


@pytest.mark.parametrize("use", ["append", "hello", "send"])
async def test_the_use_after_a_failed_fsync_reads_the_buffer_and_makes_it_durable(tmp_path, use: str) -> None:
    await assert_read_and_made_durable_before_the_next_use(tmp_path, use, "fsync", before=2, held=3)


@pytest.mark.parametrize("use", ["append", "hello", "send"])
async def test_the_use_after_a_failed_directory_fsync_reads_and_makes_durable(tmp_path, use: str) -> None:
    # the first append makes the file, so it is the one that syncs the directory
    await assert_read_and_made_durable_before_the_next_use(tmp_path, use, "fsync_dir", before=0, held=1)
