"""What a command, an `assignment` frame and a launch retry cost a worker does not grow with its
finished runs (PRD A.1).

Each case runs the worker's real code over a state directory that holds 10 and then 1000 finished
runs, and counts what the one operation does on files: the set-up is not counted.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import frames
from ralphd.dist.protocol.authority_dir import ASSIGNED_FIELDS
from ralphd.dist.protocol.durable import Filesystem, write_record
from ralphd.dist.worker.commands import Commands
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.session import Session
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.counting import CountingFilesystem, counted
from ralphd.testing.distfake.launcher_answers import ScriptedLauncher, reply
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

SIZES = (10, 1000)


class Unsynced(Filesystem):
    """For set-up alone."""

    def fsync(self, fd: int) -> None:
        pass

    def fsync_dir(self, directory: str) -> None:
        pass


def assigned(run: str, assignment: str, epoch: int = 1) -> dict:
    return {**manifests.assignment_frame(1, epoch=epoch), "run": run, "assignment": assignment}


async def state_with(directory: Path, finished: int) -> WorkerRecords:
    """The records of a worker that has `finished` finished runs."""
    directory.mkdir()
    records = journalled.opened(WorkerRecords(directory, fs=Unsynced()))
    await records.bind(manifests.CATALOGUE, 5)
    (directory / "assignments").mkdir()
    for n in range(finished):
        assignment = f"a-fin-{n:05d}"
        write_record(
            records._assignment_path(assignment),
            {
                # what a record takes of its frame
                **{k: v for k, v in assigned(f"fin-{n:05d}", assignment).items() if k in ASSIGNED_FIELDS},
                "state": "finished",
                "completion": {**manifests.completion(1), "assignment": assignment},
                "reason": None,
                "history": True,
            },
            Unsynced(),
        )
    return records


Operation = Callable[[], Awaitable[None]]
Case = Callable[[WorkerRecords, Path, Callable[[], WorkerRecords]], Awaitable[Operation]]


async def accept_new(setup, root, started) -> Operation:
    records = started()

    async def operation() -> None:
        assert (await records.accept(assigned("run-n", "a-n")))["state"] == "pending"

    return operation


async def accept_resumed(setup, root, started) -> Operation:
    await setup.accept(assigned("run-r", "a-1"))
    await setup.finish("a-1", manifests.completion(1))
    records = started()

    async def operation() -> None:
        assert (await records.accept(assigned("run-r", "a-2", epoch=2)))["state"] == "pending"

    return operation


def command_of(records: WorkerRecords, root: Path) -> Callable[[], Awaitable[dict | None]]:
    async def answered(command, binding, found) -> None:
        raise AssertionError("no execution runs here")

    launcher = ScriptedLauncher()
    commands = Commands(
        store=records, run_root=root / "runs", query=launcher.query, request=launcher.request,
        clock=FakeClock(), answered=answered,
    )
    binding = {
        "run": "run-r", "epoch": 1, "assignment": "a-1", "kind": "note", "arguments": "{}",
        "principal": {"id": "local", "name": "local"},
    }

    async def receive() -> dict | None:
        try:
            return await commands.receive("command", "c-1", binding, 6)
        finally:
            commands.close()  # before the execution's first step

    return receive


async def admitted_command(setup, root, started) -> Operation:
    await setup.accept(assigned("run-r", "a-1"))
    await setup.mark_live("a-1")
    records = started()
    receive = command_of(records, root)

    async def operation() -> None:
        assert await receive() is None
        assert records.command("c-1")["state"] == "begin"

    return operation


async def superseded_command(setup, root, started) -> Operation:
    await setup.accept(assigned("run-r", "a-1"))
    await setup.mark_live("a-1")
    await setup.accept(assigned("run-r", "a-2", epoch=2))
    receive = command_of(started(), root)

    async def operation() -> None:
        assert (await receive())["answer"] == "superseded"

    return operation


async def launch_retry(setup, root, started) -> Operation:
    await setup.accept(assigned("run-n", "a-n"))
    asked = []

    async def refuses(message):
        asked.append(message["assignment"])
        return {"ok": False, "reason": "busy"}

    launches = Launches(store=started(), request=refuses, clock=FakeClock(), delay=float)
    journalled.launch_grant(launches, "a-n")
    assert not await launches.start_pending()

    async def operation() -> None:
        assert not await launches.start_pending()
        assert asked == ["a-n", "a-n"]

    return operation


async def predecessor_and_position(setup, root, started) -> Operation:
    await setup.accept(assigned("run-r", "a-1"))
    await setup.finish("a-1", manifests.completion(1))
    await setup.buffer_event({
        "run": "run-r", "epoch": 1, "seq": 1, "device": "8", "inode": "42",
        "start": 0, "end": 10, "sha256": "h1", "chain": "c1",
    })
    records = started()
    launcher = ScriptedLauncher()
    launcher.answers("run-r", "a-1", reply("exited", outcome="succeeded", evidence="child"))

    async def send(message: str) -> None:
        raise AssertionError("nothing is sent")

    session = Session(
        store=records, launches=Launches(store=records, request=None, clock=FakeClock(), delay=float),
        send=send, node="node-a", identity="inst-a", clock=FakeClock(), retransmit_interval=5,
        read_launcher=launcher.query,
    )
    frame = frames.decode_frame(
        frames.encode_frame(
            "assignment", link=1, attempt=1, number=1, **assigned("run-r", "a-2", epoch=2)
        ).decode(),
        sender=frames.CONTROLLER,
    )

    async def operation() -> None:
        assert await session._predecessor(frame) == (True, None)
        assert session._out_of_range("run-r", 1, 1) is None
        assert session._out_of_range("run-r", 1, 2) == "above_produced"
        assert session._out_of_range("run-r", 3, 1) == "not_held"

    return operation


CASES: tuple[Case, ...] = (
    accept_new, accept_resumed, admitted_command, superseded_command, launch_retry, predecessor_and_position,
)


async def work_of(case: Case, root: Path, finished: int) -> Counter[str]:
    root.mkdir()
    setup = await state_with(root / "state", finished)
    fs = CountingFilesystem()
    operation = await case(setup, root, lambda: journalled.opened(WorkerRecords(root / "state", fs=fs)))
    with counted(fs) as work:
        await operation()
    return work


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.__name__)
async def test_the_work_does_not_grow_with_the_finished_runs(tmp_path, case: Case) -> None:
    few, many = [await work_of(case, tmp_path / f"of-{size:05d}", size) for size in SIZES]
    assert few, "nothing was counted"
    assert many == few
