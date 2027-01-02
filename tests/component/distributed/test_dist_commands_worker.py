"""Commands at the worker (PRD P.12 worker table and engine application, P.2 line 5).

The real session, command handling and records of node-a's worker, fed the frames a test writes, with
a launcher whose answers the test writes and the fake engine in process. The engine takes a command
only when a test steps it. An abort is sent to the real launcher, on the worker's run root.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import signal
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller.ledger import Decision, Write
from ralphd.dist.launcher.launcher import effect_path
from ralphd.dist.lock import try_lock
from ralphd.dist.protocol import codec, command_records, engine_records, frames, manifest, seam
from ralphd.dist.protocol.durable import Filesystem
from ralphd.dist.worker import commands as worker_commands
from ralphd.dist.worker.commands import REPLY_PAUSE, Commands
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.session import Session, Unacceptable
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.engine import FakeEngine, read_counter
from ralphd.testing.distfake.launcher_answers import ScriptedLauncher, live, reply
from tests.component.distributed.test_dist_launcher_evidence import Node, write_effect

pytestmark = pytest.mark.component

BINDING = {"run": "run-1", "epoch": 1, "assignment": "a-1", "kind": "note", "arguments": "{}", "principal": {"id": "local", "name": "local"}}
# an engine that holds, taking commands, until it is told otherwise
HOLDING = '{"events":0,"hold_at":0}'


class Failing(Filesystem):
    """A disk whose next directory sync fails once `armed`, or the first one with `behind` there."""

    armed = False
    behind: Path | None = None

    def fsync_dir(self, path: str) -> None:
        if self.behind is not None and self.behind.exists():
            self.armed, self.behind = True, None
        if self.armed:
            self.armed = False
            raise OSError(errno.EIO, "no sync")
        super().fsync_dir(path)


class Commanded:
    def __init__(self, directory: Path, launcher=None) -> None:
        self.state = directory / "state"
        self.run_root = directory / "runs"
        self.run_dir = self.run_root / "run-1"
        self.state.mkdir()
        self.run_dir.mkdir(parents=True)
        self.clock = FakeClock()
        self.fs = Failing()  # the records'
        self.inbox_fs = Failing()  # the engine's inbox and replies
        self.launcher = launcher or ScriptedLauncher()
        self.engine: FakeEngine | None = None
        self.links = 0
        self.number = 0
        self.results: list[dict] = []  # every `result` frame's answer, once per link and number
        self.states_at_send: list[str] = []  # the command's log as each of those was first sent
        self._seen: set[tuple[int, int]] = set()
        self._start_process()

    def _start_process(self) -> None:
        self.records = WorkerRecords(self.state, fs=self.fs)

        async def answered(command, binding, found) -> None:
            await self.session.result(command, binding, found)

        self.commands = Commands(
            store=self.records, run_root=self.run_root, query=self.launcher.query, request=self.launcher.request,
            clock=self.clock, answered=answered, fs=self.inbox_fs,
        )

    async def restart(self) -> None:
        """The worker process dies and another starts: its executions are gone."""
        self.commands.close()
        await turns()
        self.session.close()
        self._start_process()
        await self.commands.reissue(await self.records.unfinish_begun())
        await self.connect()

    async def take(self, state: str = "live") -> None:
        """Assignment 1 recorded in `state`; ``none`` records nothing."""
        await self.records.bind(manifests.CATALOGUE, 5)
        if state == "none":
            return
        await self.records.accept(manifests.assignment_frame(1))
        if state == "live":
            await self.records.mark_live("a-1")
        elif state == "finished":
            await self.records.finish("a-1", manifests.completion(1))
        elif state == "never_started":
            await self.records.never_start("a-1", manifests.completion(1, outcome="failed", evidence="refused"))

    def spawn(self) -> FakeEngine:
        """A running engine of assignment 1, which the launcher reads ``live``."""
        self.engine = FakeEngine(
            self.run_dir, assignment="a-1", epoch=1, marker="inst-a", payload=HOLDING, clock=self.clock
        )
        assert self.engine.start()
        self.launcher.answers("run-1", "a-1", live("a-1"))
        return self.engine

    def kill(self) -> None:
        assert self.engine is not None
        self.engine.kill()
        self.launcher.answers("run-1", "a-1", reply("exited", outcome="failed", evidence="child"))

    # ---- the link ----------------------------------------------------------------------------------

    async def connect(self) -> None:
        """A new link, welcomed."""
        self.links += 1
        self.number = 0
        link = self.links

        async def send(message: str) -> None:
            frame = frames.decode_frame(message, sender=frames.WORKER)
            if frame.type == "result" and (link, frame.number) not in self._seen:
                self._seen.add((link, frame.number))
                self.results.append({name: frame[name] for name in ("command", "answer", "result", "source")})
                self.states_at_send.append((self.records.command(frame["command"]) or {}).get("state", "absent"))

        self.session = Session(
            store=self.records,
            launches=Launches(store=self.records, request=None, clock=self.clock, delay=float),
            send=send,
            node="node-a",
            identity="inst-a",
            clock=self.clock,
            retransmit_interval=5,
            attempt=link,
            commands=self.commands,
        )
        await self.session.handle(frames.encode_frame(
            "welcome", link=link, attempt=link, version=frames.PROTOCOL_VERSION, catalogue=manifests.CATALOGUE,
            generation=5, positions=[],
        ).decode())

    async def deliver(self, frame_type: str = "command", command: str = "c-1", **changes) -> None:
        """The controller's next numbered frame of the link, handled."""
        self.number += 1
        await self.session.handle(frames.encode_frame(
            frame_type, link=self.links, attempt=self.links, number=self.number, command=command,
            generation=6, **{**BINDING, **changes},
        ).decode())
        await turns()

    # ---- time --------------------------------------------------------------------------------------

    async def run(self, *, engine: bool = True, looks: int = 5) -> None:
        """Let `looks` looks for a reply pass, the engine stepping between them unless held still."""
        for _ in range(looks):
            await turns()
            if engine and self.engine is not None:
                self.engine.step()
            self.clock.advance(REPLY_PAUSE)
        await turns()

    # ---- what there is -------------------------------------------------------------------------------

    def answers(self) -> list[tuple]:
        return [(one["command"], one["answer"], one["result"]) for one in self.results]

    def log(self, command: str = "c-1") -> str | None:
        found = self.records.command(command)
        return None if found is None else found["state"]

    def log_path(self, command: str = "c-1") -> Path:
        return self.state / "commands" / f"{hashlib.sha256(command.encode()).hexdigest()}.json"

    def forwarded(self) -> bool:
        return Path(engine_records.inbox_dir(self.run_dir, 1)).exists()


async def turns() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.fixture
async def worker(tmp_path):
    seam.reset_hits()
    one = Commanded(tmp_path)
    await one.connect()
    yield one
    one.commands.close()
    one.session.close()
    if one.engine is not None:
        one.engine.kill()


@pytest.fixture
def sends(monkeypatch, worker):
    """The command's log as each forward to an engine was made."""
    real, seen = command_records.send_command, []

    def send_command(run_dir, **command) -> None:
        seen.append(worker.log(command["command"]))
        real(run_dir, **command)

    monkeypatch.setattr(worker_commands.command_records, "send_command", send_command)
    return seen


# ---- execution --------------------------------------------------------------------------------------


async def test_begin_is_durable_before_the_engine_is_given_the_command(worker, sends) -> None:
    await worker.take("live")
    worker.spawn()

    await worker.deliver()
    await worker.run()

    assert sends == ["begin"]
    assert worker.results == [{"command": "c-1", "answer": "ok", "result": 1, "source": "engine"}]
    assert worker.log() == "done" and read_counter(worker.run_dir) == 1


async def test_a_command_is_done_only_once_its_evidence_says_so(worker) -> None:
    await worker.take("live")
    worker.spawn()

    await worker.deliver()
    await worker.run(engine=False)

    assert (worker.answers(), worker.log()) == ([], "begin")
    await worker.run()
    assert (worker.answers(), worker.log()) == ([("c-1", "ok", 1)], "done")
    assert seam.hits()["answer_from_evidence"] > 0


@pytest.mark.parametrize("state", ["exited", "ambiguous"])
async def test_an_engine_lost_after_the_forward_leaves_the_command_indeterminate(worker, state: str) -> None:
    await worker.take("live")
    worker.spawn()
    await worker.deliver()
    await worker.run(engine=False)

    worker.launcher.answers("run-1", "a-1", reply(state))
    await worker.run(engine=False)

    assert worker.answers() == [("c-1", "indeterminate", None)]


async def test_a_reply_made_before_the_engine_ended_is_the_answer(worker) -> None:
    await worker.take("live")
    engine = worker.spawn()
    await worker.deliver()
    await worker.run(engine=False)

    assert engine.step()  # it applies and replies, and is gone before the worker looks again
    worker.kill()
    await worker.run(engine=False)

    assert worker.answers() == [("c-1", "ok", 1)]


@pytest.mark.parametrize(("state", "answered"), [
    ("exited", "engine_gone"), ("cancelled", "engine_gone"), ("ambiguous", "indeterminate"),
])
async def test_an_engine_the_launcher_does_not_have_at_the_forward(worker, state: str, answered: str) -> None:
    await worker.take("live")
    worker.launcher.answers("run-1", "a-1", reply(state))

    await worker.deliver()
    await worker.run()

    assert worker.answers() == [("c-1", answered, None)]
    assert not worker.forwarded()


async def test_a_command_waits_while_the_launcher_cannot_say(worker) -> None:
    await worker.take("live")
    worker.spawn()
    worker.launcher.answers("run-1", "a-1", reply("unreadable"), reply("unreadable"), live("a-1"))

    await worker.deliver()
    await worker.run()

    assert worker.answers() == [("c-1", "ok", 1)]


async def test_a_forward_whose_write_fails_is_made_again(worker, sends) -> None:
    await worker.take("live")
    worker.spawn()
    worker.inbox_fs.armed = True

    await worker.deliver()
    await worker.run()

    assert worker.answers() == [("c-1", "ok", 1)] and len(sends) == 2


async def test_a_forward_that_failed_is_not_taken_for_never_made(worker) -> None:
    await worker.take("live")
    worker.spawn()
    worker.inbox_fs.armed = True  # a failed write does not show whether the engine has it
    await worker.deliver()

    worker.launcher.answers("run-1", "a-1", reply("exited", outcome="failed", evidence="child"))
    await worker.run(engine=False)

    assert worker.answers() == [("c-1", "indeterminate", None)]


async def test_an_engine_refuses_a_kind_it_does_not_know(worker) -> None:
    await worker.take("live")
    worker.spawn()

    await worker.deliver(kind="shout")
    await worker.run()

    assert worker.answers() == [("c-1", "refused", "unknown_kind")]


# ---- the log-state table ----------------------------------------------------------------------------

NOT_EXECUTED = [
    ("none", "command", "note", "superseded", "log"),
    ("pending", "command", "note", "superseded", "record"),
    ("finished", "command", "note", "engine_gone", "record"),
    ("never_started", "command", "note", "superseded", "record"),
    ("none", "command", "abort", "superseded", "log"),
    ("finished", "command", "abort", "already_exited", "record"),
    ("never_started", "command", "abort", "already_exited", "record"),
    ("none", "lookup", "note", "superseded", "log"),
    ("pending", "lookup", "note", "superseded", "record"),
    ("live", "lookup", "note", "superseded", "record"),
    ("finished", "lookup", "note", "superseded", "record"),
    ("never_started", "lookup", "note", "superseded", "record"),
    ("pending", "lookup", "abort", "superseded", "record"),
    ("live", "lookup", "abort", "superseded", "record"),
    ("finished", "lookup", "abort", "superseded", "record"),
]


@pytest.mark.parametrize(("state", "frame_type", "kind", "answered", "source"), NOT_EXECUTED)
async def test_only_the_bound_running_assignment_executes(worker, state, frame_type, kind, answered, source) -> None:
    await worker.take(state)
    worker.spawn()

    await worker.deliver(frame_type, kind=kind)
    await worker.run()

    assert worker.results == [{"command": "c-1", "answer": answered, "result": None, "source": source}]
    assert worker.log() == "done"
    assert not worker.forwarded() and read_counter(worker.run_dir) == 0


@pytest.mark.parametrize("kind", ["note", "abort"])
async def test_an_older_epochs_live_record_executes_nothing(worker, kind: str) -> None:
    await worker.take("live")
    worker.spawn()
    await worker.records.accept(manifests.assignment_frame(1, epoch=2, assignment="a-1-2"))

    await worker.deliver(kind=kind)
    await worker.run()

    assert worker.answers() == [("c-1", "superseded", None)]
    assert not worker.forwarded() and worker.launcher.requests == []


async def test_a_binding_of_another_epoch_than_the_records_executes_nothing(worker) -> None:
    await worker.take("live")
    worker.spawn()

    await worker.deliver(epoch=2)
    await worker.run()

    assert worker.answers() == [("c-1", "superseded", None)]
    assert not worker.forwarded()


@pytest.mark.parametrize("state", ["pending", "finished", "never_started"])
async def test_a_negative_answer_is_durable_before_it_is_sent_and_stays(worker, state: str) -> None:
    await worker.take(state)
    worker.spawn()
    await worker.deliver()
    [first] = worker.results

    await worker.restart()  # the frame that carried it was lost, and the worker with it
    await worker.deliver()
    await worker.run()

    assert worker.states_at_send == ["done", "done"]
    assert worker.results == [first, first]
    assert seam.hits()["durable_negative_answer"] > 0


async def test_a_negative_answer_that_cannot_be_written_ends_the_link_and_is_not_sent(worker) -> None:
    await worker.take("pending")
    worker.fs.armed = True

    with pytest.raises(Unacceptable, match="no sync"):
        await worker.deliver()

    assert worker.answers() == []
    await worker.connect()
    await worker.deliver()
    assert worker.answers() == [("c-1", "superseded", None)]


async def test_a_begin_that_never_reached_the_log_forwards_nothing_and_the_next_delivery_executes(
    worker, sends
) -> None:
    await worker.take("live")
    worker.spawn()
    worker.fs.armed = True

    with pytest.raises(Unacceptable, match="no sync"):
        await worker.deliver()
    await worker.run()
    assert sends == [] and worker.answers() == [] and worker.log() is None

    await worker.connect()
    await worker.deliver()
    await worker.run()
    assert worker.answers() == [("c-1", "ok", 1)] and len(sends) == 1


# ---- one command once -------------------------------------------------------------------------------


async def test_a_delivery_of_a_command_in_flight_joins_it_and_the_newest_link_is_answered(worker, sends) -> None:
    await worker.take("live")
    worker.spawn()
    await worker.deliver()
    await worker.deliver("lookup")
    await worker.connect()
    await worker.deliver()

    await worker.run()

    assert len(sends) == 1 and worker.answers() == [("c-1", "ok", 1)]
    await worker.deliver()
    assert worker.answers() == [("c-1", "ok", 1)] * 2 and len(sends) == 1


async def test_two_deliveries_of_one_unlogged_id_at_once_make_one_execution(worker, sends) -> None:
    await worker.take("live")
    worker.spawn()

    async with worker.records.scan():  # no write runs until it closes
        both = [asyncio.ensure_future(worker.commands.receive("command", "c-1", BINDING, 6)) for _ in range(2)]
        await turns()
    assert await asyncio.gather(*both) == [None, None]
    await worker.run()

    assert len(sends) == 1 and read_counter(worker.run_dir) == 1


async def test_a_known_id_with_another_binding_is_refused_and_logged(worker, sends) -> None:
    await worker.take("live")
    worker.spawn()
    await worker.deliver()
    await worker.run()

    await worker.deliver(arguments='{"a":1}')
    await worker.deliver(arguments='{"a":1}')
    await worker.run()

    assert len(worker.answers()) == 1 and len(sends) == 1
    [logged] = worker.records.evidence()
    assert logged["kind"] == manifest.BINDING_REFUSAL_KIND
    assert logged["body"] == {"command": "c-1", "logged": BINDING, "received": {**BINDING, "arguments": '{"a":1}'}}


async def test_a_log_that_cannot_be_read_answers_nothing(worker) -> None:
    await worker.take("live")
    worker.spawn()
    await worker.records.begin_command("c-1", BINDING)
    log = worker.log_path()
    log.write_bytes(b'{"command":')

    await worker.deliver()
    await worker.deliver("lookup")
    await worker.run()

    assert worker.answers() == [] and not worker.forwarded()
    assert log.read_bytes() == b'{"command":'


# ---- unfinished -------------------------------------------------------------------------------------


@pytest.mark.parametrize("frame_type", ["command", "lookup"])
async def test_a_begin_without_done_is_unfinished_for_good_after_a_restart(worker, frame_type: str) -> None:
    await worker.take("live")
    worker.spawn()
    await worker.deliver()
    await worker.run(engine=False)

    await worker.restart()
    assert worker.log() == "unfinished"
    await worker.deliver(frame_type)
    await worker.run()  # the engine applies what was forwarded to it, and replies
    await worker.deliver(frame_type)

    assert worker.answers() == [("c-1", "indeterminate", None)] * 2
    assert worker.log() == "unfinished" and read_counter(worker.run_dir) == 1
    assert seam.hits()["unfinished_is_final"] > 0


async def test_a_begin_that_no_execution_holds_is_unfinished_when_it_is_met(worker) -> None:
    await worker.take("live")
    worker.spawn()
    await worker.records.begin_command("c-1", BINDING)  # as one whose start could not read it then

    await worker.deliver()
    await worker.run()

    assert worker.answers() == [("c-1", "indeterminate", None)]
    assert worker.log() == "unfinished" and not worker.forwarded()


@pytest.mark.parametrize("frame_type", ["command", "lookup"])
async def test_a_begin_whose_sync_failed_is_unfinished_and_never_forwarded(worker, frame_type: str) -> None:
    await worker.take("live")
    worker.spawn()
    worker.fs.behind = worker.log_path()
    with pytest.raises(Unacceptable, match="no sync"):
        await worker.deliver()
    assert worker.log() == "begin"

    await worker.connect()
    await worker.deliver(frame_type)
    await worker.run()
    await worker.deliver()
    await worker.run()

    assert worker.answers() == [("c-1", "indeterminate", None)] * 2 and worker.log() == "unfinished"
    assert not worker.forwarded() and read_counter(worker.run_dir) == 0


# ---- aborts, with the real launcher -----------------------------------------------------------------


class OfNode:
    """The launcher of a `Node` as the worker reaches it: each request kept, with the log of its
    command as it was sent."""

    def __init__(self) -> None:
        self.node: Node | None = None
        self.log = lambda command: None
        self.requests: list[tuple[str, str]] = []  # (verb, command id)
        self.logs: list[str | None] = []
        # called with each request and what answers it, for a test to lose one or the other
        self.through = lambda message, handle: handle(message)
        self.down = False  # no launcher listens

    async def query(self, run: str, assignment: str) -> dict:
        self._connect()
        return self.node.launchers[-1].handle({"verb": "query", "run": run, "assignment": assignment})

    async def request(self, message: dict) -> dict:
        self.requests.append((message["verb"], message["command"]))
        self.logs.append(self.log(message["command"]))
        self._connect()
        return self.through(message, self.node.launchers[-1].handle)

    def _connect(self) -> None:
        if self.down:
            raise ConnectionRefusedError("no launcher listens")


class Aborting(Commanded):
    """The worker with a real launcher on its run root, whose engines run only as a test says."""

    def __init__(self, directory: Path) -> None:
        super().__init__(directory, OfNode())
        self.node = self.launcher.node = Node(self.run_root)
        self.launcher.log = self.log

    async def abort(self, command: str = "c-1") -> None:
        await self.deliver(command=command, kind="abort")
        await self.run()

    def effect_record(self, command: str = "c-1") -> dict | None:
        """What the launcher keeps of the id, ``None`` when it never read it."""
        path = Path(effect_path(self.run_root, "a-1", command))
        return codec.decode(path.read_bytes()) if path.exists() else None

    def effect(self, command: str = "c-1") -> str | None:
        record = self.effect_record(command)
        return None if record is None else record["effect"]


@pytest.fixture
async def aborting(tmp_path):
    seam.reset_hits()
    one = Aborting(tmp_path)
    await one.connect()
    yield one
    one.commands.close()
    one.session.close()
    one.node.close()


def terminated(child) -> None:
    """The engine ends of the launcher's signal, with no exit record."""
    child.die(-signal.SIGTERM)


def completed(child) -> None:
    child.run()
    child.end(0)


async def test_an_abort_of_a_pending_assignment_begins_and_cancels_it(aborting) -> None:
    await aborting.take("pending")
    aborting.node.open()

    await aborting.abort()

    assert (aborting.launcher.requests, aborting.launcher.logs) == ([("cancel", "c-1")], ["begin"])
    assert aborting.results == [{"command": "c-1", "answer": "cancelled", "result": None, "source": "effect"}]
    assert (aborting.log(), aborting.effect(), aborting.node.record()["state"]) == ("done", "cancelled", "cancelled")
    assert aborting.states_at_send == ["done"]


@pytest.mark.parametrize(("ends", "answered"), [(terminated, "stopped"), (completed, "already_exited")])
async def test_an_abort_of_a_live_assignment_begins_and_stops_it(aborting, ends, answered: str) -> None:
    await aborting.take("live")
    _, child = aborting.node.live()

    await aborting.abort()
    assert set(aborting.launcher.requests) == {("stop", "c-1")} and set(aborting.launcher.logs) == {"begin"}
    assert (aborting.answers(), aborting.log(), aborting.effect()) == ([], "begin", "signalled")

    ends(child)
    await aborting.run()
    assert (aborting.answers(), aborting.log()) == ([("c-1", answered, None)], "done")
    assert aborting.results[0]["source"] == "effect"
    assert not aborting.forwarded()


async def test_an_abort_at_starting_acts_on_nothing_and_waits_for_the_end(aborting) -> None:
    await aborting.take("pending")
    _, child = aborting.node.start()

    await aborting.abort()
    assert (aborting.answers(), aborting.effect()) == ([], "not_acted")

    completed(child)
    await aborting.run()
    assert aborting.answers() == [("c-1", "already_exited", None)]
    assert aborting.effect() == "not_acted"


@pytest.mark.parametrize("second", ["before_it_is_read", "after_its_no_op", "with_a_retry"])
async def test_two_aborts_one_disposition_two_answers(aborting, second: str) -> None:
    """The engine ends of the first abort's signal, before the launcher has read the second request,
    after the second recorded that it does nothing, or with that reply lost and the request sent
    again: one signal, and each id keeps its own answer however often it is delivered."""
    await aborting.take("live")
    _, child = aborting.node.live()
    unread = [True] if second == "before_it_is_read" else []
    drop = [True] if second == "with_a_retry" else []

    def through(message, handle):
        if message["command"] == "c-2":
            if unread:
                raise EOFError("the launcher ended the connection")
            if drop:
                drop.pop()
                handle(message)
                raise EOFError("the launcher ended the connection")
        return handle(message)

    aborting.launcher.through = through
    await aborting.abort("c-1")
    await aborting.abort("c-2")
    assert (aborting.effect("c-1"), aborting.effect("c-2")) == ("signalled", None if unread else "none")
    assert aborting.answers() == [] and not drop

    terminated(child)
    await aborting.run()
    if unread:
        assert aborting.answers() == [("c-1", "stopped", None)]
        unread.clear()
        await aborting.run()

    answered = [("c-1", "stopped", None), ("c-2", "already_exited", None)]
    assert sorted(aborting.answers()) == answered
    assert (aborting.effect("c-1"), aborting.effect("c-2")) == ("signalled", "none")
    assert aborting.effect_record("c-2")["acting"] == "c-1"
    assert (aborting.log("c-1"), aborting.log("c-2")) == ("done", "done")

    await aborting.abort("c-1")
    await aborting.abort("c-2")
    assert aborting.answers()[2:] == answered


async def test_an_abort_that_comes_after_another_ones_stop_says_what_it_did_itself(aborting) -> None:
    """c-2 is first met at the ``finished`` record of an engine c-1 stopped: it sent the launcher
    nothing, so its answer is not `stopped`, though the assignment ended ``aborted``."""
    await aborting.take("live")
    _, child = aborting.node.live()
    await aborting.abort("c-1")
    terminated(child)
    await aborting.run()
    await aborting.records.finish("a-1", manifests.completion(1, outcome="aborted"))
    assert (aborting.node.record()["state"], aborting.node.record()["outcome"]) == ("exited", "aborted")

    await aborting.abort("c-2")
    await aborting.abort("c-1")

    stopped, later, again = aborting.results
    assert later == {"command": "c-2", "answer": "already_exited", "result": None, "source": "record"}
    assert stopped == again == {"command": "c-1", "answer": "stopped", "result": None, "source": "effect"}
    assert ("stop", "c-2") not in aborting.launcher.requests
    assert not Path(effect_path(aborting.run_root, "a-1", "c-2")).exists()
    assert aborting.log("c-2") == "done"


@pytest.mark.parametrize("ended", [False, True])
async def test_an_abort_whose_acting_id_s_begin_stands_alone(aborting, ended: bool) -> None:
    await aborting.take("live")
    _, child = aborting.node.live()
    write_effect(aborting.node, "begin", command="c-0")  # its launcher died around the signal
    if ended:
        completed(child)

    await aborting.abort()

    if ended:  # nothing shows what c-0 did
        assert aborting.answers() == [("c-1", "indeterminate", None)]
        assert (aborting.effect("c-0"), aborting.effect("c-1")) == ("uncertain", "none")
        return
    # no stop yet, and its engine lives: it is signalled under the acting id (P.7.3)
    assert aborting.answers() == [] and (aborting.effect("c-0"), aborting.effect("c-1")) == ("signalled", "none")
    terminated(child)
    await aborting.run()
    assert aborting.answers() == [("c-1", "already_exited", None)]


@pytest.mark.parametrize("lives", [False, True])
async def test_an_abort_whose_own_begin_stands_alone(aborting, lives: bool) -> None:
    await aborting.take("live")
    _, child = aborting.node.live()
    write_effect(aborting.node, "begin")
    if not lives:
        child.die(1)

    await aborting.abort()

    if not lives:
        assert (aborting.answers(), aborting.effect()) == ([("c-1", "indeterminate", None)], "uncertain")
        return
    assert (aborting.answers(), aborting.effect()) == ([], "signalled")  # again, under its id
    terminated(child)
    await aborting.run()
    assert aborting.answers() == [("c-1", "stopped", None)]


async def test_an_abort_of_a_pending_assignment_whose_lock_is_held_is_indeterminate(aborting) -> None:
    await aborting.take("pending")
    aborting.node.open()
    lock = try_lock(aborting.run_dir)
    try:
        await aborting.abort()
    finally:
        lock.release()

    assert aborting.answers() == [("c-1", "indeterminate", None)]
    assert aborting.node.record()["state"] == "ambiguous"


async def test_an_assignment_that_turns_ambiguous_after_the_signal_leaves_the_abort_indeterminate(aborting) -> None:
    await aborting.take("live")
    _, child = aborting.node.live()
    await aborting.abort()
    assert aborting.answers() == []

    aborting.node.open()  # the engine is adopted, and leaves no exit record
    terminated(child)
    await aborting.run()

    assert aborting.answers() == [("c-1", "indeterminate", None)]
    assert (aborting.effect(), aborting.node.record()["state"]) == ("signalled", "ambiguous")


@pytest.mark.parametrize("read", [False, True], ids=["request-lost", "reply-lost"])
async def test_an_abort_lost_on_its_way_is_sent_again_with_its_id_and_acts_once(aborting, read: bool) -> None:
    await aborting.take("live")
    _, child = aborting.node.live()
    lost: list[dict] = []

    def lose(message, handle):
        if len(lost) == 2:
            return handle(message)
        lost.append(message)
        if read:
            handle(message)
        raise EOFError("the launcher ended the connection")

    aborting.launcher.through = lose
    await aborting.abort()
    terminated(child)
    await aborting.run()

    assert set(aborting.launcher.requests) == {("stop", "c-1")} and len(lost) == 2
    assert (aborting.answers(), aborting.effect()) == ([("c-1", "stopped", None)], "signalled")


@pytest.mark.parametrize("said", [
    {"ok": False, "reason": "io_error"},
    {"ok": True, "state": "unreadable", "reason": None, "effect": None, "acting": None},
    {"ok": True, "state": "live", "reason": None, "effect": None, "acting": None},
    {"ok": True, "state": "live", "reason": None, "effect": "begin", "acting": None},
    {"ok": True, "state": "exited", "reason": None, "effect": "signalled", "acting": None},
    "refused",
])
async def test_a_launcher_reply_that_says_no_effect_answers_nothing(aborting, said) -> None:
    await aborting.take("pending")
    aborting.node.open()
    aborting.launcher.through = lambda message, handle: said
    await aborting.abort()
    assert (aborting.answers(), aborting.log()) == ([], "begin")

    aborting.launcher.through = lambda message, handle: handle(message)
    await aborting.run()
    assert aborting.answers() == [("c-1", "cancelled", None)]


async def test_an_abort_whose_begin_cannot_be_written_asks_the_launcher_nothing(aborting) -> None:
    await aborting.take("pending")
    aborting.node.open()
    aborting.fs.armed = True

    with pytest.raises(Unacceptable, match="no sync"):
        await aborting.deliver(kind="abort")
    await aborting.run()
    assert (aborting.launcher.requests, aborting.answers()) == ([], [])

    await aborting.connect()
    await aborting.abort()
    assert aborting.answers() == [("c-1", "cancelled", None)]


@pytest.mark.parametrize("frame_type", ["command", "lookup"])
@pytest.mark.parametrize("ended", [False, True])
async def test_an_abort_whose_begin_sync_failed_is_unfinished_and_asks_the_launcher_nothing(
    aborting, frame_type: str, ended: bool
) -> None:
    await aborting.take("live")
    _, child = aborting.node.live()
    aborting.fs.behind = aborting.log_path()
    with pytest.raises(Unacceptable, match="no sync"):
        await aborting.deliver(kind="abort")
    assert aborting.log() == "begin"
    if ended:
        completed(child)
        await aborting.records.finish("a-1", manifests.completion(1))

    await aborting.connect()
    await aborting.deliver(frame_type, kind="abort")
    await aborting.run()

    assert (aborting.answers(), aborting.log()) == ([("c-1", "indeterminate", None)], "unfinished")
    assert aborting.launcher.requests == []
    assert not Path(effect_path(aborting.run_root, "a-1", "c-1")).exists()


async def test_an_abort_in_flight_is_joined_and_its_answer_stays(aborting) -> None:
    await aborting.take("live")
    _, child = aborting.node.live()
    await aborting.abort()
    await aborting.deliver("lookup", kind="abort")
    await aborting.connect()
    await aborting.abort()
    assert aborting.answers() == []

    terminated(child)
    await aborting.run()
    assert aborting.answers() == [("c-1", "stopped", None)]

    await aborting.records.finish("a-1", manifests.completion(1, outcome="aborted"))
    await aborting.deliver(kind="abort")
    assert aborting.answers() == [("c-1", "stopped", None)] * 2


async def test_an_abort_begun_before_a_restart_is_indeterminate_whatever_its_effect_became(aborting) -> None:
    await aborting.take("live")
    _, child = aborting.node.live()
    await aborting.abort()

    await aborting.restart()
    terminated(child)
    await aborting.abort()

    assert (aborting.answers(), aborting.log()) == ([("c-1", "indeterminate", None)], "unfinished")
    assert aborting.effect() == "signalled"


# ---- sent again at a start --------------------------------------------------------------------------


async def parked(aborting, state: str, command: str = "c-1"):
    """An abort begun by a process that dies before any request of it reaches a launcher."""
    await aborting.take(state)
    if state == "live":
        _, child = aborting.node.live()
    else:
        child = None
        aborting.node.open()
    aborting.launcher.down = True
    await aborting.abort(command)
    assert (aborting.log(command), aborting.effect(command)) == ("begin", None)
    aborting.launcher.down = False
    aborting.launcher.requests.clear()
    return child


@pytest.mark.parametrize(("state", "verb", "effect"), [("pending", "cancel", "cancelled"), ("live", "stop", "signalled")])
async def test_a_start_sends_an_unfinished_abort_again_and_answers_it_indeterminate(
    aborting, state: str, verb: str, effect: str
) -> None:
    await parked(aborting, state)

    await aborting.restart()
    await aborting.run()

    assert aborting.launcher.requests == [(verb, "c-1")]
    assert (aborting.effect(), aborting.answers()) == (effect, [])
    await aborting.abort()
    assert (aborting.answers(), aborting.log()) == ([("c-1", "indeterminate", None)], "unfinished")
    assert aborting.launcher.requests == [(verb, "c-1")]


async def test_a_start_sends_every_unfinished_abort_of_an_assignment_and_one_of_them_acts(aborting) -> None:
    await parked(aborting, "live")
    aborting.launcher.down = True
    await aborting.abort("c-2")
    aborting.launcher.down = False
    aborting.launcher.requests.clear()

    await aborting.restart()
    await aborting.run()

    assert sorted(aborting.launcher.requests) == [("stop", "c-1"), ("stop", "c-2")]
    assert sorted((aborting.effect("c-1"), aborting.effect("c-2"))) == ["none", "signalled"]


@pytest.mark.parametrize("closed", ["finished", "never_started", "exited", "ambiguous", "answered", "note"])
async def test_a_start_sends_nothing_where_there_is_nothing_to_end(aborting, closed: str) -> None:
    """A record that is complete, a launcher that reads the assignment ended or ambiguous, an abort
    that is answered and a command that is no abort."""
    if closed == "note":
        await aborting.take("live")
        aborting.node.live()
        await aborting.records.begin_command("c-1", BINDING)
    else:
        child = await parked(aborting, "live")
        if closed == "finished":
            await aborting.records.finish("a-1", manifests.completion(1))
        elif closed == "never_started":
            await aborting.records.finish("a-1", manifests.completion(1, outcome="aborted"))
        elif closed == "exited":
            completed(child)
        elif closed == "ambiguous":
            aborting.node.open()  # the engine is adopted and leaves no exit record
            terminated(child)
        else:
            await aborting.records.answer_command(
                "c-1", {**BINDING, "kind": "abort"}, {"answer": "stopped", "result": None, "source": "effect"}
            )
    aborting.launcher.requests.clear()

    await aborting.restart()
    await aborting.run()

    assert aborting.launcher.requests == [] and aborting.effect() is None


@pytest.mark.parametrize("failing", ["launcher_down", "request_lost", "reply_lost", "refused", "unreadable"])
async def test_an_abort_sent_at_a_start_is_sent_until_the_launcher_takes_it(aborting, failing: str) -> None:
    await parked(aborting, "live")
    failed: list[dict] = []

    def fail(message, handle):
        if len(failed) == 2:
            return handle(message)
        failed.append(message)
        if failing == "reply_lost":
            handle(message)
        if failing == "refused":
            return {"ok": False, "reason": "io_error"}
        if failing == "unreadable":
            return {"ok": True, "state": "unreadable", "reason": None, "effect": None, "acting": None}
        raise EOFError("the launcher ended the connection")

    if failing == "launcher_down":
        aborting.launcher.down = True
    else:
        aborting.launcher.through = fail
    await aborting.restart()
    aborting.launcher.down = False
    await aborting.run()

    assert set(aborting.launcher.requests) == {("stop", "c-1")} and aborting.effect() == "signalled"
    sent = len(aborting.launcher.requests)
    await aborting.run()
    assert len(aborting.launcher.requests) == sent


# ---- through the worker's own start -----------------------------------------------------------------


async def test_a_started_worker_answers_the_commands_its_welcome_brings(tmp_path, monkeypatch) -> None:
    import tempfile

    from ralphd.dist.controller import assignments
    from tests.component.distributed.test_dist_worker_start import Admitting, Node
    from tests.event_wait import wait_for_event_async

    monkeypatch.setattr(assignments, "resends_for", lambda view, manifest: [])
    controller = Admitting(tmp_path, monkeypatch)
    with tempfile.TemporaryDirectory(prefix="wc-") as short, contextlib.closing(controller.conn):
        node = Node(tmp_path, Path(short))
        try:
            await node.take_assignments()

            def answered():
                rows = controller.ledger.read(
                    lambda view: view.rows("SELECT command_id, answer FROM command_bindings ORDER BY command_id")
                )
                return rows if all(answer is not None for _, answer in rows) else None

            async with node.launching(), controller.listening() as url, node.running(url):
                rows = await wait_for_event_async(answered, what="both commands to be answered")
        finally:
            for launcher in node.launchers:
                launcher.close()

    superseded = codec.canonical_dumps({"answer": "superseded", "result": None}).decode()
    assert [tuple(row) for row in rows] == [("c-1", superseded), ("c-2", superseded)]


async def test_a_started_worker_cancels_what_an_abort_names_and_its_run_ends_aborted(tmp_path, monkeypatch) -> None:
    import tempfile

    from ralphd.dist.controller import assignments
    from tests.component.distributed.test_dist_worker_start import Admitting
    from tests.component.distributed.test_dist_worker_start import Node as Started
    from tests.event_wait import wait_for_event_async

    monkeypatch.setattr(assignments, "resends_for", lambda view, manifest: [])
    controller = Admitting(tmp_path, monkeypatch)
    controller.ledger.transition(lambda view: Decision([Write("UPDATE command_bindings SET kind = 'abort'")]))
    with tempfile.TemporaryDirectory(prefix="wa-") as short, contextlib.closing(controller.conn):
        node = Started(tmp_path, Path(short))
        try:
            await node.take_assignments()

            def ended():
                return controller.ledger.read(lambda view: view.rows("SELECT run_id, outcome FROM verdicts")) or None

            def answered():
                rows = controller.ledger.read(lambda view: view.rows("SELECT answer FROM command_bindings"))
                return [codec.decode(answer)["answer"] for (answer,) in rows] if all(a for (a,) in rows) else None

            async with node.launching(), controller.listening() as url, node.running(url):
                verdicts = await wait_for_event_async(ended, what="the aborted run to end")
                answers = await wait_for_event_async(answered, what="both aborts to be answered")
        finally:
            for launcher in node.launchers:
                launcher.close()

    assert [tuple(row) for row in verdicts] == [("run-1", "aborted")]
    assert sorted(answers) == ["already_exited", "cancelled"]
    assert node.records.assignment("a-1")["state"] == "never_started"
    assert "start" not in node.verbs()


async def test_a_started_worker_sends_its_unfinished_abort_before_any_frame(tmp_path) -> None:
    """The process's own start, with no controller to reach: what it cancels is read back and
    recorded never started."""
    import tempfile

    from tests.component.distributed.test_dist_worker_start import Node as Started
    from tests.event_wait import wait_for_event_async

    with tempfile.TemporaryDirectory(prefix="wr-") as short:
        node = Started(tmp_path, Path(short))
        try:
            await node.take_assignments()
            await node.records.begin_command("c-1", {**BINDING, "kind": "abort"})

            def never_started():
                record = node.records.assignment("a-1")
                return record if record["state"] == "never_started" else None

            async with node.launching(), node.running("ws://127.0.0.1:1"):
                record = await wait_for_event_async(never_started, what="the abort to be sent and read back")
        finally:
            for launcher in node.launchers:
                launcher.close()

    assert record["completion"]["outcome"] == "aborted"
    assert node.records.command("c-1")["state"] == "unfinished"
    assert [one["verb"] for one in node.asked if one["verb"] in ("start", "cancel", "stop")] == ["cancel"]
