"""What is there and what is not (``ralphd.dist.protocol.durable``): one operation that finds nothing says
neither, whether it failed or another process was just making the thing.
"""

from __future__ import annotations

import errno
from collections.abc import Callable
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec
from ralphd.dist.protocol.durable import (
    Appeared, UnreadableRecord, is_absent, is_there, read_present, read_record, read_record_in_turns, status_of,
)
from ralphd.dist.worker.records import WorkerRecords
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


def test_nothing_is_at_a_path_only_where_two_looks_find_nothing(tmp_path) -> None:
    there, absent, fs = str(tmp_path), str(tmp_path / "absent"), FaultingFilesystem()
    for look in (status_of, is_absent, is_there):
        fs.fail_once("lstat", there, 1, errno.ENOENT)
        with pytest.raises(Appeared):
            look(there, fs)
        fs.fail_once("lstat", there, 1, errno.EIO)
        with pytest.raises((OSError, UnreadableRecord)):
            look(there, fs)
    assert status_of(absent, fs) is None and is_absent(absent, fs) and not is_there(absent, fs)
    assert is_there(there, fs) and not is_absent(there, fs)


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


def test_the_only_writer_of_a_file_is_told_that_a_read_missed_it(tmp_path) -> None:
    path, fs, told = tmp_path / "file", FaultingFilesystem(), []
    path.write_bytes(b"held")
    fs.fail_once("open_read", str(path), 1, errno.ENOENT)
    assert read_present(str(path), fs, lambda: told.append(True)) == b"held" and told == [True]
    # and one that fails again is no absence either
    fs.failing = lambda step, where: step == "open_read"
    with pytest.raises(UnreadableRecord):
        read_present(str(path), fs)

    def refuse() -> None:
        raise

    fs.failing = lambda step, where: False
    fs.fail_once("open_read", str(path), 1, errno.ENOENT)
    with pytest.raises(UnreadableRecord):
        read_present(str(path), fs, refuse)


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
