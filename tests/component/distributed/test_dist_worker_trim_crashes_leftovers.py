"""The temporary files that trims of event buffers leave behind: only the start of the worker process
removes them, only those, under the worker's lock and after the format is admitted.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import tempfile
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.lock import try_lock_directory
from ralphd.dist.protocol import codec, upgrade
from ralphd.dist.protocol.durable import Filesystem
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.records import WorkerRecords
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.faults import FaultingFilesystem
from tests.component.distributed.test_dist_worker_buffer_facts import RUN, event, line
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

ASSIGNMENT = manifests.assignment_frame(1)


class Installed:
    """An installation with a buffer, the leftover of a trim of it, and other temporary files."""

    def __init__(self, root: Path) -> None:
        root.mkdir(mode=0o700)
        self.state, self.runs = root / "state", root / "runs"
        self.config = root / "worker.json"
        self.config.write_bytes(codec.canonical_dumps({
            "node": "node-a", "controller_url": "ws://127.0.0.1:9", "state_dir": str(self.state),
            "run_root": str(self.runs), "launcher_socket": str(root / "launcher.sock"),
            "heartbeat_interval": 5, "heartbeat_deadline": 15, "backoff_base": 1, "backoff_ceiling": 30,
            "retransmit_interval": 2,
        }))
        assert worker_start.main(["--init", str(self.config)]) == 0

        async def write() -> str:
            records = WorkerRecords(self.state)
            await records.bind(manifests.CATALOGUE, 5)
            await records.accept(ASSIGNMENT)
            await records.buffer_event(event(1))
            await records.move_watermark(RUN, 1, 1)
            return records._buffer_path(RUN, 1)

        self.buffer = Path(asyncio.run(write()))
        self.leftover = self.temporary(self.buffer.parent, self.buffer.name)
        # none of these is a trim's: beside no buffer, or not one that a replacement makes
        self.others = [
            self.temporary(self.state / "assignments", next((self.state / "assignments").iterdir()).name),
            self.temporary(self.state / "watermarks", next((self.state / "watermarks").iterdir()).name),
            self.temporary(self.state / "events", "somebody"),
            self.temporary(self.state, upgrade.STATE_MARK),
        ]

    def temporary(self, directory: Path, name: str) -> Path:
        """A file as a replacement of `name` leaves it when its process ends before the rename."""
        with tempfile.NamedTemporaryFile(dir=directory, prefix=f".{name}.", suffix=".tmp", delete=False) as made:
            made.write(line(1))
        return Path(made.name)

    def kept(self) -> None:
        assert self.leftover.exists() and all(one.exists() for one in self.others)


@pytest.fixture
def installed(tmp_path) -> Installed:
    return Installed(tmp_path / "worker")


class Unremovable(Filesystem):
    def unlink(self, path: str) -> None:
        raise OSError(errno.EIO, "no unlink", path)


def serving(monkeypatch, begun: list):
    """The `serve` of a start that goes as far as the link, and stops there."""

    async def serve(worker, config, installation) -> None:
        linked = asyncio.Event()

        async def link(*args, **kwargs) -> None:
            linked.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(worker_start, "stay_linked", link)
        running = asyncio.ensure_future(worker_start.serve_forever(worker, config, installation))
        try:
            await wait_for_event_async(lambda: linked.is_set() or running.done() or None, what="the worker's start")
        finally:
            begun.append(linked.is_set())
            running.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await running

    return serve


def test_a_start_removes_the_leftover_of_a_trim_and_no_other_file(installed, monkeypatch) -> None:
    begun: list = []
    assert worker_start.main([str(installed.config)], serve=serving(monkeypatch, begun)) == 0
    assert begun == [True]
    assert not installed.leftover.exists()
    assert all(one.exists() for one in installed.others)
    assert installed.buffer.read_bytes() == line(1)


def test_the_leftover_is_gone_before_the_start_does_anything_else(installed, monkeypatch) -> None:
    order: list = []
    unfinish = WorkerRecords.unfinish_begun

    async def looking(records) -> set:
        order.append(installed.leftover.exists())
        return await unfinish(records)

    monkeypatch.setattr(WorkerRecords, "unfinish_begun", looking)
    assert worker_start.main([str(installed.config)], serve=serving(monkeypatch, [])) == 0
    assert order == [False]


def test_a_start_that_is_refused_for_the_lock_keeps_the_leftover(installed, monkeypatch, capsys) -> None:
    begun: list = []
    held = try_lock_directory(str(installed.state))
    try:
        assert worker_start.main([str(installed.config)], serve=serving(monkeypatch, begun)) == 1
    finally:
        held.release()
    assert capsys.readouterr().err.startswith(f"worker: {worker_start.LOCKED}: ")
    assert begun == []
    installed.kept()


def test_a_start_over_an_undrained_b1_directory_keeps_the_leftover(installed, monkeypatch, capsys) -> None:
    # b1's, and its assignment is pending
    upgrade.write_mark(str(installed.state / upgrade.STATE_MARK), value=upgrade.B1_FORMAT)
    begun: list = []
    assert worker_start.main([str(installed.config)], serve=serving(monkeypatch, begun)) == 1
    assert capsys.readouterr().err.startswith(f"worker: {upgrade.UNDRAINED}: ")
    assert begun == [False]
    installed.kept()


def test_opening_the_records_keeps_the_leftover(installed) -> None:
    async def read() -> None:
        records = WorkerRecords(installed.state)
        await records.require_format()  # a directory it may not keep is raised
        assert records.buffer(RUN, 1) == [event(1)]
        async with records.scan() as scan:
            assert scan.snapshot().buffered[RUN, 1] == [event(1)]

    asyncio.run(read())
    installed.kept()


def test_identity_keeps_the_leftover(installed) -> None:
    assert worker_start.main(["identity", str(installed.config)]) == 0
    installed.kept()


@pytest.mark.parametrize("failing", ["list_dir", "unlink"])
async def test_a_leftover_that_cannot_be_removed_stops_no_start(installed, failing: str, capsys) -> None:
    fs = FaultingFilesystem() if failing == "list_dir" else Unremovable()
    records = WorkerRecords(installed.state, fs=fs)
    if failing == "list_dir":
        fs.failing = lambda step, path: step == failing and path == str(installed.buffer.parent)
    await records.drop_trim_leftovers()
    assert installed.leftover.exists()
    assert "events" in capsys.readouterr().err
    assert records.buffer(RUN, 1) == [event(1)]
