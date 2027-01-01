"""What a new evidence entry, an ack, a refusal and the ingestor's reading of the reports it owes cost
does not grow with the acknowledged entries (PRD A.1), and a refusal given again logs no second entry.

Each count case runs the worker's real code over a log that holds 10 and then 1000 acknowledged
entries, and counts what the one operation does on files: the set-up is not counted.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec, frames, manifest
from ralphd.dist.protocol.durable import Filesystem, write_record
from ralphd.dist.worker.commands import Commands
from ralphd.dist.worker.ingest import Ingestor
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.session import Session
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.counting import CountingFilesystem, counted
from ralphd.testing.distfake.launcher_answers import ScriptedLauncher
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

SIZES = (10, 1000)
OWED = (9001, 9002)  # the history reports not yet acknowledged
# the ids of the acknowledged entries end here: every id has four digits at both sizes
ACKED_END = 9000
BINDING = {
    "run": "run-r", "epoch": 1, "assignment": "a-1", "kind": "note", "arguments": "{}",
    "principal": {"id": "local", "name": "local"},
}
OTHER_BINDING = {**BINDING, "arguments": '{"other":1}'}


class Unsynced(Filesystem):
    """For set-up alone."""

    def fsync(self, fd: int) -> None:
        pass

    def fsync_dir(self, directory: str) -> None:
        pass


def entry(identity: int, kind: str, body: dict, acked: bool) -> dict:
    return {"id": identity, "kind": kind, "body": codec.canonical_dumps(body).decode(), "acked": acked}


async def state_with(directory: Path, acked: int) -> WorkerRecords:
    """The records of a worker with a live run, a logged command, `acked` acknowledged entries and two
    history reports it still owes."""
    directory.mkdir()
    records = journalled.opened(WorkerRecords(directory, fs=Unsynced()))
    await records.bind(manifests.CATALOGUE, 5)
    await records.accept({**manifests.assignment_frame(1), "run": "run-r", "assignment": "a-1"})
    await records.mark_live("a-1")
    await records.begin_command("c-1", BINDING)
    (directory / "evidence").mkdir()
    entries = [entry(n, manifest.OBSERVATION_KIND, {"n": n}, True) for n in range(ACKED_END - acked, ACKED_END)]
    entries += [
        entry(n, manifest.HISTORY_KIND, {"run": "run-o", "epoch": 1, "assignment": f"a-{n}", "case": "lost"}, False)
        for n in OWED
    ]
    for one in entries:
        write_record(records._evidence_path(one["id"]), one, Unsynced())
    return records


def session_of(records: WorkerRecords) -> Session:
    async def send(message: str) -> None:
        raise AssertionError("nothing is sent")

    return Session(
        store=records, launches=Launches(store=records, request=None, clock=FakeClock(), delay=float),
        send=send, node="node-a", identity="inst-a", clock=FakeClock(), retransmit_interval=5,
        read_launcher=ScriptedLauncher().query,
    )


def commands_of(records: WorkerRecords, root: Path) -> Commands:
    async def answered(command, binding, found) -> None:
        raise AssertionError("no execution runs here")

    launcher = ScriptedLauncher()
    return Commands(
        store=records, run_root=root / "runs", query=launcher.query, request=launcher.request,
        clock=FakeClock(), answered=answered,
    )


async def refuse_position(records: WorkerRecords, root: Path) -> None:
    await session_of(records)._refuse_position("run-r", 1, 7, 6, "above_produced")


async def refuse_binding(records: WorkerRecords, root: Path) -> None:
    assert await commands_of(records, root).receive("command", "c-1", OTHER_BINDING, 6) is None


async def refuse_predecessor(records: WorkerRecords, root: Path) -> None:
    frame = frames.decode_frame(
        frames.encode_frame(
            "assignment", link=1, attempt=1, number=1,
            **{**manifests.assignment_frame(1, epoch=2), "run": "run-r", "assignment": "a-2"},
        ).decode(),
        sender=frames.CONTROLLER,
    )
    session = session_of(records)
    session._catalogue = manifests.CATALOGUE  # which the welcome says
    await session._assigned(frame)
    assert records.assignment("a-2") is None


async def new_entry(records: WorkerRecords, root: Path) -> None:
    assert await records.log_evidence(manifest.OBSERVATION_KIND, {"new": 1}) == OWED[-1] + 1


async def evidence_ack(records: WorkerRecords, root: Path) -> None:
    await records.ack_evidence(OWED[0], 6)


async def owed_reports(records: WorkerRecords, root: Path) -> None:
    reported = []

    async def report(one) -> None:
        reported.append(one["id"])

    async def query(run, assignment):
        raise AssertionError("no record is looked at")

    # the one record is finished and reported, so the look is at the reports alone
    await records.finish("a-1", manifests.completion(1))
    ingestor = Ingestor(store=records, query=query, report=report, run_root=root / "runs", clock=FakeClock())
    await ingestor.ingest()
    assert reported == list(OWED)


Case = Callable[[WorkerRecords, Path], Awaitable[None]]
CASES: tuple[Case, ...] = (new_entry, evidence_ack, refuse_position, refuse_binding, refuse_predecessor, owed_reports)


async def work_of(case: Case, root: Path, acked: int) -> Counter[str]:
    root.mkdir()
    await state_with(root / "state", acked)
    fs = CountingFilesystem()
    records = journalled.opened(WorkerRecords(root / "state", fs=fs))
    with counted(fs) as work:
        await case(records, root)
    return work


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.__name__)
async def test_the_work_does_not_grow_with_the_acknowledged_entries(tmp_path, case: Case) -> None:
    few, many = [await work_of(case, tmp_path / f"of-{size:05d}", size) for size in SIZES]
    assert few, "nothing was counted"
    assert many == few


# ---- one refusal, one entry -----------------------------------------------------------------------


REFUSALS: tuple[tuple[str, Case], ...] = (
    (manifest.ACK_REFUSAL_KIND, refuse_position),
    (manifest.BINDING_REFUSAL_KIND, refuse_binding),
    (manifest.PREDECESSOR_KIND, refuse_predecessor),
)


@pytest.mark.parametrize("restarted", [False, True], ids=["same_process", "after_a_restart"])
@pytest.mark.parametrize("acked", [False, True], ids=["unacknowledged", "acknowledged"])
async def test_a_refusal_given_again_logs_no_second_entry(tmp_path, acked: bool, restarted: bool) -> None:
    await state_with(tmp_path / "state", 0)
    records = journalled.opened(WorkerRecords(tmp_path / "state"))
    for _, refuse in REFUSALS:
        await refuse(records, tmp_path)
    logged = records.evidence()
    refused = [one for one in logged if one["id"] not in OWED]
    assert [one["kind"] for one in refused] == [kind for kind, _ in REFUSALS]
    if acked:
        for one in refused:
            await records.ack_evidence(one["id"], 6)
    if restarted:
        records = journalled.opened(WorkerRecords(tmp_path / "state"))
    for _, refuse in REFUSALS:
        await refuse(records, tmp_path)
    assert len(list((tmp_path / "state" / "evidence").iterdir())) == len(OWED) + len(REFUSALS)
    assert records.evidence() == ([one for one in logged if one["id"] in OWED] if acked else logged)
