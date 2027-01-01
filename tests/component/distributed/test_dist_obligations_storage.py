"""The storage obligations on a real filesystem (PRD E.5, P.2, Decision 8).

The first part asserts each line of P.2's order. `Journal` is the filesystem seam: it keeps, in one
list, each write, fsync and rename of a path as the real component makes it, and between them the
steps that are no file operation (a frame queued or sent, a spawn, a launcher request, a dial). So
"durable before the next step" is read off that list. The catalogue is SQLite's to write: there a
second, read-only connection says what was committed when a frame was queued.

The second part kills a process with SIGKILL at each step of an atomic replacement. A test that needs
a torn record puts the half-written temporary file at the record's path, which is what a write that
did not replace atomically would leave.

The third starts the real controller on an inconsistent catalogue and sees that it opens no socket.

Run as a program (``<kind> <step> <dir>``), this module is the process that is killed.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import AsyncIterator, Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import audit, commands as controller_commands
from ralphd.dist.launcher.launcher import RECORD_FIELDS, effect_path, state_path
from ralphd.dist.protocol import codec, engine_records, frames
from ralphd.dist.protocol.durable import Filesystem, UnreadableRecord, read_record, write_record
from ralphd.dist.protocol.manifest import HISTORY_KIND
from ralphd.dist.store import catalogue as store
from ralphd.dist.worker import commands as worker_commands
from ralphd.dist.worker.commands import Commands
from ralphd.dist.worker.ingest import HistoryUnavailable, read_history
from ralphd.dist.worker.records import ScanFailed, WorkerRecords
from ralphd.dist.worker.scan import Scanner, greet
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.engine import FakeEngine
from ralphd.testing.distfake.fs import Op, RecordingFilesystem
from ralphd.testing.distfake.launcher_answers import reply
from tests.component.distributed import test_dist_catalogue_consistency as related
from tests.component.distributed import test_dist_links as links_rig
from tests.component.distributed.test_dist_launcher import (
    Child,
    open_launcher,
    provision,
    query,
    start,
)
from tests.component.distributed.test_dist_launcher_evidence import Spawned
from tests.component.distributed.test_dist_worker_records import (
    BINDING,
    FRAME,
    REPLY,
    WRITES,
    prepare,
    turns,
)
from tests.event_wait import wait_bound
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

REPOSITORY = Path(__file__).resolve().parents[3]


# ---- the seam -------------------------------------------------------------------------------------


class Journal(RecordingFilesystem):
    """The recorded operations, with what each rename put at its target and the steps beside them."""

    def __init__(self) -> None:
        super().__init__()
        self.renamed: dict[int, bytes] = {}  # by index in `ops`
        self.at_rename: Callable[[str, bytes], None] | None = None

    def mark(self, step: str, what: str = "") -> None:
        self.ops.append(Op(step, what))

    def read(self, path: str) -> bytes:
        data = super().read(path)
        self.ops.append(Op("read", path))
        return data

    def rename(self, source: str, target: str) -> None:
        data = Path(source).read_bytes()
        super().rename(source, target)
        self.renamed[len(self.ops) - 1] = data
        if self.at_rename is not None:
            self.at_rename(target, data)

    def first(self, step: str, what: str | None = None, after: int = 0) -> int:
        found = [i for i, op in enumerate(self.ops) if i >= after and op.op == step and what in (None, op.path)]
        assert found, f"no {step} {what} after {after} in {self.ops}"
        return found[0]

    def replaced(self, path: str | os.PathLike[str], before: int) -> tuple[int, Any]:
        """`path` was replaced whole and durably before ``ops[before]``: the temporary file written
        and fsync'd, renamed over it, its directory fsync'd, and each directory made on the way
        fsync'd into its parent. The index of the last such rename, and the record it put there."""
        path = os.fspath(path)
        earlier = self.ops[:before]
        renames = [i for i, op in enumerate(earlier) if op.op == "rename" and op.target == path]
        assert renames, f"{path} was not replaced before {before}: {earlier}"
        at = renames[-1]
        temp = self.ops[at].path
        assert [op.op for op in self.ops[:at] if op.path == temp] == ["create_temp", "write", "fsync", "close"]
        assert Op("fsync_dir", os.path.dirname(path)) in self.ops[at + 1 : before]
        self.made(path, before)
        return at, codec.decode(self.renamed[at])

    def appended(self, path: str | os.PathLike[str], before: int) -> int:
        """Every write to the file `path` before ``ops[before]`` was fsync'd before the next one,
        and a file made then was fsync'd into its directory. How many writes there were."""
        path = os.fspath(path)
        steps = [op.op for op in self.ops[:before] if op.path == path and op.op in ("write", "fsync")]
        if steps[:1] == ["fsync"]:  # of the new, still empty file
            steps = steps[1:]
        assert steps == ["write", "fsync"] * (len(steps) // 2), steps
        if Op("create", path) in self.ops[:before]:
            synced = self.first("fsync", path, after=self.first("create", path))
            assert Op("fsync_dir", os.path.dirname(path)) in self.ops[synced:before]
        self.made(path, before)
        return len(steps) // 2

    def made(self, path: str, before: int) -> None:
        for i, op in enumerate(self.ops[:before]):
            if op.op == "make_dir" and path.startswith(op.path + os.sep):
                assert Op("fsync_dir", os.path.dirname(op.path)) in self.ops[i + 1 : before], op.path


def renames_under(journal: Journal, directory: str) -> list[str]:
    return [op.target for op in journal.ops if op.op == "rename" and os.path.dirname(op.target) == directory]


# ---- the rig: the real controller and worker on a hand-moved link ----------------------------------


class Journaled(links_rig.Answering):
    """The worker's records, commands and inbox writes go through one `Journal`, which also takes
    each frame the worker sends and each request to the launcher."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.journal = Journal()
        self.records = WorkerRecords(path / "state", fs=self.journal)
        self.journal.ops.clear()
        self.command_clock = FakeClock()
        self.gates: dict[str, asyncio.Event] = {}  # by frame type: its sending waits for the event

        async def answered(command, binding, answer) -> None:
            await self.session.result(command, binding, answer)

        self.commands = Commands(
            store=self.records, run_root=self.run_root, query=self.query, request=self.request,
            clock=self.command_clock, answered=answered, fs=self.journal,
        )

    async def _send(self, message: str) -> None:
        fields = codec.decode(message)
        if fields["type"] in self.gates:
            self.journal.mark(f"sending {fields['type']}")
            await self.gates[fields["type"]].wait()
        self.journal.mark(f"send {fields['type']}", str(fields.get("command", fields.get("id", ""))))
        await super()._send(message)

    async def request(self, message) -> dict:
        self.journal.mark("launcher", message["verb"])
        return await super().request(message)

    async def hello(self) -> str:
        message = await super().hello()
        self.journal.mark("send hello", message)
        return message

    def assignment_path(self, run: str) -> str:
        found = next(one for one in self.records.assignments() if one["run"] == run)
        return self.records._assignment_path(found["assignment"])

    async def live(self, run: str = "run-1", events: int = 1) -> None:
        """`run` assigned, its engine started and holding, its record ``live``."""
        await links_rig.assigned(self, run)
        self.engine(run, events)
        await self.ingest()
        await self.pump()

    @contextlib.asynccontextmanager
    async def launching(self) -> AsyncIterator[None]:
        """The link's launch loop beside the session, as the worker process runs the two."""
        loop = asyncio.ensure_future(self.session.launches.run())
        try:
            yield
        finally:
            loop.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await loop


@pytest.fixture
def rig(tmp_path):
    one = Journaled(tmp_path)
    yield one
    one.close()


class Launching(Journaled):
    """A `Journaled` whose launcher is the real one, its records in the same `Journal`. Its engines
    run in this process under a stand-in process's pid."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        write_record(engine_records.run_root_marker_path(self.run_root), {"identity": self.identity})
        self.children: list[Spawned] = []
        self.launcher = open_launcher(self.run_root, fs=self.journal, spawn=self.spawn)

    def close(self) -> None:
        super().close()
        self.commands.close()
        self.launcher.close()
        for child in self.children:
            if child.status is None:
                child.die()
            child.lock.discard()

    def spawn(self, argv) -> Spawned:
        self.children.append(Spawned(argv, FakeClock()))
        return self.children[-1]

    async def request(self, message) -> dict:
        self.journal.mark("launcher", message["verb"])
        answer = self.launcher.handle(message)
        if "command" in message:
            self.journal.mark("launcher replied", f"{message['command']} {answer['state']} {answer['effect']}")
        return answer

    async def query(self, run: str, assignment: str) -> dict:
        return self.launcher.handle(query(run, assignment))

    async def abort(self, command: str) -> None:
        """The client's abort of run-1, bound and delivered to the worker."""
        controller_commands.request(
            self.controller, self.ledger, command, "run-1", controller_commands.ABORT, "{}", principal=audit.LOCAL
        )
        await self.pump()
        await turns()

    async def look(self) -> None:
        """The worker's next look for what became of its commands."""
        self.command_clock.advance(worker_commands.REPLY_PAUSE)
        await turns()

    def effect_path(self, command: str) -> str:
        return effect_path(self.run_root, self.records.assignments()[0]["assignment"], command)


@pytest.fixture
def launching(tmp_path):
    one = Launching(tmp_path)
    yield one
    one.close()


@pytest.fixture
def committed(rig, tmp_path, monkeypatch) -> list[tuple[str, bool]]:
    """Each controller frame as it is queued or welcomed with: its type, and whether a second
    connection to the catalogue then reads the commit it derives from."""
    observer = sqlite3.connect(f"{(tmp_path / 'catalogue.db').as_uri()}?mode=ro", uri=True, isolation_level=None)
    seen: list[tuple[str, bool]] = []
    queries = {
        "assignment": ("SELECT 1 FROM assignments WHERE assignment_id = ?", ("assignment",)),
        "command": ("SELECT 1 FROM command_bindings WHERE command_id = ?", ("command",)),
        "event_ack": ("SELECT 1 FROM events WHERE run_id = ? AND seq = ?", ("run", "position")),
        "evidence_ack": ("SELECT 1 FROM holds", ()),  # what the evidence of these tests commits
    }

    def judge(message: str) -> None:
        frame = frames.decode_frame(message, sender=frames.CONTROLLER)
        [(generation,)] = observer.execute("SELECT generation FROM catalogue_meta").fetchall()
        sql, names = queries.get(frame.type, ("SELECT 1", ()))
        row = observer.execute(sql, [frame.fields[name] for name in names]).fetchone()
        caused = max(frame.fields.get("generation", 0), frame.fields.get("bound_generation", 0))
        seen.append((frame.type, row is not None and generation >= caused))

    put = asyncio.Queue.put_nowait

    def queued(queue, item) -> None:
        if isinstance(item, str):
            judge(item)
        put(queue, item)

    welcome = links_rig.Connection.send

    async def welcomed(connection, message, text=None) -> None:
        judge(message.decode() if isinstance(message, bytes) else message)
        await welcome(connection, message, text)

    monkeypatch.setattr(asyncio.Queue, "put_nowait", queued)
    monkeypatch.setattr(links_rig.Connection, "send", welcomed)
    yield seen
    observer.close()


# ---- (1) each line of P.2 --------------------------------------------------------------------------


async def test_line_1_a_commit_precedes_every_frame_derived_from_it(rig, committed, tmp_path) -> None:
    full = store.open_connection(tmp_path / "catalogue.db")
    assert full.execute("PRAGMA synchronous").fetchone() == (2,)  # FULL: a commit is durable
    full.close()

    await rig.live()  # the assignment, and the acks of its events
    rig.bind_command("c-1")  # the binding, before its first forward
    await rig.pump()
    await rig.records.log_evidence(HISTORY_KIND, lost_history(rig))
    await rig.connect()  # the hello carries it
    await rig.pump()

    assert {"welcome", "assignment", "event_ack", "command", "evidence_ack"} <= {kind for kind, _ in committed}
    assert [kind for kind, ok in committed if not ok] == []


async def test_line_2_pending_is_durable_before_accepted_and_accepted_goes_before_the_start(rig) -> None:
    await rig.submit("run-1")
    await rig.connect()
    journal = rig.journal
    journal.ops.clear()
    gate = rig.gates["accepted"] = asyncio.Event()
    async with rig.launching():
        await turns()  # the loop waits for authority
        delivering = asyncio.ensure_future(rig.pump())
        for _ in range(5):
            await turns()

        # `accepted` is on its way out and goes no further: the loop is free to run and starts nothing
        sending = journal.first("sending accepted")
        _, record = journal.replaced(rig.assignment_path("run-1"), before=sending)
        assert record["state"] == "pending"
        assert [op for op in journal.ops if op.op == "launcher"] == []

        gate.set()
        await delivering
        await turns()

    assert journal.first("launcher", "start") > journal.first("send accepted")
    assert [op.path for op in journal.ops if op.op == "launcher"] == ["start"]


def test_line_3_the_launchers_starting_is_durable_before_the_spawn(tmp_path) -> None:
    journal = Journal()

    def spawn(argv):
        journal.mark("spawn")
        return Child()

    root = tmp_path / "runs"
    provision(root)
    launcher = open_launcher(root, fs=journal, spawn=spawn)
    journal.ops.clear()

    assert launcher.handle(start())["state"] == "starting"

    _, record = journal.replaced(state_path(root, "a-1"), before=journal.first("spawn"))
    assert record["state"] == "starting"
    launcher.close()


def test_line_4_the_engine_writes_lock_source_zero_mark_identity_then_line_before_mark(tmp_path) -> None:
    journal = Journal()
    run_dir = str(tmp_path / "run-1")
    engine = FakeEngine(
        run_dir, assignment="a-1", epoch=1, marker="install-1", payload='{"events":2}', clock=FakeClock(), fs=journal
    )
    assert engine.start()
    while engine.step():
        pass
    assert engine.done

    source = engine_records.source_path(run_dir, 1)
    mark = engine_records.mark_path(run_dir, 1)
    identity = engine_records.identity_path(run_dir)
    locked = journal.first("lock", run_dir)
    created = journal.first("create", source)
    assert locked < created
    marks = [i for i, op in enumerate(journal.ops) if op.op == "rename" and op.target == mark]
    identities = [i for i, op in enumerate(journal.ops) if op.op == "rename" and op.target == identity]
    lines = [i for i, op in enumerate(journal.ops) if op.op == "write" and op.path == source]
    assert (len(marks), len(identities), len(lines)) == (3, 2, 2)

    # the source is durably there, then the zero mark, then the identity, then the first line
    synced = journal.first("fsync", source, after=created)
    assert Op("fsync_dir", os.path.dirname(source)) in journal.ops[synced : marks[0]]
    zero = {"length": 0, "count": 0, "chain": engine_records.EMPTY_CHAIN}
    _, first = journal.replaced(mark, before=journal.first("create_temp", after=marks[0] + 1))
    assert zero.items() <= first.items()
    assert journal.replaced(identity, before=lines[0])[1]["exit"] is None
    assert identities[0] > marks[0]

    for number, line in enumerate(lines, 1):
        assert journal.appended(source, before=marks[number]) == number
        following = lines[number] if number < len(lines) else identities[-1]
        assert journal.replaced(mark, before=following)[1]["count"] == number

    _, exited = journal.replaced(identity, before=journal.first("unlock", run_dir))
    assert exited["exit"]["mark"] == codec.decode(Path(mark).read_bytes())
    assert exited["exit"]["mark"]["count"] == 2


async def test_line_5_begin_precedes_the_forward_and_done_comes_from_the_engines_reply(rig) -> None:
    await rig.live()
    rig.journal.ops.clear()
    rig.bind_command("c-1")
    await rig.pump()
    await turns()

    journal = rig.journal
    log = rig.records._command_path("c-1")
    run_dir = str(rig.run_root / "run-1")
    inbox = engine_records.inbox_dir(run_dir, 1)
    [sent] = [i for i, op in enumerate(journal.ops) if op.op == "rename" and os.path.dirname(op.target) == inbox]
    assert journal.replaced(log, before=sent)[1]["state"] == "begin"

    # no reply to read yet: nothing is done and nothing is answered
    rig.command_clock.advance(worker_commands.REPLY_PAUSE)
    await turns()
    assert rig.records.command("c-1")["state"] == "begin"
    assert "send result" not in [op.op for op in journal.ops]

    assert rig.engines["run-1"].step()  # the engine takes the command and replies
    rig.command_clock.advance(worker_commands.REPLY_PAUSE)
    await turns()

    result = journal.first("send result", "c-1")
    done, record = journal.replaced(log, before=result)
    assert (record["state"], record["reply"]["source"]) == ("done", "engine")
    assert journal.first("read", engine_records.reply_path(run_dir, 1, "c-1")) < done


async def test_line_5_a_negative_answer_is_durable_before_it_is_sent(rig) -> None:
    await links_rig.assigned(rig, "run-1")  # its record stays pending: the command is superseded
    rig.journal.ops.clear()
    rig.bind_command("c-1")
    await rig.pump()

    journal = rig.journal
    _, record = journal.replaced(rig.records._command_path("c-1"), before=journal.first("send result", "c-1"))
    assert (record["state"], record["reply"]["answer"]) == ("done", "superseded")
    assert renames_under(journal, engine_records.inbox_dir(str(rig.run_root / "run-1"), 1)) == []


async def test_line_5_a_cancels_done_comes_from_its_own_effect_record(launching) -> None:
    rig, journal = launching, launching.journal
    await links_rig.assigned(rig, "run-1")  # accepted, and not started: the abort is a cancel
    journal.ops.clear()

    await rig.abort("c-1")

    log, effect = rig.records._command_path("c-1"), rig.effect_path("c-1")
    asked = journal.first("launcher", "cancel")
    assert journal.replaced(log, before=asked)[1]["state"] == "begin"
    replied = journal.first("launcher replied", "c-1 cancelled cancelled")
    _, recorded = journal.replaced(effect, before=replied)
    assert (recorded["command"], recorded["effect"]) == ("c-1", "cancelled")
    done, record = journal.replaced(log, before=journal.first("send result", "c-1"))
    assert (record["state"], record["reply"]["answer"], record["reply"]["source"]) == ("done", "cancelled", "effect")
    assert asked < replied < done


async def test_line_5_a_stops_done_waits_for_its_own_effect_record_and_the_engines_end(launching) -> None:
    rig, journal = launching, launching.journal
    await rig.submit("run-1")
    await rig.connect()
    async with rig.launching():
        await rig.pump()
        await turns()
    [child] = rig.children
    assert child.engine.start()
    await rig.ingest()
    await rig.pump()
    assert rig.records.assignments()[0]["state"] == "live"
    journal.ops.clear()

    for command in ("c-1", "c-2"):
        bound = len(journal.ops)
        await rig.abort(command)
        asked = journal.first("launcher", "stop", after=bound)
        assert journal.replaced(rig.records._command_path(command), before=asked)[1]["state"] == "begin"
    await rig.look()

    # both effects are recorded and read back, and the engine is not seen to have ended: no answer
    effects = {"c-1": "signalled", "c-2": "none"}
    for command, effect in effects.items():
        path = rig.effect_path(command)
        at, recorded = journal.replaced(path, before=len(journal.ops))
        assert (recorded["command"], recorded["effect"]) == (command, effect)
        assert journal.first("read", path, after=at)
        assert rig.records.command(command)["state"] == "begin"
    assert "send result" not in [op.op for op in journal.ops]

    child.die(-signal.SIGTERM)
    ended = len(journal.ops)
    await rig.look()

    # each answers from its own record, read after the end: the second one's says it did nothing
    for command, answer in {"c-1": "stopped", "c-2": "already_exited"}.items():
        log = rig.records._command_path(command)
        done, record = journal.replaced(log, before=journal.first("send result", command))
        assert (record["state"], record["reply"]["answer"], record["reply"]["source"]) == ("done", answer, "effect")
        read = journal.first("read", rig.effect_path(command), after=ended)
        replied = journal.first("launcher replied", f"{command} exited {effects[command]}", after=ended)
        assert read < replied < done


def lost_history(rig: Journaled) -> dict:
    record = rig.records.assignments()[0]
    return {**{name: record[name] for name in ("run", "epoch", "assignment")}, "case": "source_missing"}


async def test_line_6_a_report_is_logged_before_it_is_sent_and_acked_after_its_commit(rig, committed) -> None:
    await links_rig.assigned(rig, "run-1")
    rig.journal.ops.clear()
    # a position past anything this worker produced: it refuses it and reports that
    await rig.give_down(links_rig.position_frame(rig, "event_ack", "run-1", 1, 7))

    journal = rig.journal
    sent = journal.first("send evidence")
    path = rig.records._evidence_path(int(journal.ops[sent].path))
    _, entry = journal.replaced(path, before=sent)
    assert (entry["acked"], codec.decode(entry["body"])["position"]) == (False, 7)
    assert committed[-1][0] != "evidence_ack"  # the controller has not heard of it yet

    # the frame is lost and the worker restarts: the entry is synced again before its hello carries it
    rig.take_up()
    rig.records = WorkerRecords(rig.records.state_dir, fs=journal)
    journal.ops.clear()
    await rig.connect()
    hello = journal.first("send hello")
    assert Op("fsync_dir", os.path.dirname(path)) in journal.ops[:hello]
    assert codec.decode(journal.ops[hello].path)["evidence"][0]["id"] == entry["id"]
    await rig.pump()

    assert ("evidence_ack", True) in committed
    assert journal.replaced(path, before=len(journal.ops))[1]["acked"] is True


def watermark_moves(rig: Journaled) -> list[tuple[int, list[int]]]:
    """Filled from now on: each position run-1's watermark file is given, and what the catalogue then holds."""
    moves: list[tuple[int, list[int]]] = []
    watermark = rig.records._watermark_path("run-1", 1)

    def at_rename(target: str, data: bytes) -> None:
        if target == watermark:
            moves.append((codec.decode(data)["position"], rig.committed()))

    rig.journal.at_rename = at_rename
    return moves


def trims_below_the_watermark(rig: Journaled, last: int) -> int:
    """Each trim of run-1's buffer follows the durable watermark that allows it, and keeps what is at
    it and above, up to `last`. How many there were."""
    journal = rig.journal
    buffer, watermark = rig.records._buffer_path("run-1", 1), rig.records._watermark_path("run-1", 1)
    trims = [i for i, op in enumerate(journal.ops) if op.op == "rename" and op.target == buffer]
    for trim in trims:
        position = journal.replaced(watermark, before=trim)[1]["position"]
        kept = [codec.decode(line)["seq"] for line in journal.renamed[trim].splitlines()]
        assert kept == list(range(position, last + 1))
    return len(trims)


async def test_line_7_one_record_per_event_and_the_watermark_only_at_a_committed_position(rig) -> None:
    await links_rig.assigned(rig, "run-1")
    rig.journal.ops.clear()
    rig.engine("run-1", 3)
    await rig.ingest()

    journal = rig.journal
    buffer = rig.records._buffer_path("run-1", 1)
    watermark = rig.records._watermark_path("run-1", 1)
    assert journal.appended(buffer, before=journal.first("send events")) == 3
    assert [codec.decode(line)["seq"] for line in Path(buffer).read_bytes().splitlines()] == [1, 2, 3]
    assert renames_under(journal, os.path.dirname(watermark)) == []  # nothing is committed yet

    moves = watermark_moves(rig)
    await rig.pump()

    assert moves and all(position in seqs for position, seqs in moves)
    assert rig.watermark() == 3 and rig.buffered() == [3]
    assert trims_below_the_watermark(rig, 3)


async def test_line_7_a_welcome_moves_the_watermark_to_the_committed_position_and_no_further(rig) -> None:
    await links_rig.assigned(rig, "run-1")
    rig.engine("run-1", 3)
    await rig.ingest()
    moves = watermark_moves(rig)
    for message in rig.take_up():  # the third event is lost, and so is every ack
        fields = codec.decode(message)
        if fields["type"] != "events" or fields["events"][0]["seq"] < 3:
            assert rig.give_up(message)
    assert rig.committed() == [1, 2]

    await rig.connect()
    assert (moves, rig.watermark(), rig.buffered()) == ([], 0, [1, 2, 3])
    rig.journal.ops.clear()
    welcome = rig.down.popleft()
    assert [(one["run"], one["position"]) for one in codec.decode(welcome)["positions"]] == [("run-1", 2)]
    await rig.give_down(welcome)  # and nothing else: no event ack has reached this worker

    assert moves == [(2, [1, 2])]
    assert (rig.watermark(), rig.buffered()) == (2, [2, 3])
    assert trims_below_the_watermark(rig, 3) == 1

    await rig.pump()  # the third is sent again, and its event ack moves the watermark on
    assert moves == [(2, [1, 2]), (3, [1, 2, 3])]


async def test_line_8_the_attempt_number_is_durably_incremented_before_each_dial(tmp_path) -> None:
    journal = Journal()
    (tmp_path / "state").mkdir()
    (tmp_path / "runs").mkdir()

    class Link:
        async def send(self, message: str) -> None:
            journal.mark("send hello")

        async def close(self) -> None:
            raise AssertionError("no scan fails here")

    async def dial(attempt: int) -> Link:
        journal.mark("dial", str(attempt))
        return Link()

    async def bind() -> None:
        return None

    async def nothing(run: str, assignment: str) -> dict:
        return reply("none")

    attempts = os.path.join(str(tmp_path / "state"), "attempt.json")
    for number in (1, 2, 3):  # the third by a restarted worker
        if number != 2:
            scanner = Scanner(
                store=WorkerRecords(tmp_path / "state", fs=journal), bind=bind, query=nothing,
                run_root=tmp_path / "runs", node="node-a", identity="inst-a", clock=FakeClock(),
            )
        await greet(scanner, dial, delay=lambda failures: 1)
        dialled = journal.first("dial", str(number))
        assert journal.replaced(attempts, before=dialled)[1] == {"attempt": number}


async def test_line_9_no_write_runs_from_the_scan_to_its_hello(tmp_path) -> None:
    records, fs = await prepare(tmp_path)
    (tmp_path / "runs").mkdir()
    asked, answer = asyncio.Event(), asyncio.Event()

    async def slow(run: str, assignment: str) -> dict:
        asked.set()
        await answer.wait()
        return reply("none")

    async def bind() -> None:
        return None

    async def send(message: str) -> None:
        fs.ops.append(Op("send hello", ""))

    scanner = Scanner(
        store=records, bind=bind, query=slow, run_root=tmp_path / "runs", node="node-a", identity="inst-a",
        clock=FakeClock(),
    )
    scanning = asyncio.ensure_future(scanner.hello(1, send))
    await asked.wait()
    fs.ops.clear()
    writes = [asyncio.ensure_future(write(records)) for write in WRITES.values()]
    await turns()
    assert fs.ops == [] and not any(one.done() for one in writes)

    answer.set()
    assert (await scanning).failed is None
    await asyncio.gather(*writes, return_exceptions=True)  # some refuse each other's moves

    assert fs.ops[0] == Op("send hello", "") and len(fs.ops) > 1


# ---- (2) SIGKILL at each step of an atomic replacement ----------------------------------------------

# where the writer is killed: the temporary file made, half written, written, fsync'd, renamed over the
# record, and its directory fsync'd
STEPS = ("temp", "torn", "write", "fsync", "rename", "fsync_dir")
REPLACED = ("rename", "fsync_dir")  # the steps after which the new record is there


class Killing(Filesystem):
    """SIGKILLs its own process at `step` of the `nth` replacement of the record `target`."""

    def __init__(self, target: str, step: str, nth: int = 1) -> None:
        self.target, self.step, self.nth = target, step, nth
        self.replacing = 0  # replacements of the target begun
        self.fd: int | None = None
        self.renamed = False

    def _reach(self, step: str) -> None:
        if step == self.step:
            os.kill(os.getpid(), signal.SIGKILL)

    def create_temp(self, directory: str, name: str) -> tuple[int, str]:
        fd, path = super().create_temp(directory, name)
        if os.path.join(directory, name) == self.target:
            self.replacing += 1
            if self.replacing == self.nth:
                self.fd = fd
                self._reach("temp")
        return fd, path

    def write(self, fd: int, data: bytes) -> None:
        if fd == self.fd and self.step == "torn":
            super().write(fd, data[: len(data) // 2])
            self._reach("torn")
        super().write(fd, data)
        if fd == self.fd:
            self._reach("write")

    def fsync(self, fd: int) -> None:
        super().fsync(fd)
        if fd == self.fd:
            self._reach("fsync")

    def close(self, fd: int) -> None:
        super().close(fd)
        if fd == self.fd:
            self.fd = None

    def rename(self, source: str, target: str) -> None:
        super().rename(source, target)
        if target == self.target and self.replacing == self.nth:
            self.renamed = True
            self._reach("rename")

    def fsync_dir(self, directory: str) -> None:
        super().fsync_dir(directory)
        if self.renamed:
            self._reach("fsync_dir")


def mark_of(count: int) -> dict:
    return {"device": "1", "inode": "2", "length": 3 * count, "count": count, "chain": f"c{count}"}


class Kind:
    """A record, the write the killed process makes, and what stood there before and after it."""

    # (what stands before the write, after it): None is no record
    EXPECTED = {
        "assignment": ("pending", "live"),
        "new_assignment": (None, "pending"),
        "command": ("begin", "done"),
        "new_command": (None, "begin"),
        "launcher": (None, "starting"),
        "mark": (1, 2),
    }

    def __init__(self, name: str, directory: Path) -> None:
        self.name, self.directory = name, directory
        if name in ("assignment", "new_assignment", "command", "new_command"):
            self.state = directory / "state"
            self.state.mkdir(exist_ok=True)
            paths = WorkerRecords(self.state)  # which creates nothing
            self.path = paths._assignment_path("a-1") if "assignment" in name else paths._command_path("c-1")
        elif name == "launcher":
            self.state = directory / "runs"
            self.path = state_path(self.state, "a-1")
        else:
            self.state = directory / "run-1"
            self.path = engine_records.mark_path(self.state, 1)

    def prepare(self) -> None:
        if self.name == "launcher":
            provision(self.state)
            return
        if self.name == "mark":
            os.makedirs(os.path.dirname(self.path))
            write_record(self.path, mark_of(1))
            return
        records = WorkerRecords(self.state)
        if self.name == "assignment":
            asyncio.run(records.accept(FRAME))
        elif self.name == "command":
            asyncio.run(records.begin_command("c-1", BINDING))

    def write(self, fs: Filesystem) -> None:
        if self.name == "launcher":
            open_launcher(self.state, fs=fs, spawn=lambda argv: Child()).handle(start())
            return
        if self.name == "mark":
            write_record(self.path, mark_of(2), fs)
            return
        records = WorkerRecords(self.state, fs=fs)
        asyncio.run(
            {
                "assignment": lambda: records.mark_live("a-1"),
                "new_assignment": lambda: records.accept(FRAME),
                "command": lambda: records.answer_command("c-1", BINDING, REPLY),
                "new_command": lambda: records.begin_command("c-1", BINDING),
            }[self.name]()
        )

    def read(self) -> Mapping[str, Any] | None:
        """The record as its real reader gives it, after a restart."""
        if self.name == "launcher":
            return read_record(self.path, RECORD_FIELDS)
        if self.name == "mark":
            return read_record(self.path, engine_records.MARK_FIELDS)
        records = WorkerRecords(self.state)
        if "assignment" in self.name:
            found = records.assignments()
            return found[0] if found else None
        return records.command("c-1")

    def found(self) -> Any:
        record = self.read()
        if record is None:
            return None
        return record["count" if self.name == "mark" else "state"]


def killed_at(name: str, step: str, directory: Path) -> Kind:
    """The record `name` after a process was SIGKILLed at `step` of replacing it."""
    kind = Kind(name, directory)
    kind.prepare()
    done = subprocess.run(
        [sys.executable, "-m", "tests.component.distributed.test_dist_obligations_storage", name, step, str(directory)],
        cwd=REPOSITORY, capture_output=True, text=True, timeout=wait_bound(), check=False,
    )
    assert done.returncode == -signal.SIGKILL, done.stderr
    return kind


def temporaries(path: str) -> list[str]:
    directory = os.path.dirname(path)
    return [os.path.join(directory, name) for name in os.listdir(directory) if name.endswith(".tmp")]


@pytest.mark.parametrize("step", STEPS)
@pytest.mark.parametrize("name", Kind.EXPECTED)
def test_a_kill_during_a_replacement_leaves_the_old_record_or_the_new_one(tmp_path, name: str, step: str) -> None:
    kind = killed_at(name, step, tmp_path)
    old, new = Kind.EXPECTED[name]

    assert kind.found() == (new if step in REPLACED else old)
    left = temporaries(kind.path)
    assert len(left) == (0 if step in REPLACED else 1)  # no reader takes it for a record
    if step == "torn":
        with pytest.raises(UnreadableRecord):
            read_record(left[0])


@pytest.mark.parametrize("name", Kind.EXPECTED)
def test_a_torn_record_is_refused_and_never_defaulted(tmp_path, name: str) -> None:
    kind = killed_at(name, "torn", tmp_path)
    [torn] = temporaries(kind.path)
    os.replace(torn, kind.path)
    content = Path(kind.path).read_bytes()
    assert content

    if name == "launcher":
        spawned: list = []
        launcher = open_launcher(kind.state, spawn=spawned.append)
        assert launcher.handle(query())["state"] == "unreadable"
        assert launcher.handle(start())["state"] == "unreadable"
        assert spawned == []
        launcher.close()
    elif name == "mark":
        source = engine_records.source_path(kind.state, 1)
        Path(source).write_bytes(b'{"n":1}\n')
        with pytest.raises(HistoryUnavailable) as refused:
            read_history(str(kind.state), "run-1", 1, last=None)
        assert refused.value.case == "unreadable"
    elif "assignment" in name:
        records = WorkerRecords(kind.state)

        async def scanned() -> None:
            async with records.scan() as scan:
                scan.snapshot()

        with pytest.raises(ScanFailed):
            asyncio.run(scanned())
    else:
        if name == "new_command":  # the key names the run whose command cannot be read
            [logged] = WorkerRecords(kind.state).commands()
            assert (logged.run, logged.entry["state"]) == ("run-1", "unreadable")
        assert WorkerRecords(kind.state).command("c-1")["state"] == "unreadable"
    assert Path(kind.path).read_bytes() == content  # refused, and never written over


# ---- (3) startup consistency, at the listener ------------------------------------------------------

# `test_dist_catalogue_consistency` has a failing fixture for each relation, and checks that it does

# the controller as ``python -m`` runs it, each socket it makes, binds or connects written to a file
_CONTROLLER = """
import runpy, sys
log = sys.argv.pop(1)
def seen(event, args):
    if event in ("socket.__new__", "socket.bind", "socket.connect"):
        with open(log, "a") as handle:
            handle.write(event + "\\n")
sys.addaudithook(seen)
runpy.run_module("ralphd.dist.controller", run_name="__main__", alter_sys=True)
"""


@pytest.mark.parametrize("broken", [False, True], ids=["consistent", "inconsistent"])
def test_an_inconsistent_catalogue_is_refused_before_any_socket_is_opened(tmp_path, broken: bool) -> None:
    relation, _, relaxed, statements = next(one for one in related.FIXTURES if one[0] == "event_cursors")
    path = related._catalogue(tmp_path, relaxed=relaxed)
    # of this build's version: a1's, with its stop and holds, would be refused for not being drained
    with contextlib.closing(store.open_connection(path)) as conn:
        store.migrate(conn)
    journalled.ensure(path)
    journalled.catch_up(path)
    if broken:
        with contextlib.ExitStack() as opened:
            related._break(path, statements, opened, keep_wal=False)
    log = tmp_path / "sockets.log"
    with tempfile.TemporaryDirectory(prefix="ctl-") as short:  # a socket path has a short bound
        admin = Path(short) / "admin.sock"
        config = tmp_path / "controller.json"
        config.write_bytes(
            codec.canonical_dumps(
                {
                    "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": str(path), **journalled.directories(str(path)), "admin_socket": str(admin),
                    "heartbeat_interval": 5, "heartbeat_deadline": 15, "auth": "none", "node_auth": "none",
                }
            )
        )
        argv = [sys.executable, "-c", _CONTROLLER, str(log), str(config)]
        if broken:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=wait_bound(), check=False)
            assert (done.returncode, done.stdout) == (1, ""), done.stderr
            # the start table's refusal, which names what the consistency check said
            assert done.stderr.startswith("controller: catalogue_unusable: "), done.stderr
            assert "catalogue_inconsistent: " in done.stderr and relation in done.stderr
            assert not log.exists(), log.read_text()
            assert not admin.exists()
        else:  # the same watch does see the sockets of a controller that starts
            with subprocess.Popen(argv, stdout=subprocess.PIPE, text=True) as running:
                try:
                    assert running.stdout.readline().startswith("controller: listening on ")
                    assert "socket.bind" in log.read_text()
                    assert admin.exists()
                finally:
                    running.kill()


def _killed_writer(argv: list[str]) -> None:
    name, step, directory = argv
    kind = Kind(name, Path(directory))
    kind.write(Killing(kind.path, step))


if __name__ == "__main__":
    _killed_writer(sys.argv[1:])
