"""The worker's durable records and their one serializer (P.1 worker, P.2 lines 2 and 5-9, P.6).

Records are written to a real temporary directory and read back by a second `WorkerRecords`, as a
restarted worker reads them. The last part starts ``python -m ralphd.dist.worker``, in process and as
a child, against a state directory another worker holds.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tests.event_wait import wait_bound
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.controller.manifest_transition import apply_hello
from ralphd.dist.lock import try_lock_directory
from ralphd.dist.protocol import seam, upgrade
from ralphd.dist.protocol.authority_dir import AuthorityDir
from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.store import catalogue as store
from ralphd.dist.worker import records as layout
from ralphd.dist.worker import start as worker_start
from ralphd.dist.worker.records import Place, RecordConflict, ScanFailed, WorkerRecords
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.fs import RecordingFilesystem

pytestmark = pytest.mark.component

PAYLOAD = "{}"
FRAME = {
    "type": "assignment",  # the envelope is no part of the record
    "run": "run-1",
    "assignment": "a-1",
    "job": "job-1",
    "epoch": 1,
    "node": "node-a",
    "installation": "inst-a",
    "catalogue": manifests.CATALOGUE,
    "generation": 2,
    "payload": PAYLOAD,
    "sha256": hashlib.sha256(PAYLOAD.encode()).hexdigest(),
    "stop_timeout_seconds": 30,
}
BINDING = {"run": "run-1", "epoch": 1, "assignment": "a-1", "kind": "note", "arguments": "{}", "principal": {"id": "local", "name": "local"}}
REPLY = {"answer": "ok", "result": 1, "source": "engine"}
LOST_HISTORY = {"run": "run-1", "epoch": 1, "assignment": "a-1", "case": "source_missing"}
EXITED = {"assignment": "a-1", "epoch": 1, "outcome": "succeeded", "evidence": "child", "final": 3}
CANCELLED = {"assignment": "a-1", "epoch": 1, "outcome": "aborted", "evidence": "cancelled", "final": 0}


def event(seq: int, run: str = "run-1", epoch: int = 1) -> dict:
    return {
        "run": run, "epoch": epoch, "seq": seq, "device": "8", "inode": "42",
        "start": (seq - 1) * 10, "end": seq * 10, "sha256": f"h{seq}", "chain": f"c{seq}",
    }


def reopen(records: WorkerRecords) -> WorkerRecords:
    """What a restarted worker reads."""
    return WorkerRecords(records.state_dir)


@pytest.fixture
def records(tmp_path) -> WorkerRecords:
    (tmp_path / "state").mkdir()
    return WorkerRecords(tmp_path / "state")


def one_file(records: WorkerRecords, directory: str, suffix: str = "") -> Path:
    found = [p for p in (Path(records.state_dir) / directory).iterdir() if p.name.endswith(suffix)]
    assert len(found) == 1, found
    return found[0]


async def scan_of(records: WorkerRecords):
    async with records.scan() as scan:
        return scan.snapshot()


# ---- assignment records --------------------------------------------------------------------------


async def test_an_assignment_goes_pending_live_finished_and_never_back(records) -> None:
    pending = await records.accept(FRAME)
    assert (pending["state"], pending["completion"], pending["payload"]) == ("pending", None, PAYLOAD)
    assert reopen(records).assignment("a-1") == pending
    assert (await records.mark_live("a-1"))["state"] == "live"
    assert (await records.accept(FRAME))["state"] == "live"  # a resend moves nothing
    with pytest.raises(RecordConflict):
        await records.never_start("a-1", CANCELLED)  # an engine ran
    done = await records.finish("a-1", EXITED)
    assert (done["state"], done["completion"]) == ("finished", EXITED)
    assert await records.finish("a-1", dict(EXITED)) == done
    for move in (
        records.mark_live("a-1"),
        records.never_start("a-1", CANCELLED),
        records.finish("a-1", {**EXITED, "final": 4}),  # the tuple never changes
    ):
        with pytest.raises(RecordConflict):
            await move
    assert (await records.accept(FRAME))["state"] == "finished"
    assert reopen(records).assignment("a-1") == done


async def test_a_pending_assignment_can_end_never_started_holding_tuple_and_reason(records) -> None:
    await records.accept(FRAME)
    held = await records.never_start("a-1", CANCELLED, "abort")
    assert (held["state"], held["completion"], held["reason"]) == ("never_started", CANCELLED, "abort")
    for move in (records.mark_live("a-1"), records.finish("a-1", EXITED)):
        with pytest.raises(RecordConflict):
            await move
    assert reopen(records).assignment("a-1") == held


async def test_an_exit_seen_before_live_finishes_a_pending_record(records) -> None:
    await records.accept(FRAME)
    assert (await records.finish("a-1", EXITED))["state"] == "finished"


@pytest.mark.parametrize(
    ("finish", "completion"),
    [
        (True, CANCELLED),
        (True, {**EXITED, "outcome": "odd"}),
        (True, {**EXITED, "epoch": 2}),
        (False, EXITED),
        (False, {**CANCELLED, "outcome": "failed"}),
        (False, {**CANCELLED, "final": 1}),
    ],
)
async def test_a_tuple_of_another_form_is_never_recorded(records, finish: bool, completion: dict) -> None:
    await records.accept(FRAME)
    write = records.finish if finish else records.never_start
    with pytest.raises(RecordConflict):
        await write("a-1", completion)
    assert records.assignment("a-1")["state"] == "pending"


async def test_another_assignment_under_a_known_id_is_refused(records) -> None:
    await records.accept(FRAME)
    before = records.assignment("a-1")
    for changed in ({"payload": '{"x":1}'}, {"epoch": 2}, {"job": "job-2"}):
        with pytest.raises(RecordConflict):
            await records.accept({**FRAME, **changed})
    assert records.assignment("a-1") == before


# ---- the command log -----------------------------------------------------------------------------


async def test_a_command_begins_then_is_done_or_unfinished_and_stays(records) -> None:
    begun = await records.begin_command("c-1", BINDING)
    assert begun == {"command": "c-1", "state": "begin", "binding": BINDING, "reply": None}
    assert await records.begin_command("c-1", BINDING) == begun
    done = await records.answer_command("c-1", BINDING, REPLY)
    assert (done["state"], done["reply"]) == ("done", REPLY)
    # a repeat changes nothing, another answer or binding is refused
    assert await records.begin_command("c-1", BINDING) == done
    assert await records.answer_command("c-1", BINDING, {**REPLY, "source": "log"}) == done
    for write in (
        records.answer_command("c-1", BINDING, {**REPLY, "result": 2}),
        records.begin_command("c-1", {**BINDING, "kind": "other"}),
        records.mark_unfinished("c-1"),
        records.mark_unfinished("c-9"),
    ):
        with pytest.raises(RecordConflict):
            await write
    assert reopen(records).command("c-1") == done

    await records.begin_command("c-2", BINDING)
    unfinished = await records.mark_unfinished("c-2")
    assert (unfinished["state"], unfinished["reply"]) == ("unfinished", None)
    with pytest.raises(RecordConflict):
        await records.answer_command("c-2", BINDING, REPLY)
    assert await records.begin_command("c-2", BINDING) == unfinished
    assert reopen(records).command("c-2") == unfinished
    assert records.command("c-9") is None


async def test_a_negative_answer_needs_no_begin_and_any_result_and_id_fit(records) -> None:
    command = "../" + "x" * 600  # a client's id is no file name
    deep: object = 0
    for _ in range(3000):
        deep = [deep]
    await records.answer_command(command, BINDING, {"answer": "superseded", "result": deep, "source": "log"})
    (logged,) = reopen(records).commands()
    assert (logged.run, logged.assignment, logged.entry["command"]) == ("run-1", "a-1", command)
    assert logged.entry["state"] == "done"
    assert logged.entry["reply"]["answer"] == "superseded"


async def test_a_key_without_a_log_never_began(records) -> None:
    await records.begin_command("c-1", BINDING)
    one_file(records, layout.COMMANDS_DIR, ".json").unlink()
    assert records.command("c-1") is None and records.commands() == []
    assert (await records.begin_command("c-1", BINDING))["state"] == "begin"


# ---- evidence, buffer, watermarks ----------------------------------------------------------------


async def test_evidence_stays_until_its_ack_and_no_id_comes_twice(records) -> None:
    first = await records.log_evidence("kind", {"n": 1})
    second = await records.log_evidence("kind", {"n": 2})
    assert (first, second) == (1, 2)
    await records.ack_evidence(second)
    await records.ack_evidence(second)
    assert reopen(records).evidence() == [{"id": 1, "kind": "kind", "body": {"n": 1}}]
    assert await reopen(records).log_evidence("kind", {}) == 3
    with pytest.raises(RecordConflict):
        await records.ack_evidence(9)


async def test_the_buffer_is_trimmed_only_below_the_watermark_and_never_its_last_record(records) -> None:
    for seq in (1, 2, 3):
        await records.buffer_event(event(seq))
    await records.buffer_event(event(3))  # the same record again is one record
    await records.buffer_event(event(1, run="run-2"))
    for wrong in (event(5), event(2), {**event(3), "sha256": "other"}):
        with pytest.raises(RecordConflict):
            await records.buffer_event(wrong)
    assert [r["seq"] for r in reopen(records).buffer("run-1", 1)] == [1, 2, 3]

    await records.move_watermark("run-1", 1, 0)
    await records.move_watermark("run-1", 1, 1)
    assert reopen(records).buffer("run-1", 1) == [event(1), event(2), event(3)]  # none is below 1
    await records.move_watermark("run-1", 1, 2)
    assert reopen(records).buffer("run-1", 1) == [event(2), event(3)]  # the event at it stays
    await records.move_watermark("run-1", 1, 1)  # never down
    assert records.watermark("run-1", 1) == 2
    await records.move_watermark("run-1", 1, 3)
    assert reopen(records).buffer("run-1", 1) == [event(3)]
    await records.buffer_event(event(4))
    assert [r["seq"] for r in records.buffer("run-1", 1)] == [3, 4]
    await records.move_watermark("run-1", 1, 9)
    assert reopen(records).buffer("run-1", 1) == [event(4)]  # never its last record
    assert records.watermarks() == [{"run": "run-1", "epoch": 1, "position": 9}]
    assert [r["seq"] for r in records.buffer("run-2", 1)] == [1]


@pytest.mark.parametrize("torn", [b'{"chain":"c3"', b'{"chain":\n', b"\x00\x00\x00"])
async def test_a_torn_last_buffer_record_is_dropped_and_read_again(records, torn: bytes) -> None:
    for seq in (1, 2):
        await records.buffer_event(event(seq))
    with open(one_file(records, layout.EVENTS_DIR), "ab") as handle:
        handle.write(torn)
    restarted = reopen(records)
    assert restarted.buffer("run-1", 1) == [event(1), event(2)]  # resume from offset 20
    assert (await scan_of(restarted)).buffered == {("run-1", 1): [event(1), event(2)]}
    await restarted.buffer_event(event(3))
    assert reopen(records).buffer("run-1", 1) == [event(1), event(2), event(3)]


async def test_a_bad_record_before_the_last_fails_the_scan(records) -> None:
    for seq in (1, 2):
        await records.buffer_event(event(seq))
    path = one_file(records, layout.EVENTS_DIR)
    path.write_bytes(b"{\n" + path.read_bytes())
    with pytest.raises(ScanFailed):
        await scan_of(reopen(records))


# ---- the attempt number, the binding and the highest generation ----------------------------------


async def test_every_dial_is_counted_durably_before_it_is_made(records) -> None:
    dialled: list[tuple[int, int]] = []

    async def connect(attempt: int) -> None:
        dialled.append((attempt, reopen(records).attempt()))
        if attempt < 3:
            raise ConnectionRefusedError

    for _ in range(2):
        with pytest.raises(ConnectionRefusedError):
            await records.dial(connect)
    await records.dial(connect)
    await reopen(records).dial(connect)  # a restarted worker goes on counting
    assert dialled == [(1, 1), (2, 2), (3, 3), (4, 4)]
    (Path(records.state_dir) / layout.ATTEMPT_FILE).write_bytes(b"{")
    with pytest.raises(UnreadableRecord):
        await records.dial(connect)
    assert len(dialled) == 4  # never counted from 0 again, never dialled


async def test_the_binding_keeps_one_catalogue_and_the_highest_generation(records) -> None:
    assert records.binding() == {"catalogue": None, "generation": None}
    await records.bind(manifests.CATALOGUE, 4)
    await records.see_generation(9)
    await records.see_generation(5)
    await records.bind(manifests.CATALOGUE, 6)
    assert reopen(records).binding() == {"catalogue": manifests.CATALOGUE, "generation": 9}
    with pytest.raises(RecordConflict):
        await records.bind("cat-other", 20)
    assert records.binding() == {"catalogue": manifests.CATALOGUE, "generation": 9}


@pytest.mark.parametrize(
    "caused",
    [
        lambda r: r.accept({**FRAME, "generation": 11}),
        lambda r: r.begin_command("c-1", BINDING, generation=11),
        lambda r: r.answer_command("c-1", BINDING, REPLY, generation=11),
        lambda r: r.ack_evidence(1, generation=11),
        lambda r: r.move_watermark("run-1", 1, 0, generation=11),
    ],
    ids=["assignment", "command", "lookup", "evidence_ack", "event_ack"],
)
async def test_the_generation_is_kept_with_the_write_a_frame_causes(records, caused) -> None:
    await records.bind(manifests.CATALOGUE, 2)
    await records.log_evidence("kind", {})
    await caused(records)
    assert reopen(records).binding() == {"catalogue": manifests.CATALOGUE, "generation": 11}


# ---- one serializer ------------------------------------------------------------------------------

# every write, each on records prepared by `prepare`
def _drop_a_trim_leftover(records):
    # it writes only where a trim left a file behind
    path = Path(records._buffer_path("run-1", 1))
    (path.parent / f".{path.name}.left.tmp").write_bytes(b"")
    return records.drop_trim_leftovers()


def _require_format_of_a_drained(records):
    # it writes the mark only over a drained directory, and `prepare` leaves a pending record
    shutil.rmtree(Path(records.state_dir) / "assignments")
    return records.require_format()


def _number_a_request(records):
    # it numbers requests in an authority directory, which holds the assignment already
    root = Path(records.state_dir).parent / "runs"
    root.mkdir(mode=0o700, exist_ok=True)  # a test that runs every write may have made it
    with AuthorityDir(root).locked() as held:
        held.assign(FRAME)
    records.authority = AuthorityDir(root, fs=records.fs)
    return records.number_request(FRAME["run"], FRAME["assignment"])


def _keeping_an_authority_directory(records):
    root = Path(records.state_dir).parent / "runs"
    root.mkdir(mode=0o700, exist_ok=True)  # a test that runs every write may have made it
    records.authority = AuthorityDir(root, fs=records.fs)
    return records


WRITES = {
    "bind": lambda r: r.bind(manifests.CATALOGUE, 30),
    "see_generation": lambda r: r.see_generation(30),
    "next_attempt": lambda r: r.next_attempt(),
    "dial": lambda r: r.dial(lambda attempt: asyncio.sleep(0)),
    "accept": lambda r: r.accept({**FRAME, "assignment": "a-9"}),
    "mark_live": lambda r: r.mark_live("a-1"),
    "finish": lambda r: r.finish("a-1", EXITED),
    "never_start": lambda r: r.never_start("a-1", CANCELLED),
    "begin_command": lambda r: r.begin_command("c-9", BINDING),
    "answer_command": lambda r: r.answer_command("c-1", BINDING, REPLY),
    "mark_unfinished": lambda r: r.mark_unfinished("c-1"),
    "unfinish_begun": lambda r: r.unfinish_begun(),
    "log_evidence": lambda r: r.log_evidence("kind", {}),
    "log_lost_history": lambda r: r.log_lost_history(LOST_HISTORY),
    "settle_evidence": lambda r: r.settle_evidence(),
    "ack_evidence": lambda r: r.ack_evidence(1),
    "buffer_event": lambda r: r.buffer_event(event(2)),
    "move_watermark": lambda r: r.move_watermark("run-1", 1, 1),
    "record_source": lambda r: r.record_source("run-1", 1, "1", "2"),
    "require_format": lambda r: _require_format_of_a_drained(r),
    "drop_trim_leftovers": lambda r: _drop_a_trim_leftover(r),
    "number_request": lambda r: _number_a_request(r),
    "refuse": lambda r: _keeping_an_authority_directory(r).refuse("stop", "run-1", 1, "a-1", "copy"),
    "retire": lambda r: _keeping_an_authority_directory(r).retire("removed", []),
    "abort_proven": lambda r: _keeping_an_authority_directory(r).abort_proven("c-1", BINDING),
    "complete_from_authority": lambda r: _keeping_an_authority_directory(r).complete_from_authority(),
    "owed_stops": lambda r: _keeping_an_authority_directory(r).owed_stops(),
}
READS = {
    "binding": (),
    "attempt": (),
    "assignment": ("a-1",),
    "durable_assignment": ("a-1",),
    "assignment_in_turns": ("a-1", 8),
    "found_unreadable": (),
    "assignment_stamp": ("a-1",),
    "assignments": (),
    "owing": (),
    "later": ("run-1", 0),
    "at_epoch": ("run-1", 1),
    "pending": (),
    "command": ("c-1",),
    "commands": (),
    "unfinished_commands": (),
    "evidence": (),
    "evidence_owed": (),
    "evidence_acknowledged": ("ack_refusal", {}),
    "logged_evidence": ("ack_refusal", {}),
    "watermark": ("run-1", 1),
    "watermarks": (),
    "buffer": ("run-1", 1),
    "last_buffered": ("run-1", 1),
    "next_buffered": ("run-1", 1, 0, Place()),
    "source": ("run-1", 1),
    "live_owed": ("a-1",),
    "completion_owed": ("a-1",),
    "assigned": ("run-1", 1),
    "more_buffered": ("run-1", 1, 0),
    "changed_since": (0,),
    "accepted_since": (0,),
    "stops_owed": ("run-1",),
}


async def prepare(tmp_path) -> tuple[WorkerRecords, RecordingFilesystem]:
    (tmp_path / "state").mkdir()
    fs = RecordingFilesystem()
    records = WorkerRecords(tmp_path / "state", fs=fs)
    await records.accept(FRAME)
    await records.begin_command("c-1", BINDING)
    await records.log_evidence("kind", {})
    await records.buffer_event(event(1))
    fs.ops.clear()
    return records, fs


async def turns() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


def test_every_method_of_the_records_is_listed_as_a_write_or_a_read() -> None:
    public = {name: found for name, found in vars(WorkerRecords).items() if not name.startswith("_")}
    assert {name for name, found in public.items() if inspect.iscoroutinefunction(found)} == set(WRITES)
    assert set(public) - set(WRITES) == {*READS, "scan"}


@pytest.mark.parametrize("write", WRITES)
async def test_no_write_runs_while_a_scan_is_open(tmp_path, write: str) -> None:
    records, fs = await prepare(tmp_path)
    async with records.scan():
        waiting = asyncio.ensure_future(WRITES[write](records))
        await turns()
        assert not waiting.done() and fs.ops == []
    await waiting
    assert fs.ops


@pytest.mark.parametrize("read", READS)
async def test_a_read_writes_nothing(tmp_path, read: str) -> None:
    records, fs = await prepare(tmp_path)
    found = getattr(records, read)(*READS[read])
    if inspect.isgenerator(found):
        assert list(found)  # to its end
    assert fs.ops == []


async def test_a_scan_appends_its_own_evidence_and_its_writes_wait_their_turn(tmp_path) -> None:
    records, _fs = await prepare(tmp_path)
    ran: list[str] = []

    async def queued(name: str, write) -> None:
        await write
        ran.append(name)

    async def second_scan() -> None:
        async with records.scan():
            ran.append("scan")

    async with records.scan() as scan:
        waiting = [
            asyncio.ensure_future(queued("first", records.see_generation(1))),
            asyncio.ensure_future(second_scan()),
            asyncio.ensure_future(queued("last", records.see_generation(2))),
        ]
        await turns()
        assert scan.log_evidence("kind", {"seen": True}) == 2
        assert [e["id"] for e in scan.snapshot().evidence] == [1, 2]
        await turns()
        assert ran == []
    await asyncio.gather(*waiting)
    assert ran == ["first", "scan", "last"]
    with pytest.raises(RuntimeError):
        scan.log_evidence("kind", {})


async def test_every_record_is_durable_when_its_write_returns(tmp_path) -> None:
    records, fs = await prepare(tmp_path)
    for write in ("accept", "begin_command", "log_evidence", "next_attempt", "buffer_event"):
        fs.ops.clear()
        await WRITES[write](records)
        written = [index for index, op in enumerate(fs.ops) if op.op == "write"]
        assert written, write
        for index in written:
            after = fs.ops[index + 1 :]
            assert any(op.op == "fsync" and op.path == fs.ops[index].path for op in after), write
        for index, op in enumerate(fs.ops):
            if op.op == "rename":
                directory = os.path.dirname(op.target)
                assert ("fsync_dir", directory) in [(o.op, o.path) for o in fs.ops[index:]], write


async def test_a_restart_makes_durable_what_it_finds(tmp_path) -> None:
    records, _ = await prepare(tmp_path)
    fs = RecordingFilesystem()
    await WorkerRecords(records.state_dir, fs=fs).require_format()  # what a start does first
    synced = {op.path for op in fs.ops if op.op in ("fsync", "fsync_dir")}
    root = records.state_dir
    for name in (layout.ASSIGNMENTS_DIR, layout.COMMANDS_DIR, layout.EVIDENCE_DIR, layout.EVENTS_DIR):
        assert os.path.join(root, name) in synced
    assert str(one_file(records, layout.EVENTS_DIR)) in synced and root in synced


# ---- what cannot be read -------------------------------------------------------------------------


@pytest.mark.parametrize("damage", ["torn", "empty", "another_binding", "misfiled_key_gone"])
async def test_an_unreadable_command_entry_is_command_unproven(records, tmp_path, damage: str) -> None:
    await records.accept(FRAME)
    await records.begin_command("c-1", BINDING)
    log = one_file(records, layout.COMMANDS_DIR, ".json")
    if damage == "torn":
        log.write_bytes(log.read_bytes()[:-9])
    elif damage == "empty":
        log.write_bytes(b"")
    elif damage == "another_binding":
        log.write_bytes(log.read_bytes().replace(b'"run":"run-1"', b'"run":"run-2"'))
    else:
        log.write_bytes(log.read_bytes().replace(b'"state":"begin"', b'"state":"done"'))
    snapshot = await scan_of(reopen(records))  # the scan itself goes on
    (logged,) = snapshot.commands
    assert (logged.run, logged.assignment) == ("run-1", "a-1")
    assert logged.entry == {"command": "c-1", "state": "unreadable", "binding": None, "reply": None}
    with pytest.raises(UnreadableRecord):  # nothing is written over it
        await records.answer_command("c-1", BINDING, REPLY)

    # the entry as the controller judges it
    path = tmp_path / "catalogue.db"
    path.touch()
    store.create_catalogue(path, manifests.CATALOGUE).close()
    conn = sqlite3.connect(path, isolation_level=None)
    manifests.seed_catalogue(conn, bindings=("c-1",))
    conn.close()
    conn = store.open_connection(path)
    try:
        ledger = Ledger(conn, die=pytest.fail)
        entries = [manifests.assignment_entry(1, commands=[logged.entry]),
                   manifests.assignment_entry(2), manifests.assignment_entry(3)]
        apply_hello(ledger, manifests.hello(entries))
        holds = ledger.read(lambda view: view.rows("SELECT run_id, cause FROM holds"))
        assert holds == [("run-1", "command_unproven")]
    finally:
        conn.close()


async def test_a_command_that_cannot_be_named_fails_the_scan(records) -> None:
    await records.begin_command("c-1", BINDING)
    one_file(records, layout.COMMANDS_DIR, ".key").write_bytes(b"{")
    with pytest.raises(ScanFailed):
        await scan_of(records)


def _truncate(path: Path) -> None:
    path.write_bytes(path.read_bytes()[:-5])


def _other_state(path: Path) -> None:
    path.write_bytes(path.read_bytes().replace(b'"state":"pending"', b'"state":"finished"'))


def _misnamed(path: Path) -> None:
    path.rename(path.with_name("0" * 64 + ".json"))


def _stray(path: Path) -> None:
    (path.parent / "stray").write_bytes(b"")


def _unlistable(path: Path) -> None:
    directory = path.parent
    path.unlink()
    directory.rmdir()
    directory.write_bytes(b"")


@pytest.mark.parametrize("damage", [_truncate, _other_state, _misnamed, _stray, _unlistable])
async def test_an_unreadable_assignment_record_fails_the_scan(records, damage) -> None:
    await records.accept(FRAME)
    assert [a["assignment"] for a in (await scan_of(records)).assignments] == ["a-1"]
    damage(one_file(records, layout.ASSIGNMENTS_DIR))
    with pytest.raises(ScanFailed):
        await scan_of(records)


@pytest.mark.parametrize("directory", [layout.EVIDENCE_DIR, layout.WATERMARKS_DIR])
async def test_an_unreadable_evidence_entry_or_watermark_fails_the_scan(records, directory: str) -> None:
    await records.log_evidence("kind", {})
    await records.move_watermark("run-1", 1, 1)
    _truncate(one_file(records, directory))
    with pytest.raises(ScanFailed):
        await scan_of(records)
    assert await records.log_evidence("kind", {}) == 2  # the id of the unreadable one is taken


# ---- one worker per state directory --------------------------------------------------------------


class Node:
    def __init__(self, tmp_path: Path) -> None:
        self.state = tmp_path / "state"
        self.config = tmp_path / "worker.json"
        self.config.write_text(json.dumps({
            "node": "node-a", "controller_url": "ws://127.0.0.1:1", "state_dir": str(self.state),
            "run_root": str(tmp_path / "runs"), "launcher_socket": str(tmp_path / "launcher.sock"),
            "heartbeat_interval": 5, "heartbeat_deadline": 15, "backoff_base": 1, "backoff_ceiling": 30,
            "retransmit_interval": 2,
        }))
        self.served: list[WorkerRecords] = []
        assert worker_start.main(["--init", str(self.config)]) == 0

    def main(self) -> int:
        async def serve(worker, config, installation) -> None:
            self.served.append(worker.store)
            assert try_lock_directory(self.state) is None  # held while it serves

        return worker_start.main([str(self.config)], serve=serve)


def test_a_second_worker_on_a_state_directory_is_refused(tmp_path, capsys) -> None:
    node = Node(tmp_path)
    seam.reset_hits()
    with try_lock_directory(node.state):
        assert node.main() == worker_start.EXIT_REFUSED
        assert capsys.readouterr().err.startswith("worker: worker_locked: ")
        assert node.served == []
        assert sorted(os.listdir(node.state)) == [upgrade.STATE_MARK, worker_start.IDENTITY_FILE]
        assert (node.state / upgrade.STATE_MARK).read_bytes() == b'{"format":3}'
    assert seam.hits()["worker_locked"] == 1
    assert node.main() == 0
    assert [records.state_dir for records in node.served] == [str(node.state)]
    try_lock_directory(node.state).release()  # given up with the process's work


def test_a_running_worker_process_holds_its_state_directory_until_it_is_killed(tmp_path, capsys) -> None:
    node = Node(tmp_path)
    child = subprocess.Popen(
        [sys.executable, "-m", "ralphd.dist.worker", str(node.config)],
        stdout=subprocess.PIPE,
        text=True,
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),  # noqa: PLW1509
    )
    try:
        assert select.select([child.stdout], [], [], wait_bound())[0], "the worker said nothing"
        assert "checked" in child.stdout.readline()
        assert node.main() == worker_start.EXIT_REFUSED
        assert "worker_locked" in capsys.readouterr().err
    finally:
        child.kill()
        child.communicate(timeout=wait_bound())
    assert node.main() == 0


def test_a_missing_state_directory_is_still_installation_missing(tmp_path, capsys) -> None:
    node = Node(tmp_path)
    (node.state / worker_start.IDENTITY_FILE).unlink()
    (node.state / upgrade.STATE_MARK).unlink()
    node.state.rmdir()
    assert node.main() == worker_start.EXIT_REFUSED
    assert "installation_missing" in capsys.readouterr().err
