"""The loopback scenarios: real controller, worker and launcher processes (PRD H.1).

The three processes are started as ``python -m ralphd.dist.controller|worker|launcher <config>``, the
engine is the fake engine, started by the launcher, and the worker dials the controller through the
frame fault proxy's relay, which runs in the test.

The test reads the system through the admin interface (``python -m ralphd.dist.admin`` for what it
asks to be done, the same socket for what it reads) and read-only probes of the node: the engine's
identity and start records, the owner of the run's lock, liveness by recorded pid and start time, and
the ``note`` counter. A run's verdict is read from ``resume``, which refuses a run with no verdict
``not_settled`` and one that succeeded ``succeeded``, and changes nothing either way.

A cut off worker is one whose link the relay swallows both ways: each end aborts it at its heartbeat
deadline, and each link dialled after it gets no welcome within one. The worker says so each time, and
the cut's length is counted in those deadlines.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import signal
import socket
import subprocess
import sys
import tempfile
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from ralphd.dist.protocol import line as wire
from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.lock import LockState, process_holds_lock, read_lock
from ralphd.dist.protocol import codec, engine_records
from ralphd.dist.worker import keys
from ralphd.testing.distfake.engine import read_counter, read_oracle
from ralphd.testing.distfake.proxy import FrameProxy
from ralphd.testing.distfake.relay import FrameRelay, own_host
from tests.component.distributed import journalled
from tests.event_wait import scaled, wait_bound, wait_for_event, wait_for_event_async

pytestmark = pytest.mark.component

REPOSITORY = Path(__file__).resolve().parents[3]
NODE = "node-a"
RUN = "run-1"
EVENTS = 5
HOLD_AT = 2
# the engine releases itself after `hold_timeout`, so one a failed test left behind ends
HELD = {"events": EVENTS, "hold_at": HOLD_AT, "hold_timeout": 600}
# the cut: whole seconds of heartbeat deadline, how many of them it lasts, and events enough that the
# ones emitted in it do not fit the worker's window of unacknowledged frames (32)
CUT_DEADLINE = math.ceil(scaled(2))
CUT_DEADLINES = 5
CUT_EVENTS = 40


def _default_sigint() -> None:
    signal.signal(signal.SIGINT, signal.SIG_DFL)


class Loopback:
    """One controller and node-a's worker and launcher, each a child process, and the relay."""

    def __init__(
        self, directory: Path, relay: FrameRelay, *, heartbeat_deadline: int = 30, node_auth: str = "none"
    ) -> None:
        self.node_auth = node_auth
        self.directory = directory
        self.relay = relay
        self.admin = str(directory / "admin.sock")
        self.root = directory / "runs"
        self.run_dir = self.root / RUN
        self.processes: dict[str, subprocess.Popen] = {}  # by role: the newest of each
        self.started: list[subprocess.Popen] = []
        self.configure(
            "controller",
            listen_host=own_host(),
            listen_port=0,
            catalogue=str(directory / "catalogue.db"),
            **journalled.directories(directory / "catalogue.db"),
            admin_socket=self.admin,
            heartbeat_interval=1,
            heartbeat_deadline=heartbeat_deadline,
            auth="none",
            node_auth=node_auth,
        )
        self.configure(
            "worker",
            node=NODE,
            controller_url=relay.url,
            state_dir=str(directory / "state"),
            run_root=str(self.root),
            launcher_socket=str(directory / "launcher.sock"),
            heartbeat_interval=1,
            heartbeat_deadline=heartbeat_deadline,
            backoff_base=1,
            backoff_ceiling=2,
            retransmit_interval=2,
        )
        self.configure(
            "launcher",
            socket=str(directory / "launcher.sock"),
            run_root=str(self.root),
            engine_command=[sys.executable, "-m", "ralphd.testing.distfake.engine"],
            launch_timeout=600,
        )

    # ---- processes --------------------------------------------------------------------------------

    def configure(self, role: str, **config: Any) -> None:
        (self.directory / f"{role}.json").write_bytes(codec.canonical_dumps(config))

    def command_line(self, role: str, *options: str) -> list[str]:
        return [sys.executable, "-m", f"ralphd.dist.{role}", *options, str(self.directory / f"{role}.json")]

    def spawn(self, role: str) -> Path:
        """Start a process of `role` and return the file its output goes to."""
        log = self.directory / f"{role}-{len(self.started)}.log"
        with open(log, "ab") as output:
            process = subprocess.Popen(
                self.command_line(role), cwd=REPOSITORY, stdin=subprocess.DEVNULL, stdout=output,
                stderr=output, preexec_fn=_default_sigint,  # noqa: PLW1509
            )
        self.processes[role] = process
        self.started.append(process)
        return log

    async def run(self, *command: str) -> tuple[int, str]:
        """Run one command to its end, the relay going on meanwhile."""
        process = await asyncio.create_subprocess_exec(
            *command, cwd=REPOSITORY, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        output, errors = await asyncio.wait_for(process.communicate(), wait_bound())
        return process.returncode, output.decode() + errors.decode()

    def kill(self, role: str) -> None:
        process = self.processes[role]
        assert process.poll() is None, f"the {role} had already ended"
        process.kill()
        process.wait(wait_bound())

    async def start_controller(self) -> None:
        """Start the controller and point the relay at the port it took."""
        log = self.spawn("controller")

        def listening() -> str | None:
            assert self.processes["controller"].poll() is None, log.read_text()
            found = [line for line in log.read_text().splitlines() if line.startswith("controller: listening on ")]
            return found[0].rsplit(" ", 1)[1] if found else None

        self.relay.target = f"ws://{await wait_for_event_async(listening, what='the controller to listen')}"

    async def join(self) -> None:
        """Provision and register node-a, then start its launcher and its worker. Under `node_auth`
        ``key`` it is registered with the public key of a key put into its state directory."""
        status, output = await self.run(*self.command_line("worker", "--init"))
        assert status == 0, output
        given = {}
        if self.node_auth == "key":
            key = keys.generate()
            keys.write(self.directory / "state" / keys.CURRENT_FILE, key)
            given["public_key"] = key.public_key
        await self.ask("register", node=NODE, identity=output.strip(), **given)
        self.spawn("launcher")
        await wait_for_event_async(
            lambda: os.path.exists(self.directory / "launcher.sock") or None, what="the launcher's socket"
        )
        self.spawn("worker")

    # ---- the admin interface ----------------------------------------------------------------------

    async def ask(self, verb: str, **arguments: Any) -> dict:
        """One verb through ``python -m ralphd.dist.admin``; the answer, a refusal included."""
        if verb in wire.WRITE_VERBS:  # without an id the client says on stderr which one it made
            arguments = {"id": uuid.uuid4().hex, **arguments}
        status, output = await self.run(
            sys.executable, "-m", "ralphd.dist.admin", self.admin, verb, codec.canonical_dumps(arguments).decode()
        )
        assert status in (0, 1), output
        reply = json.loads(output)
        assert reply["ok"] is (status == 0), reply
        return reply

    def look(self, verb: str, **arguments: Any) -> dict:
        """A verb that only reads, asked on the admin socket. It needs nothing of the link."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(wait_bound())
            client.connect(self.admin)
            client.sendall(socket_line.line({**arguments, "verb": verb}) + b"\n")
            with client.makefile("rb") as replies:
                reply = json.loads(replies.readline())
        assert reply.pop("ok"), reply
        return reply

    def items(self, verb: str, **arguments: Any) -> list[dict]:
        reply = self.look(verb, **arguments)
        assert reply["cursor"] is None
        return reply["items"]

    def node(self) -> dict | None:
        """What ``nodes`` says of node-a while it has a welcomed link."""
        return next((one for one in self.look("nodes")["items"] if one["node"] == NODE and one["eligible"]), None)

    async def linked(self) -> None:
        await wait_for_event_async(self.node, what="node-a to be welcomed")

    async def unlinked(self) -> None:
        await wait_for_event_async(lambda: self.node() is None or None, what="node-a's link to end")

    async def committed(self, count: int) -> list[dict]:
        def found() -> list[dict] | None:
            events = self.items("events", run=RUN)
            return events if len(events) >= count else None

        return await wait_for_event_async(found, what=f"{count} committed events")

    async def completed(self, *, final: int) -> None:
        """Wait for the verdict of the run's one assignment and hold the history to the engine's."""
        def settled() -> dict | None:
            catalogue = self.look("catalogue")
            whole = catalogue["completion_pending"] and len(self.items("events", run=RUN)) >= final
            return catalogue if whole else None

        catalogue = await wait_for_event_async(settled, what="the run to complete")
        [assignment] = catalogue["assignments"]
        [pending] = catalogue["completion_pending"]
        tuple_ = pending["tuple"]
        assert (tuple_["assignment"], tuple_["epoch"]) == (assignment["assignment"], 1)
        assert (tuple_["outcome"], tuple_["final"]) == ("succeeded", final)
        assert (catalogue["stop"], catalogue["holds"]) == (None, [])
        assert await self.ask("resume", run=RUN) == {"ok": False, "status": 409, "reason": "succeeded"}
        assert self.look("catalogue")["assignments"] == [assignment]
        self.assert_history(final)

    def deadlines_missed(self) -> int:
        """How often a link of the worker's has passed its heartbeat deadline in silence."""
        return sum(
            " ended: " in line and line.endswith(("heartbeat_timeout", "handshake_timeout"))
            for log in self.directory.glob("worker-*.log")
            for line in log.read_text().splitlines()
        )

    async def verdict_epoch_and_holds(self) -> dict:
        """What the catalogue says of the run's verdict, epoch and holds, and how far its history goes."""
        catalogue = self.look("catalogue")
        return {
            **{name: catalogue[name] for name in ("id", "stop", "holds", "assignments", "completion_pending")},
            "resume": await self.ask("resume", run=RUN),
            "events": self.items("events", run=RUN),
        }

    def assert_history(self, count: int) -> None:
        """``events`` holds exactly the lines of the engine's source, ``events/1.jsonl``."""
        events = self.items("events", run=RUN)
        source = Path(engine_records.source_path(self.run_dir, 1)).read_bytes()
        assert "".join(event["content"] + "\n" for event in events).encode() == source
        assert [(event["epoch"], event["seq"]) for event in events] == [(1, seq) for seq in range(1, count + 1)]

    # ---- the node's probes ------------------------------------------------------------------------

    def identity(self) -> dict:
        return json.loads(Path(engine_records.identity_path(self.run_dir)).read_bytes())

    def starts(self) -> list[tuple[str, int]]:
        """The engine's start and lock records: what started and locked, and how often."""
        return [(one["record"], one["epoch"]) for one in read_oracle(self.run_dir) if one["record"] in ("start", "lock")]

    def assert_live_engine(self, engine: dict) -> None:
        """The one engine `engine` names still runs, unexited, and holds the run's lock."""
        assert self.identity() == engine
        assert engine["exit"] is None
        assert engine_records.proc_running(engine["pid"], engine["start_time"])
        assert process_holds_lock(engine["pid"], self.run_dir)
        assert self.starts() == [("start", 1), ("lock", 1)]

    async def held(self) -> dict:
        """Wait until the engine is at its hold point with what it emitted committed; its identity."""
        await self.committed(HOLD_AT)
        self.assert_history(HOLD_AT)
        engine = self.identity()
        self.assert_live_engine(engine)
        return engine

    async def command(self, command: str, kind: str) -> dict:
        """The command's answer. A reply of ``pending``, the controller's request timeout having passed
        with no answer yet, is asked for again with the same id, as a client does: an id acts once.
        Any other reply, a refusal included, is judged as it is."""

        async def answered() -> dict:
            while True:
                reply = await self.ask("command", id=command, run=RUN, kind=kind, arguments={})
                if (reply["ok"], reply.get("state")) != (True, "pending"):
                    return reply

        reply = await asyncio.wait_for(answered(), wait_bound())
        assert (reply["ok"], reply.get("state")) == (True, "answered"), reply
        return reply

    # ---- the end ----------------------------------------------------------------------------------

    def logs(self) -> str:
        return "".join(f"--- {log.name}\n{log.read_text()}" for log in sorted(self.directory.glob("*.log")))

    def close(self) -> None:
        for process in self.started:
            process.kill()
            process.wait(wait_bound())
        # an engine is nobody's child once its launcher is gone: end what is left, and see it end
        try:
            engine = self.identity()
        except FileNotFoundError:
            return
        if engine_records.proc_running(engine["pid"], engine["start_time"]):
            with contextlib.suppress(ProcessLookupError):
                os.kill(engine["pid"], signal.SIGKILL)
        wait_for_event(
            lambda: not engine_records.proc_running(engine["pid"], engine["start_time"]) or None,
            what="the engine to end",
        )


@contextlib.asynccontextmanager
async def loopback(**options: Any) -> AsyncIterator[Loopback]:
    """An initialised catalogue with its controller up, behind the relay. No node has joined."""
    with tempfile.TemporaryDirectory(prefix="dl-") as short:  # a socket path is short
        # no fault is set: the relay is the link's path, and its target follows the controller's port
        async with FrameRelay(FrameProxy(seed=98), "", name=NODE) as relay:
            one = Loopback(Path(os.path.realpath(short)), relay, **options)
            try:
                status, output = await one.run(*one.command_line("controller", "--init"))
                assert status == 0, output
                await one.start_controller()
                yield one
            except BaseException:
                print(one.logs())
                raise
            finally:
                one.close()


@pytest.mark.parametrize("restarted", ["controller", "worker"])
async def test_a_restart_during_a_live_run_keeps_the_engine(restarted: str) -> None:
    async with loopback() as one:
        await one.join()
        await one.linked()
        await one.ask("submit", run=RUN, payload=HELD, node=NODE)
        engine = await one.held()
        assert (await one.command("before", "note"))["result"] == 1
        before = one.look("catalogue")
        assert await one.ask("resume", run=RUN) == {"ok": False, "status": 409, "reason": "not_settled"}
        old = one.processes[restarted].pid

        one.kill(restarted)
        one.assert_live_engine(engine)  # the run goes on without it
        if restarted == "controller":
            await one.start_controller()  # a new controller has no link until the worker dials it
        else:
            await one.unlinked()  # so the link seen next is the new worker's
            one.spawn("worker")
        assert one.processes[restarted].pid != old
        await one.linked()

        one.assert_live_engine(engine)
        one.assert_history(HOLD_AT)
        after = one.look("catalogue")
        for name in ("id", "stop", "holds", "assignments", "completion_pending"):
            assert after[name] == before[name], name
        # a command still reaches that engine
        assert (await one.command("after", "note"))["result"] == 2
        assert read_counter(one.run_dir) == 2

        await one.command("release", "release")
        await one.completed(final=EVENTS)

        ended = one.identity()
        assert {**ended, "exit": None} == engine
        assert ended["exit"]["outcome"] == "succeeded"
        assert one.starts() == [("start", 1), ("lock", 1)]
        await wait_for_event_async(
            lambda: not engine_records.proc_running(engine["pid"], engine["start_time"]) or None,
            what="the engine to end",
        )
        assert read_lock(one.run_dir) is LockState.FREE


async def test_a_command_answered_pending_is_asked_again_with_its_id(monkeypatch: pytest.MonkeyPatch) -> None:
    async with loopback() as one:
        await one.join()
        await one.linked()
        await one.ask("submit", run=RUN, payload=HELD, node=NODE)
        await one.held()
        ask, asked = one.ask, []

        async def late(verb: str, **arguments: Any) -> dict:
            reply = await ask(verb, **arguments)
            asked.append(arguments["id"])
            # in place of the first reply, the one a client gets when the request timeout passes first
            return reply if len(asked) > 1 else {"ok": True, "id": arguments["id"], "state": "pending"}

        monkeypatch.setattr(one, "ask", late)
        assert (await one.command("once", "note"))["result"] == 1
        assert asked == ["once", "once"]
        monkeypatch.undo()

        await one.command("release", "release")
        await one.completed(final=EVENTS)  # the engine takes every waiting command before it exits
        assert read_counter(one.run_dir) == 1


@pytest.mark.parametrize(
    "first",
    [
        {"ok": False, "reason": "node_unreachable"},
        {"ok": False, "id": "once", "state": "pending"},
        {"ok": True, "id": "once", "state": "unknown"},
    ],
    ids=["refused", "refused-pending", "another-state"],
)
async def test_a_command_with_any_other_reply_fails_without_a_second_ask(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, first: dict
) -> None:
    asked = []

    async def ask(self: Loopback, verb: str, **arguments: Any) -> dict:
        asked.append((verb, arguments["id"]))
        return first if len(asked) == 1 else {"ok": True, "id": "once", "state": "answered", "result": 1}

    monkeypatch.setattr(Loopback, "ask", ask)
    async with FrameRelay(FrameProxy(seed=98), "", name=NODE) as relay:
        with pytest.raises(AssertionError):
            await Loopback(tmp_path, relay).command("once", "note")
    assert asked == [("command", "once")]


async def test_a_worker_cut_off_while_its_engine_emits_delivers_every_event_once() -> None:
    async with loopback(heartbeat_deadline=CUT_DEADLINE) as one:
        await one.join()
        await one.linked()
        await one.ask("submit", run=RUN, payload={**HELD, "events": CUT_EVENTS}, node=NODE)
        engine = await one.held()
        before = await one.verdict_epoch_and_holds()
        assert before["resume"] == {"ok": False, "status": 409, "reason": "not_settled"}
        assert [a["epoch"] for a in before["assignments"]] == [1]
        assert (before["stop"], before["holds"], before["completion_pending"]) == (None, [], [])

        missed = one.deadlines_missed()
        one.relay.proxy.set_mode("blackhole", name=NODE)
        await one.unlinked()
        # no command reaches the engine over a cut link: its release goes straight into its inbox
        engine_records.send_command(
            one.run_dir, inbox=1, command="offline", assignment=engine["assignment"], epoch=1, kind="release"
        )
        await wait_for_event_async(lambda: one.identity()["exit"], what="the engine to exit")
        source = Path(engine_records.source_path(one.run_dir, 1)).read_bytes()
        assert source.count(b"\n") == CUT_EVENTS
        for deadline in range(1, CUT_DEADLINES + 1):
            await wait_for_event_async(
                lambda: one.deadlines_missed() >= missed + deadline or None, what=f"{deadline} deadlines missed"
            )
            assert one.node() is None
            assert await one.verdict_epoch_and_holds() == before, deadline

        one.relay.proxy.set_mode("pass", name=NODE)
        await one.completed(final=CUT_EVENTS)
        assert {**one.identity(), "exit": None} == engine
        assert one.starts() == [("start", 1), ("lock", 1)]


async def test_a_job_for_an_absent_node_waits_across_a_controller_restart() -> None:
    async with loopback() as one:
        await one.ask("submit", run=RUN, payload={"events": EVENTS}, node=NODE)

        def assert_queued() -> list[dict]:
            jobs = one.items("jobs")
            assert [(job["run_id"], job["node"]) for job in jobs] == [(RUN, NODE)]
            assert one.items("assignments") == one.items("runs") == []
            assert one.look("catalogue")["holds"] == [] and one.node() is None
            return jobs

        queued = assert_queued()
        one.kill("controller")
        await one.start_controller()
        assert assert_queued() == queued
        assert not one.run_dir.exists()

        await one.join()
        await one.completed(final=EVENTS)
        assert [(a["run_id"], a["node"], a["epoch"]) for a in one.items("assignments")] == [(RUN, NODE, 1)]
        assert one.items("jobs") == queued
        assert one.starts() == [("start", 1), ("lock", 1)]
