"""What is there and what is not (``ralphd.dist.protocol.durable``): "not found" says that nothing is
there, every other error of a look is a failure, and another process may just be making the thing.
"""

from __future__ import annotations

import errno
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec
from ralphd.dist.protocol.durable import (
    UnreadableRecord,
    is_absent,
    is_there,
    read_present,
    read_record,
    read_record_in_turns,
    status_of,
)
from ralphd.dist.worker.records import ENTRY_DIRS, ScanFailed, WorkerRecords
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.faults import FaultingFilesystem
from tests.component.distributed.test_dist_worker_buffer_facts import RUN, event

pytestmark = pytest.mark.component


def in_turns(path: str, fs: FaultingFilesystem) -> dict | None:
    turns = read_record_in_turns(path, 4, fs)
    while True:
        try:
            next(turns)
        except StopIteration as done:
            return done.value


CODES = [errno.EIO, errno.EACCES]
LOOKS = (status_of, is_absent, is_there)


@pytest.mark.parametrize("code", CODES, ids=errno.errorcode.get)
@pytest.mark.parametrize("looked_at", ["directory", "file"])
def test_a_look_that_fails_says_neither_that_something_is_there_nor_that_nothing_is(
    tmp_path, looked_at: str, code: int
) -> None:
    there, absent, fs = tmp_path / looked_at, str(tmp_path / "absent"), FaultingFilesystem()
    there.mkdir() if looked_at == "directory" else there.write_bytes(b"held")
    for look in LOOKS:
        fs.fail_once("lstat", str(there), 1, code)
        with pytest.raises((OSError, UnreadableRecord)):
            look(str(there), fs)
        assert fs.failed is not None
    assert status_of(absent, fs) is None and is_absent(absent, fs) and not is_there(absent, fs)
    assert is_there(str(there), fs) and not is_absent(str(there), fs)


@pytest.mark.parametrize("read", [read_present, read_record, in_turns], ids=["bytes", "at_once", "in_turns"])
@pytest.mark.parametrize("code", CODES, ids=errno.errorcode.get)
def test_a_look_that_fails_after_an_opening_found_nothing_is_no_absence(tmp_path, read, code: int) -> None:
    path, fs = str(tmp_path / "absent"), FaultingFilesystem()
    fs.fail_once("lstat", path, 1, code)
    with pytest.raises(UnreadableRecord):
        read(path, fs=fs)
    assert read(path, fs=fs) is None


@pytest.mark.parametrize("read", [read_record, in_turns], ids=["at_once", "in_turns"])
def test_a_record_that_another_process_makes_meanwhile_is_read(tmp_path, read) -> None:
    path, record = tmp_path / "record", {"n": 1}

    class Meanwhile(FaultingFilesystem):
        """The record is made once a read found nothing, before the look that asks again."""

        def lstat(self, at: str):
            path.write_bytes(codec.canonical_dumps(record))
            return super().lstat(at)

    if read is read_record:
        assert read(str(path), None, Meanwhile()) == record
    else:
        assert read(str(path), Meanwhile()) == record


# what a worker looks at -> (the path of the look, a use that rests on it)
LOOKED_AT: dict[str, tuple[Callable[[WorkerRecords], str], Callable[[WorkerRecords], Awaitable[object]]]] = {
    "events_directory": (
        lambda records: str(Path(records._buffer_path(RUN, 1)).parent),
        lambda records: records.buffer_event(event(2)),
    ),
    "new_buffer": (
        lambda records: records._buffer_path(RUN, 2),
        lambda records: records.buffer_event(event(1, epoch=2)),
    ),
    "assignments_directory": (
        lambda records: str(Path(records._assignment_path("a-1")).parent),
        lambda records: records.mark_live("a-1"),
    ),
    "next_evidence_entry": (
        lambda records: records._evidence_path(2),
        lambda records: records.log_evidence("note", {"n": 2}),
    ),
}


@pytest.mark.parametrize("code", CODES, ids=errno.errorcode.get)
@pytest.mark.parametrize("name", LOOKED_AT)
async def test_a_failed_look_of_a_worker_ends_its_use_with_nothing_written(tmp_path, name: str, code: int) -> None:
    looked, use = LOOKED_AT[name]
    fs = FaultingFilesystem()
    records = WorkerRecords(tmp_path, fs=fs)
    await records.bind(manifests.CATALOGUE, 5)
    await records.accept(manifests.assignment_frame(1))
    await records.buffer_event(event(1))
    await records.log_evidence("note", {"n": 1})
    held = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    fs.fail_once("lstat", looked(records), 1, code)
    with pytest.raises((OSError, UnreadableRecord)):
        await use(records)
    assert fs.failed is not None
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} == held
    if name in ("events_directory", "new_buffer"):  # nothing of the buffer is held, and it is owed
        buffer = records._buffer_path(RUN, 1 if name == "events_directory" else 2)
        assert buffer not in records._held and records.found_unreadable(again=False)
    await use(records)
    assert not records.found_unreadable(again=False)
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} != held


@pytest.mark.parametrize("when", ["before_the_start", "while_it_runs"])
@pytest.mark.parametrize("name", ENTRY_DIRS)
async def test_a_directory_that_is_a_link_to_nowhere_fails_the_scan(tmp_path, name: str, when: str) -> None:
    records = WorkerRecords(tmp_path)
    await records.bind(manifests.CATALOGUE, 5)
    (tmp_path / name).symlink_to(tmp_path / "nowhere")
    if when == "before_the_start":
        records = WorkerRecords(tmp_path)
    async with records.scan() as scan:
        with pytest.raises(ScanFailed):
            scan.snapshot()


READS: dict[str, Callable[[WorkerRecords], object]] = {
    "watermark": lambda records: records.watermark(RUN, 1),
    "watermarks": lambda records: records.watermarks(),
    "buffer": lambda records: [one["seq"] for one in records.buffer(RUN, 1)],
    "last_buffered": lambda records: records.last_buffered(RUN, 1),
    "assignments": lambda records: records.assignments(),
    "evidence": lambda records: records.evidence(),
    "command": lambda records: records.command("c-1"),
    "commands": lambda records: records.commands(),
    "source": lambda records: records.source(RUN, 1),
}
SHOWN = {
    "run": RUN, "epoch": 1, "assignment": "a-1", "kind": "note", "arguments": "{}",
    "principal": {"id": "local", "name": "local"},
}


class Between(FaultingFilesystem):
    """Lets another process act before the `nth` operation that is tried."""

    def __init__(self, nth: int, act: Callable[[], None]) -> None:
        super().__init__()
        self.left, self.act = nth, act

    def _try(self, step: str, path: str) -> None:
        self.left -= 1
        if self.left == 0:
            self.act()
        super()._try(step, path)


async def written(root: Path) -> dict[str, bytes]:
    """The files of a worker that wrote one of each kind of record."""
    root.mkdir()
    records = WorkerRecords(root)
    await records.bind(manifests.CATALOGUE, 5)
    await records.accept(manifests.assignment_frame(1))
    await records.record_source(RUN, 1, "8", "42")
    await records.buffer_event(event(1))
    await records.move_watermark(RUN, 1, 1)
    await records.log_evidence("note", {"n": 1})
    await records.begin_command("c-1", SHOWN)
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}


@pytest.mark.parametrize("name", READS)
async def test_a_reader_beside_a_worker_that_writes_its_first_records_sees_none_or_all(tmp_path, name: str) -> None:
    """A second process reads the state directory, as the process tests do, while the worker makes its
    first records: at whichever step of the read they come, nothing is found unreadable."""
    files = await written(tmp_path / "worker")
    whole = READS[name](WorkerRecords(tmp_path / "worker"))
    empty = tmp_path / "empty"
    empty.mkdir()
    none = READS[name](WorkerRecords(empty))
    assert whole != none

    def write(root: Path) -> None:
        for relative, data in files.items():  # as `replace` does: a file has its name only when it is whole
            (root / relative).parent.mkdir(exist_ok=True)
            (root / "part").write_bytes(data)
            (root / "part").rename(root / relative)

    seen, nth = [], 0
    while True:
        nth += 1
        root = tmp_path / f"{nth}"
        root.mkdir()
        fs = Between(nth, lambda root=root: write(root))
        seen.append(READS[name](WorkerRecords(root, fs=fs)))
        assert seen[-1] in (none, whole), f"written before operation {nth}: {seen[-1]}"
        if fs.left > 0:  # the read ended before that operation
            break
    assert whole in seen and none in seen
