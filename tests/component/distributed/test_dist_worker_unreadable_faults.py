"""The table of faults over the recovery of an owed assignment record and of an owed evidence entry
(``ralphd.testing.distfake.faults``), for every use that rests on them.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec, frames, manifest
from ralphd.dist.worker.commands import Commands
from ralphd.dist.worker.ingest import Ingestor
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.records import ScanFailed, WorkerRecords
from ralphd.dist.worker.scan import Scanner
from ralphd.dist.worker.session import Session
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.faults import READ, FaultingFilesystem, Use, World, probe
from ralphd.testing.distfake.launcher_answers import ScriptedLauncher, drive, reply

pytestmark = pytest.mark.component

RETRANSMIT = 5
KIND = manifest.HISTORY_KIND  # which the ingestor sends, as a hello does
EXITED = {"assignment": "a-1", "epoch": 1, "outcome": "succeeded", "evidence": "child", "final": 0}


def body(n: int) -> dict:
    return {"run": f"run-{n}", "epoch": 1, "assignment": f"a-{n}", "case": "source_missing"}


def binding(kind: str = "note") -> dict:
    return {
        "run": "run-1", "epoch": 1, "assignment": "a-1", "kind": kind, "arguments": "{}",
        "principal": {"id": "local", "name": "local"},
    }


async def worker(root: Path) -> tuple[WorkerRecords, FaultingFilesystem]:
    (root / "state").mkdir(parents=True)
    (root / "runs").mkdir()
    fs = FaultingFilesystem()
    records = WorkerRecords(root / "state", fs=fs)
    await records.bind(manifests.CATALOGUE, 5)
    return records, fs


def launcher() -> ScriptedLauncher:
    found = ScriptedLauncher()
    found.answers("run-1", "a-1", reply("exited", outcome="succeeded", evidence="child"))
    return found


async def welcomed(world: World) -> Session:
    """A welcomed link's session, whose frames are noted in `world`."""
    if "session" not in world.of:
        sent = world.of["frames"] = []

        async def send(message: str) -> None:
            sent.append(json.loads(message))
            world.fs.sent(sent[-1]["type"])

        clock = world.of["clock"] = FakeClock()
        session = Session(
            store=world.records, launches=Launches(store=world.records, request=None, clock=clock, delay=float),
            send=send, node="node-a", identity="inst-a", clock=clock, retransmit_interval=RETRANSMIT,
            read_launcher=launcher().query,
        )
        welcome = frames.encode_frame(
            "welcome", link=1, attempt=1, version=frames.PROTOCOL_VERSION, catalogue=manifests.CATALOGUE,
            generation=5, positions=[],
        )
        world.of["session"] = session
        await session.handle(welcome.decode())
    return world.of["session"]


def ingestor(world: World, report, buffered=None) -> Ingestor:
    return Ingestor(
        store=world.records, query=launcher().query, report=report,
        run_root=Path(world.records.state_dir).parent / "runs", clock=FakeClock(), buffered=buffered,
    )


async def hello(world: World) -> None:
    clock = FakeClock()

    async def send(message: str) -> None:
        world.of.setdefault("hellos", []).append(json.loads(message))
        world.fs.sent("hello")

    answers = launcher()
    scanner = Scanner(
        store=world.records, bind=answers.bind, query=answers.query,
        run_root=Path(world.records.state_dir).parent / "runs", node="node-a", identity="inst-a", clock=clock,
    )
    await drive(clock, scanner.hello(1, send))


def finished_sent(world: World) -> bool:
    return any(one["type"] == "finished" for one in world.of.get("frames", ()))


# ---- an owed assignment record -------------------------------------------------------------------


def owed_record(state: str):
    """A record whose directory sync failed: at its first write, at its move to ``live`` or at its
    completion."""

    async def make(root: Path) -> World:
        records, fs = await worker(root)
        world = World(records, fs, records._assignment_path("a-1"), (ScanFailed,), {"state": state})
        if state == "finished":
            await welcomed(world)  # before there is a record: the welcome sends nothing of it
        if state != "pending":
            await records.accept(manifests.assignment_frame(1))
        if state == "finished":
            await records.mark_live("a-1")
        fs.failing = lambda step, path: step == "fsync_dir" and path == os.path.dirname(world.path)
        with pytest.raises(OSError):
            if state == "pending":
                await records.accept(manifests.assignment_frame(1))
            elif state == "live":
                await records.mark_live("a-1")
            else:
                await records.finish("a-1", EXITED)
        fs.failing = lambda step, path: False
        assert Path(world.path).exists()
        return world

    return make


async def look_up(world: World) -> None:
    world.of["found"] = world.records.durable_assignment("a-1")


def found(world: World) -> bool:
    return world.of.get("found") is not None


def advertised(world: World) -> bool:
    return any(one.get("assignment") == "a-1" for each in world.of.get("hellos", ()) for one in each.get("entries", ()))


async def admit(world: World) -> None:
    async def answered(command, bound, answer) -> None:
        raise AssertionError("no execution runs here")

    answers = launcher()
    commands = Commands(
        store=world.records, run_root=Path(world.records.state_dir).parent / "runs", query=answers.query,
        request=answers.request, clock=FakeClock(), answered=answered,
    )
    kind = frames.ABORT_KIND if world.of["state"] == "pending" else "note"  # what such a record admits
    try:
        await commands.receive("command", "c-1", binding(kind), 5)
    finally:
        commands.close()  # before an execution's first step


def logged(world: World) -> bool:
    return any(Path(world.records._command_path("c-1", suffix)).exists() for suffix in ("key", "json"))


async def report_the_record(world: World) -> None:
    """A look of the ingestor, which writes the completion that is owed, and what the link then
    publishes."""
    session = await welcomed(world)

    async def report(entry) -> None:
        raise AssertionError("there is no evidence")

    await ingestor(world, report, buffered=session.publish).ingest()


def completion_damaged(data: bytes) -> bytes:
    """The nested body of an assignment record: its completion tuple."""
    return codec.canonical_dumps({**codec.decode(data), "completion": {"assignment": "a-1"}})


def torn(data: bytes) -> bytes:
    return data[:-5]


RECORD_USES = {
    "look_up": Use(look_up, found),
    "hello": Use(hello, advertised),
    "admission": Use(admit, logged),
}
RECORD_CASES = {
    **{f"{state}-{name}": (state, use) for state in ("pending", "live", "finished") for name, use in RECORD_USES.items()},
    "finished-report": ("finished", Use(report_the_record, finished_sent)),
}


@pytest.mark.parametrize("case", RECORD_CASES)
async def test_every_fault_of_an_owed_records_recovery(tmp_path, case) -> None:
    state, use = RECORD_CASES[case]
    ran = await probe(owed_record(state), use, tmp_path, {"record": torn, "body": completion_damaged})
    for step in ("open_read", "fsync", "fsync_dir"):
        assert any(f"at {step} assignments" in one for one in ran), ran
    assert any(one.startswith("ENOENT at read_open") for one in ran), ran


# ---- an owed evidence entry ----------------------------------------------------------------------


async def owed_entry(root: Path, *, reported: bool = False) -> World:
    """An entry whose directory sync failed, beside a finished record that is durable and a logged
    command."""
    records, fs = await worker(root)
    world = World(records, fs, records._evidence_path(1), (ScanFailed,))
    await welcomed(world)
    await records.answer_command("c-9", binding(), {"answer": "refused", "result": {}, "source": "log"})
    await records.accept(manifests.assignment_frame(1))
    await records.finish("a-1", EXITED)
    if reported:
        await world.of["session"].publish()
        assert finished_sent(world)
    fs.failing = lambda step, path: step == "fsync_dir" and path == os.path.dirname(world.path)
    with pytest.raises(OSError):
        await records.log_evidence(KIND, body(1))
    fs.failing = lambda step, path: False
    assert Path(world.path).exists()
    return world


async def look_up_the_entry(world: World) -> None:
    world.of["found"] = world.records.logged_evidence(KIND, body(1))


def carried(world: World) -> bool:
    return any(one["id"] == 1 for each in world.of.get("hellos", ()) for one in each.get("evidence", ()))


async def allocate(world: World) -> None:
    await world.records.log_evidence(KIND, body(2))


def allocated(world: World) -> bool:
    return Path(world.records._evidence_path(2)).exists()


async def refuse_a_command(world: World) -> None:
    """A command that is logged with another binding is refused, and the refusal logged."""
    world.of["state"] = "other"
    await admit_as(world, "c-9", binding("other"))


async def admit_as(world: World, command: str, bound: dict) -> None:
    async def answered(command, bound, answer) -> None:
        raise AssertionError("no execution runs here")

    answers = launcher()
    commands = Commands(
        store=world.records, run_root=Path(world.records.state_dir).parent / "runs", query=answers.query,
        request=answers.request, clock=FakeClock(), answered=answered,
    )
    await commands.receive("command", command, bound, 5)


async def report_the_entry(world: World) -> None:
    async def report(entry) -> None:
        world.of.setdefault("reported", []).append(entry["id"])
        world.fs.sent("evidence")

    await ingestor(world, report).ingest()


def reported(world: World) -> bool:
    return 1 in world.of.get("reported", ())


async def report_a_finished_run(world: World) -> None:
    """The entry is met, and then the link publishes the finished run that has nothing to do with it."""
    session = await welcomed(world)
    try:
        world.records.evidence()
    finally:
        await session.publish()


ENTRY_USES = {
    "look_up": Use(look_up_the_entry, found),
    "hello": Use(hello, carried, in_turns=True),  # the header, then the scan
    "allocation": Use(allocate, allocated),
    "admission": Use(refuse_a_command, allocated),
    "evidence_report": Use(report_the_entry, reported, in_turns=True),
    # rests on the entry being read well again, not on its being durable
    "finished_report": Use(report_a_finished_run, finished_sent, needs=READ, in_turns=True),
}


async def owed_entry_beside_a_sent_report(root: Path) -> World:
    """The finished run's report was numbered and sent before the entry's sync failed; it is not
    acknowledged."""
    return await owed_entry(root, reported=True)


async def repeat_a_report(world: World) -> None:
    """The entry is met, and then a retransmission interval passes."""
    try:
        world.records.evidence()
    finally:
        world.of["clock"].advance(RETRANSMIT)
        await asyncio.gather(*list(world.of["session"]._again))


def finished_again(world: World) -> bool:
    return sum(one["type"] == "finished" for one in world.of["frames"]) > 1


def body_damaged(data: bytes) -> bytes:
    return codec.canonical_dumps({**codec.decode(data), "body": "{"})


@pytest.mark.parametrize("case", ENTRY_USES)
async def test_every_fault_of_an_owed_entrys_recovery(tmp_path, case) -> None:
    ran = await probe(owed_entry, ENTRY_USES[case], tmp_path, {"record": torn, "body": body_damaged})
    assert any(one.startswith(f"{errno.errorcode[errno.ENOENT]} at read_open") for one in ran), ran
    assert any("at open_read evidence" in one for one in ran), ran


async def test_every_fault_of_an_owed_entrys_recovery_holds_a_repeated_report(tmp_path) -> None:
    use = Use(repeat_a_report, finished_again, needs=READ, in_turns=True)
    ran = await probe(owed_entry_beside_a_sent_report, use, tmp_path, {"record": torn, "body": body_damaged})
    assert any(one.startswith("ENOENT at read_open evidence") for one in ran), ran
