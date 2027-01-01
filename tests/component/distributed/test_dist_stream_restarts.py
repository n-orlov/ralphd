"""Followers of a run across restarts (PRD F.3): from any id a client was given, the rest follows with no
gap and no duplicate.

The first test is made of real processes on loopback: the controller under ``auth: token``, node-a's worker
under a limit on its address space, its launcher and a fake engine, with the worker's link through the fault
proxy. A log follower and an event follower stay on one run while the controller is killed three times, the
worker once, and the link is cut; each client reconnects from the last id it was given.

The others run the controller, its API, the worker and the launcher in the test's process, on fake clocks,
the run directory holding what the fake engine writes: one test for each further way of resuming.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import sys
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from ralphd.dist.protocol import codec, cursors, frames
from ralphd.dist.protocol import line as wire
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start, streaming
from ralphd.dist.worker import start as worker_start
from ralphd.log_merge import OUTPUT_FILENAME
from ralphd.testing.distfake.engine import read_oracle
from ralphd.testing.distfake.history import iteration_dir
from ralphd.testing.distfake.proxy import FrameProxy, of_type
from ralphd.testing.distfake.relay import FrameRelay, own_host
from tests.component.distributed.test_dist_history_acceptance import around, resumed  # noqa: F401 - a fixture
from tests.component.distributed.test_dist_history_failures import MODULE as PACED
from tests.component.distributed.test_dist_history_follow import (
    engine_of,
    growing,  # noqa: F401 - a fixture
    log,
    logs_of,
    ran,
    ran_as_legacy,
    rewritten,
)
from tests.component.distributed.test_dist_history_reads import reading, world  # noqa: F401 - a fixture
from tests.component.distributed.test_dist_stream_logs import (
    Stream,
    checked,
    clocks,  # noqa: F401 - a fixture
    cursorless,
    reached,
    settle,
    whole,
    written_logs,
)
from tests.component.distributed.test_dist_stream_viewers import (
    SAID,
    Processes,
    address_space_limit,
)
from tests.component.distributed.test_dist_worker_start import node  # noqa: F401 - a fixture
from tests.event_wait import scaled, wait_bound, wait_for_event_async
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

RUN = "run-1"
NODE = "node-a"
WORKER_ADDRESS_SPACE = 256 * 1024 * 1024
EVENTS = 60
ITERATIONS = 3
LOG_BYTES = 200 * 1024  # of each iteration
LINES = [200, 4000, 20000]  # some longer than one message holds


# --- real processes ---------------------------------------------------------------------------------


class Deployment:
    """The controller, node-a's worker and launcher, the run submitted to the node, and the fault proxy
    between the worker and the controller. The controller takes new ports at each start."""

    def __init__(self, directory: Path, relay: FrameRelay, processes: Processes) -> None:
        self.directory = directory
        self.relay = relay
        self.processes = processes
        self.api = 0
        self.up = asyncio.Event()  # the controller listens
        self.starts = 0
        self.bearer = ""

    async def start_controller(self) -> None:
        name = f"controller-{self.starts}"
        self.starts += 1
        config = str(self.directory / "controller.json")
        controller = self.processes.spawn(name, sys.executable, "-m", "ralphd.dist.controller", config)

        def listening() -> list[int] | None:
            assert controller.poll() is None, self.processes.log(name)
            said = self.processes.log(name).splitlines(keepends=True)
            ports = [
                int(line.rsplit(":", 1)[1]) for line in said
                if line.endswith("\n") and "listening on " in line
            ]
            return ports if len(ports) == 2 else None

        worker_port, self.api = await wait_for_event_async(listening, what="the controller to listen")
        self.relay.target = f"ws://{own_host()}:{worker_port}"
        self.controller = controller
        self.up.set()

    def kill_controller(self) -> None:
        self.up.clear()
        assert self.controller.poll() is None
        self.controller.kill()
        self.controller.wait(wait_bound())

    def start_worker(self) -> None:
        self.worker = self.processes.spawn(
            f"worker-{self.starts}", sys.executable, "-m", "ralphd.dist.worker",
            str(self.directory / "worker.json"), limit=WORKER_ADDRESS_SPACE,
        )
        assert address_space_limit(self.worker.pid) == WORKER_ADDRESS_SPACE

    def kill_worker(self) -> None:
        assert self.worker.poll() is None
        self.worker.kill()
        self.worker.wait(wait_bound())

    async def admin(self, verb: str, request_id: str, **arguments) -> None:
        reader, writer = await asyncio.open_unix_connection(str(self.directory / "admin.sock"))
        writer.write(wire.encode_line(verb, arguments, token=self.bearer, request_id=request_id) + b"\n")
        reply = codec.decode(await asyncio.wait_for(reader.readline(), wait_bound()))
        writer.close()
        assert reply["ok"], reply

    async def write(self, method: str, path: str, request_id: str, body: dict | None = None) -> dict:
        """One write on the API with the first admin's token."""
        sent = b"" if body is None else codec.canonical_dumps(body)
        head = (
            f"{method} /api/v1/{path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n"
            f"Authorization: Bearer {self.bearer}\r\nIdempotency-Key: {request_id}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(sent)}\r\n\r\n"
        )
        reader, writer = await asyncio.open_connection("127.0.0.1", self.api)
        writer.write(head.encode("latin-1") + sent)
        answer = await asyncio.wait_for(reader.read(), wait_bound())
        writer.close()
        head, _, said = answer.partition(b"\r\n\r\n")
        assert head.split()[1].startswith(b"2"), answer
        return codec.decode(said)


@contextlib.asynccontextmanager
async def deployed():
    with tempfile.TemporaryDirectory(prefix="rs-") as short:  # a socket path is short
        directory = Path(short)
        identity = worker_start.init_installation(str(directory / "state"), str(directory / "runs"))
        journalled.init_catalogue(str(directory / "catalogue.db"))
        (directory / "controller.json").write_bytes(codec.canonical_dumps({
            "listen_host": own_host(), "listen_port": 0,
            "catalogue": str(directory / "catalogue.db"), **journalled.directories(str(directory / "catalogue.db")), "admin_socket": str(directory / "admin.sock"),
            "heartbeat_interval": 1, "heartbeat_deadline": int(scaled(15)),
            "auth": "token", "node_auth": "none", "api_host": "127.0.0.1", "api_port": 0,
            "first_admin_file": str(directory / "first-admin"),
        }))
        (directory / "launcher.json").write_bytes(codec.canonical_dumps({
            "socket": str(directory / "s"), "run_root": str(directory / "runs"),
            "engine_command": [*PACED, "engine", short], "launch_timeout": 600,
        }))
        processes = Processes(directory)
        try:
            async with FrameRelay(FrameProxy(seed=59), "ws://unset", name=NODE) as relay:
                (directory / "worker.json").write_bytes(codec.canonical_dumps({
                    "node": NODE, "controller_url": relay.url,
                    "state_dir": str(directory / "state"), "run_root": str(directory / "runs"),
                    "launcher_socket": str(directory / "s"),
                    "heartbeat_interval": 1, "heartbeat_deadline": int(scaled(15)),
                    "backoff_base": 1, "backoff_ceiling": 2, "retransmit_interval": 2,
                }))
                one = Deployment(directory, relay, processes)
                await one.start_controller()
                one.bearer = (directory / "first-admin").read_text(encoding="ascii").strip()
                await one.admin("register", "register-1", node=NODE, identity=identity)
                launcher = str(directory / "launcher.json")
                processes.spawn("launcher", sys.executable, "-m", "ralphd.dist.launcher", launcher)
                await wait_for_event_async(lambda: (directory / "s").exists() or None, what="the launcher's socket")
                one.start_worker()
                processes.allow(0)
                await one.admin("submit", "submit-1", run=RUN, node=NODE, payload={
                    "events": EVENTS, "iterations": ITERATIONS, "log_bytes": LOG_BYTES, "line_bytes": LINES,
                })
                yield one
        finally:
            processes.close()


class Follower:
    """A client of one of the run's two streams that, when its connection is gone without an ending, asks
    again from the last id it was given."""

    def __init__(self, deployment: Deployment, of: str, bearer: str) -> None:
        self.deployment = deployment
        self.of = of
        self.bearer = bearer
        self.last: str | None = None
        self.sources: list[str] = []
        self.ending: tuple[str, dict] | None = None
        self.connections = 0
        self.digest = hashlib.sha256()  # of the log's bytes
        self.size = 0
        self.place = (1, 0)  # the iteration and offset up to which the log was given
        self.events: list[dict] = []
        self.task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while self.ending is None:
            await asyncio.wait_for(self.deployment.up.wait(), wait_bound())
            api = self.deployment.api
            try:
                await self._connection(api)
            except (OSError, asyncio.IncompleteReadError):
                pass  # the controller was killed: `up` was cleared before that

    async def _connection(self, port: int) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            named = "" if self.last is None else f"Last-Event-ID: {self.last}\r\n"
            writer.write(
                f"GET /api/v1/runs/{RUN}/{self.of}/stream HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                f"Authorization: Bearer {self.bearer}\r\n{named}\r\n".encode("latin-1")
            )
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), wait_bound())
            assert head.startswith(b"HTTP/1.1 200 "), head
            self.connections += 1
            came = b""
            while self.ending is None:
                if not (more := await asyncio.wait_for(reader.read(1 << 16), wait_bound())):
                    return
                came += more
                end = 0
                for found in SAID.finditer(came):
                    end = found.end()
                    self._take(found[2].decode(), found[1], json.loads(found[3]))
                came = came[end:]
        finally:
            writer.close()

    def _take(self, name: str, ident: bytes | None, data: dict) -> None:
        if name == "source":
            self.sources.append(data["state"])
        elif name == "log":
            text = data["text"].encode("utf-8")  # the engine writes text
            iteration, offset = cursors.log_place(ident.decode(), RUN)
            # it begins where the one before ended, or at the start of a later iteration
            begins = self.place[1] if iteration == self.place[0] else 0
            assert iteration >= self.place[0] and offset - len(text) == begins, (self.place, iteration, offset)
            assert data["iteration"] == iteration
            path = Path(iteration_dir(self.deployment.directory / "runs" / RUN, iteration)) / OUTPUT_FILENAME
            with path.open("rb") as file:
                file.seek(begins)
                assert file.read(len(text)) == text
            self.place = (iteration, offset)
            self.digest.update(text)
            self.size += len(text)
            self.last = ident.decode()
        elif name == "event":
            assert (data["epoch"], data["seq"]) == (1, len(self.events) + 1)
            self.events.append(data)
            self.last = ident.decode()
        else:
            self.ending = (name, data)

    async def until(self, reached: Callable[[], bool], what: str) -> None:
        def look():
            if self.task.done():
                self.task.result()
                assert reached(), (what, self.ending)
            return reached() or None

        await wait_for_event_async(look, what=what)


async def followed_through_restarts() -> None:
    async with deployed() as one:
        made = await one.write("POST", "tokens", "token-1", {"name": "watcher", "role": "viewer", "expires_days": 1})
        logs = Follower(one, "logs", one.bearer)
        events = Follower(one, "events", made["token"])
        processes = one.processes
        allowed = 0

        def allow(more: int) -> None:
            nonlocal allowed
            allowed += more
            processes.allow(allowed)

        async def arrived() -> None:
            """Every event allowed is at the event follower, and the log follower has gone on with them."""
            await events.until(lambda: len(events.events) >= allowed, "the events")
            await logs.until(lambda: logs.size >= allowed * ITERATIONS * LOG_BYTES // EVENTS - 25_000, "the log")

        async def through(disrupt: Callable[[], Awaitable[None]]) -> None:
            """`disrupt` while the followers are mid-way, the engine going on."""
            before = logs.size
            allow(6)
            await logs.until(lambda: logs.size > before, "more of the log")
            await disrupt()
            await arrived()

        async def controller_killed() -> None:
            connections = logs.connections
            one.kill_controller()
            allow(3)
            await one.start_controller()
            await logs.until(lambda: logs.connections > connections, "the log follower to be back")

        async def worker_killed() -> None:
            said = len(logs.sources)
            one.kill_worker()
            await logs.until(lambda: "offline" in logs.sources[said:], "the worker to be offline")
            allow(3)
            one.start_worker()

        async def link_cut() -> None:
            said = len(logs.sources)
            one.relay.proxy.set_mode("cut", name=NODE)
            await logs.until(lambda: "offline" in logs.sources[said:], "the link to be gone")
            allow(3)
            one.relay.proxy.set_mode("pass", name=NODE)

        allow(6)
        await arrived()
        for disrupt in (controller_killed, controller_killed, controller_killed, worker_killed, link_cut):
            await through(disrupt)
        assert allowed < EVENTS and logs.ending is None and events.ending is None

        # the event follower's token is revoked while its stream is open
        await one.write("DELETE", f"tokens/{made['token'].split('_')[3]}", "revoke-1")
        await asyncio.wait_for(events.task, scaled(5))
        assert events.ending == ("error", {"reason": "revoked"})
        oracle = [
            (record["epoch"], record["seq"], record["content"])
            for record in read_oracle(one.directory / "runs" / RUN) if record["record"] == "event"
        ]
        assert [(said["epoch"], said["seq"], codec.decode(said["content"])) for said in events.events] == oracle[
            : len(events.events)
        ]
        assert len(events.events) >= allowed

        processes.allow(EVENTS)
        await asyncio.wait_for(logs.task, wait_bound())
        assert logs.ending == ("end", {"epoch": 1, "verdict": "succeeded"})
        whole_log = logs_of(one.directory / "runs" / RUN)
        assert len(whole_log) == ITERATIONS * LOG_BYTES
        assert (logs.size, logs.digest.hexdigest()) == (len(whole_log), hashlib.sha256(whole_log).hexdigest())
        assert logs.place == (ITERATIONS, LOG_BYTES)
        assert logs.connections >= 4 and events.connections >= 4


def test_followers_receive_exactly_what_there_is_across_three_controller_kills_a_worker_kill_and_a_cut_link() -> None:
    asyncio.run(followed_through_restarts())


# --- further ways of resuming -----------------------------------------------------------------------


LONG = "€".encode() * 30_000 + b"\n"  # several messages, and no data frame holds it
UNFINISHED_LAST = b"and the last " + "é".encode() * 6000  # no newline, several messages


async def reopened(api_, last: str, step, **more) -> tuple[bytes, list[tuple[str, dict]]]:
    """The log bytes and the endings of a new request from `last`."""
    found = await whole(await Stream.open(api_.port, api_.bearer, headers=[("Last-Event-ID", last)], **more), step)
    return found.data, cursorless([one for one in found.others if one.name != "source"])


async def nothing_comes(stream: Stream, step) -> asyncio.Task:
    """Steps both clocks past several polls with no log message and no ending; the read that goes on."""
    waits = asyncio.ensure_future(stream.message(step))
    for _ in range(8):
        step()
        await asyncio.sleep(0)
    assert not waits.done() or waits.result().name == "source", waits.result()
    return waits


async def next_logged(stream: Stream, waits: asyncio.Task, step):
    """The next log message after what `nothing_comes` gave back."""
    await wait_for_event_async(lambda: waits.done() or step(), what="the next message")
    event = waits.result()
    while event.name == "source":
        event = await stream.message(step)
    assert event.name == "log", event
    return event


async def second_epoch(api_, world, content: bytes = b"two\n", *, epoch: int = 2) -> str:  # noqa: F811
    """A new epoch resumed, accepted, its log `content` and its engine over; its assignment."""
    _, assignment = resumed(world, epoch)
    await api_.accepted(assignment)
    written_logs(api_, content, epoch=epoch, assignment=assignment)
    await ran(api_, assignment, epoch)
    return assignment


async def test_a_follower_that_ended_goes_on_when_the_run_is_resumed(world, node, around, clocks) -> None:  # noqa: F811
    async with around() as api_:
        second = await second_epoch(api_, world, b"one\n")
        settle(api_, 2, second, "failed")
        first = await whole(await Stream.open(api_.port, api_.bearer), clocks)
        assert (first.data, first.ending.name) == (b"one\n", "end")

        third = await second_epoch(api_, world, b"two\n", epoch=3)
        settle(api_, 3, third, "failed")

        assert await reopened(api_, first.messages[-1].id, clocks) == (
            b"two\n", [("end", {"epoch": 3, "verdict": "failed"})]
        )
        await api_.freed()


async def test_a_follower_cut_inside_a_long_multibyte_line_goes_on_there(world, node, clocks) -> None:  # noqa: F811
    async with reading(world, node) as api_:
        written_logs(api_, b"before\n" + LONG, b"", UNFINISHED_LAST)
        await ran(api_)
        settle(api_)
        expected = logs_of(api_.run_dir)
        stream = await Stream.open(api_.port, api_.bearer)
        taken = b""
        while True:  # up to the second piece of the long line
            message = await stream.logged(clocks)
            taken += message.bytes
            if message.data["unfinished"] and len(taken) > len(b"before\n") + streaming.MESSAGE_BYTES:
                break
        stream.close()
        assert taken.startswith(b"before\n") and not taken.endswith(b"\n")

        found = await whole(
            await Stream.open(api_.port, api_.bearer, headers=[("Last-Event-ID", message.id)]), clocks
        )

        assert taken + found.data == expected
        checked(api_, found)
        assert found.messages[0].data["unfinished"] is True
        assert found.messages[-1].data["unfinished"] is True and found.messages[-1].data["iteration"] == 3
        assert cursorless(found.others) == [("end", {"epoch": 1, "verdict": "succeeded"})]
        await api_.freed()


async def test_a_follower_cut_at_the_last_piece_is_given_only_the_end(world, node, clocks) -> None:  # noqa: F811
    async with reading(world, node) as api_:
        written_logs(api_, UNFINISHED_LAST)
        await ran(api_)
        settle(api_)
        stream = await Stream.open(api_.port, api_.bearer)
        taken = b""
        while len(taken) < len(UNFINISHED_LAST):
            message = await stream.logged(clocks)
            taken += message.bytes
        stream.close()  # before its end
        assert taken == UNFINISHED_LAST and message.data["unfinished"] is True

        assert await reopened(api_, message.id, clocks) == (b"", [("end", {"epoch": 1, "verdict": "succeeded"})])
        await api_.freed()


async def test_a_run_resumed_between_the_last_byte_and_the_end_is_followed_on(
    world, node, around, clocks  # noqa: F811
) -> None:
    async with around() as api_:
        second = await second_epoch(api_, world, b"one\n")
        stream = await Stream.open(api_.port, api_.bearer)
        last = await stream.logged(clocks)
        assert last.bytes == b"one\n"
        await reached(clocks, 2)  # the worker's last byte is given, and there is no verdict

        settle(api_, 2, second, "failed")
        third = await second_epoch(api_, world, b"two\n", epoch=3)  # no look of the stream in between
        settle(api_, 3, third, "failed")
        rest = await whole(stream, clocks)

        ending = [("end", {"epoch": 3, "verdict": "failed"})]
        assert (rest.data, cursorless([one for one in rest.others if one.name != "source"])) == (b"two\n", ending)
        assert await reopened(api_, last.id, clocks) == (b"two\n", ending)
        await api_.freed()


async def test_a_follower_idle_for_long_gets_what_comes_after(world, node, around, clocks) -> None:  # noqa: F811
    async with around() as api_:
        _, second = resumed(world)
        await api_.accepted(second)
        engine = engine_of(api_.run_dir, epoch=2, assignment=second, events=1, log_bytes=0)
        engine.start()
        number = max(int(one.name) for one in (api_.run_dir / "iterations").iterdir())
        with log(api_.run_dir, number).open("ab") as file:
            file.write(b"early\n")
        stream = await Stream.open(api_.port, api_.bearer)
        assert (await stream.logged(clocks)).bytes == b"early\n"
        began = world.controller.clock.monotonic()
        comments = 0

        def a_second() -> None:
            world.controller.clock.advance(1)
            node.clock.advance(1)

        while world.controller.clock.monotonic() < began + 10 * streaming.KEEP_ALIVE_SECONDS:
            event = await stream.event(a_second)
            assert event.name in ("", "source"), event
            comments += not event.name
        with log(api_.run_dir, number).open("ab") as file:
            file.write(b"late\n")
        await api_.welcomed_again()

        assert comments > 1
        assert (await stream.logged(clocks)).bytes == b"late\n"
        engine.close()
        stream.close()
        await api_.freed()


async def test_a_follower_that_reopens_at_the_last_byte_gets_only_what_follows(world, node, clocks) -> None:  # noqa: F811
    async with reading(world, node) as api_:
        engine = engine_of(api_.run_dir, events=1, log_bytes=0)
        engine.start()
        log(api_.run_dir, 1).write_bytes(b"one\n")
        stream = await Stream.open(api_.port, api_.bearer)
        first = await stream.logged(clocks)
        stream.close()
        await api_.freed()

        stream = await Stream.open(api_.port, api_.bearer, headers=[("Last-Event-ID", first.id)])
        waits = await nothing_comes(stream, clocks)
        with log(api_.run_dir, 1).open("ab") as file:
            file.write(b"two\n")
        second = await next_logged(stream, waits, clocks)

        assert (first.bytes, second.bytes) == (b"one\n", b"two\n")
        engine.close()
        stream.close()
        await api_.freed()


@pytest.mark.parametrize("empty", ["iteration", "epoch"])
async def test_an_empty_last_iteration_or_epoch_is_ended_with_nothing_more(
    world, node, around, clocks, empty: str  # noqa: F811
) -> None:
    async with around() as api_:
        _, assignment = resumed(world)
        await api_.accepted(assignment)
        written_logs(api_, *([b"full\n", b""] if empty == "iteration" else [b"full\n"]), epoch=2, assignment=assignment)
        await ran(api_, assignment, 2)
        epoch = 2
        if empty == "epoch":
            settle(api_, 2, assignment, "failed")
            epoch, assignment = 3, await second_epoch(api_, world, b"", epoch=3)
        settle(api_, epoch, assignment, "failed")
        ending = [("end", {"epoch": epoch, "verdict": "failed"})]

        found = await whole(await Stream.open(api_.port, api_.bearer), clocks)

        assert found.data == logs_of(api_.run_dir) == b"full\n"
        assert cursorless([one for one in found.others if one.name != "source"]) == ending
        assert await reopened(api_, found.messages[-1].id, clocks) == (b"", ending)
        await api_.freed()


async def test_a_failed_legacy_run_resumed_into_an_epoch_that_logged_nothing_yet_waits_there(
    world, node, around, clocks  # noqa: F811
) -> None:
    async with around() as api_:
        ran_as_legacy(node, "a-1")
        _, second = resumed(world)
        await api_.accepted(second)
        stream = await Stream.open(api_.port, api_.bearer)

        waits = await nothing_comes(stream, clocks)
        written_logs(api_, b"recorded\n", epoch=2, assignment=second)
        await ran(api_, second, 2)

        assert (await next_logged(stream, waits, clocks)).bytes == b"recorded\n"
        settle(api_, 2, second, "failed")
        rest = await whole(stream, clocks)
        assert cursorless([one for one in rest.others if one.name != "source"]) == [
            ("end", {"epoch": 2, "verdict": "failed"})
        ]
        await api_.freed()


async def test_a_legacy_run_that_never_started_is_ended_with_nothing(world, node, around, clocks) -> None:  # noqa: F811
    async with around() as api_:
        rewritten(node, "a-1", history=False)

        found = await whole(await Stream.open(api_.port, api_.bearer), clocks)

        assert found.messages == []
        assert cursorless([one for one in found.others if one.name != "source"]) == [
            ("end", {"epoch": 1, "verdict": "aborted"})
        ]
        await api_.freed()


async def test_a_not_recorded_that_arrives_after_a_resume_is_passed_over(
    world, node, around, clocks  # noqa: F811
) -> None:
    async with around() as api_:
        ran_as_legacy(node, "a-1")
        api_.proxy.set_mode("delay", sender=frames.WORKER, match=of_type("error"), seconds=3600)
        api_.proxy.set_mode("delay", sender=frames.WORKER, match=of_type("accepted"), seconds=3600)
        stream = await Stream.open(api_.port, api_.bearer)
        waits = asyncio.ensure_future(stream.message(clocks))
        await wait_for_event_async(lambda: api_.proxy.held() or None, what="the error in transit")
        assert codec.decode(api_.proxy.held()[0].data)["reason"] == "not_recorded"

        _, second = resumed(world)
        await wait_for_event_async(lambda: len(api_.proxy.held()) == 2 or None, what="the acceptance in transit")
        api_.proxy.set_mode("pass", sender=frames.WORKER)
        late, acceptance = api_.proxy.held()
        api_.proxy.release(late)
        api_.proxy.release(acceptance)
        await api_.accepted(second)
        written_logs(api_, b"recorded\n", epoch=2, assignment=second)
        await ran(api_, second, 2)

        assert (await next_logged(stream, waits, clocks)).bytes == b"recorded\n"
        settle(api_, 2, second, "failed")
        rest = await whole(stream, clocks)
        assert cursorless([one for one in rest.others if one.name != "source"]) == [
            ("end", {"epoch": 2, "verdict": "failed"})
        ]
        await api_.freed()


async def test_a_follower_waits_out_an_assignment_held_in_transit_across_a_reconnect(
    world, node, around, clocks  # noqa: F811
) -> None:
    async with around() as api_:
        first = await whole(await Stream.open(api_.port, api_.bearer), clocks)
        assert (first.data, first.ending.data) == (b"", {"epoch": 1, "verdict": "aborted"})

        api_.proxy.set_mode("drop", sender=frames.CONTROLLER, match=of_type("assignment", "resend"))
        _, second = resumed(world)
        stream = await Stream.open(api_.port, api_.bearer)
        waits = await nothing_comes(stream, clocks)
        await api_.cut()
        await api_.welcomed_again()
        assert api_.delivery(second) != "accepted"
        api_.proxy.set_mode("pass", sender=frames.CONTROLLER)
        await api_.cut()
        await api_.welcomed_again()
        await api_.accepted(second)
        written_logs(api_, b"two\n", epoch=2, assignment=second)
        await ran(api_, second, 2)

        assert (await next_logged(stream, waits, clocks)).bytes == b"two\n"
        settle(api_, 2, second, "failed")
        rest = await whole(stream, clocks)
        assert rest.messages == []
        assert cursorless([one for one in rest.others if one.name != "source"]) == [
            ("end", {"epoch": 2, "verdict": "failed"})
        ]
        await api_.freed()


async def test_a_settled_run_whose_worker_lost_its_record_is_one_error(world, node, around, clocks) -> None:  # noqa: F811
    async with around() as api_:
        second = await second_epoch(api_, world, b"one\ntwo\n")
        settle(api_, 2, second, "failed")
        found = await whole(await Stream.open(api_.port, api_.bearer), clocks)
        assert found.data == b"one\ntwo\n"
        api_.lose_record(second)

        assert await reopened(api_, found.messages[-1].id, clocks) == (
            b"", [("error", {"reason": "history_incomplete"})]
        )
        await api_.freed()


async def test_a_link_lost_after_the_final_mark_with_data_buffered_loses_nothing(
    world, node, around, clocks, monkeypatch  # noqa: F811
) -> None:
    taking = asyncio.Event()  # the client has room for more than its first message
    sent: list[bool] = []
    room = streaming._Told._room

    async def held(told) -> None:
        if sent:
            await taking.wait()
        sent.append(True)
        await room(told)

    monkeypatch.setattr(streaming._Told, "_room", held)
    async with around() as api_:
        second = await second_epoch(api_, world, (b"x" * 999 + b"\n") * 100)
        settle(api_, 2, second, "failed")
        stream = await Stream.open(api_.port, api_.bearer)
        first = await stream.logged(clocks)
        [follower] = clocks.followers
        await wait_for_event_async(
            lambda: (follower._call.mark is not None and follower._call.mark["complete"] == 2) or None,
            what="the final mark",
        )
        assert follower._call.data  # and data that the client was not given

        await api_.cut()
        assert not follower._call.data and follower._call.mark is None  # dropped with the link
        taking.set()
        data = first.bytes
        while (offline := await stream.message(clocks)).name == "log":
            data += offline.bytes
        assert len(data) < len(logs_of(api_.run_dir))
        await api_.welcomed_again()
        rest = await whole(stream, clocks)

        assert cursorless([offline]) == [("source", {"state": "offline"})]
        assert data + rest.data == logs_of(api_.run_dir)
        assert cursorless([one for one in rest.others if one.name != "source"]) == [
            ("end", {"epoch": 2, "verdict": "failed"})
        ]
        await api_.freed()


async def test_a_permanent_error_after_the_head_is_met_once(world, node, clocks) -> None:  # noqa: F811
    async with reading(world, node) as api_:
        engine = engine_of(api_.run_dir, events=1, log_bytes=0)
        engine.start()
        log(api_.run_dir, 1).write_bytes(b"one\ntwo\n")
        stream = await Stream.open(api_.port, api_.bearer)
        assert stream.status == 200 and (await stream.logged(clocks)).bytes == b"one\ntwo\n"

        log(api_.run_dir, 1).write_bytes(b"")  # the log shrank
        rest = await whole(stream, clocks)

        assert rest.messages == [] and stream.ended
        assert cursorless(rest.others) == [("error", {"reason": "history_unreadable"})]
        engine.close()
        await api_.freed()
