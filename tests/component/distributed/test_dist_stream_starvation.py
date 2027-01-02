"""A slow link with every place but one taken: nothing on it starves (PRD F.3, E.3).

The controller is the real one in the test's process, with its API and its real clock. node-a's worker and
launcher and both fake engines are real processes, and the worker, under a limit on its address space,
reaches the controller through a relay that carries a set number of bytes a second each way. That rate
is the one at which the link's whole credit pool drains in half a heartbeat deadline. The scenario configures
10 places and a pool of 20 frames, about a third of the defaults: the events a second follow from the pool,
and at this size a busy machine carries them, so what is judged is the link and not the machine's CPU. Nine of
the ten places are held by downloads, idle followers, clients that stopped reading and calls whose `cancel` is
not answered yet, while events of 1 KiB and commands flow at half that rate, in each direction. Those that
flowed while the places were being taken are committed, and the commands answered, before the judged time
begins. The clients that stopped reading hold all the credit that is lent, so a download that is read gets
its own frame at a time: a worker has at most 32 events on the way, which reach half the rate only past
little data.

The worker's address space keeps a wide margin under its limit, with every call of the link on it.

Every limit that the scenario compares is a multiple of one whole multiplier of the wait scale.

The oracle J5 of this directory's conftest judges every delivery, those under the load too.

Neither end sends a frame again within a deadline. The link loses nothing, and on one this slow a command's
acknowledgement waits long enough behind the data for the command to cross again, which would take a share
of the link that the pace of the commands does not count.

The events wait for the link and not for the disk: neither the engines, nor the worker, nor the catalogue
sync what they write. No item kills a machine.

Run as a program, this module is the engine (``engine <dir> <launch argument>``), the paced one, or that
worker (``worker <dir>``).
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import os
import resource
import signal
import socket
import sys
import tempfile
from collections.abc import Callable
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.protocol import codec, engine_records, frames
from ralphd.dist.protocol.clock import SystemClock
from ralphd.dist.protocol.durable import Filesystem
from ralphd.dist.store import catalogue
from ralphd.dist.worker import start as worker_start
from ralphd.testing.distfake.paced import Paced
from ralphd.testing.distfake.proxy import FrameProxy
from ralphd.testing.distfake.relay import PacedRelay, own_host
from tests.component.distributed.test_dist_history_failures import ALLOWED, RUN, Download, Stack
from tests.component.distributed.test_dist_history_pilot import Unsynced, memory_of
from tests.component.distributed.test_dist_stream_viewers import (
    NODE,
    SECOND,
    WORKER_ADDRESS_SPACE,
    Received,
    address_space_limit,
    open_stream,
)
from tests.event_wait import wait_for_event_async, wait_scale
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

PROGRAM = [sys.executable, "-m", "tests.component.distributed.test_dist_stream_starvation"]

SCALE = math.ceil(wait_scale())  # the one multiplier of every compared limit
INTERVAL = SCALE  # both ends' heartbeat interval, seconds
# It sets the link's rate, so it is long enough for a busy agent to carry that rate
DEADLINE = 15 * SCALE  # both ends' heartbeat deadline: what everything below is to be within
CALL_LIMIT = 4 * DEADLINE  # past the time for which the calls being cancelled stay unanswered
# Fewer places than a link has by default: two of each kind of call and one more, all but one taken, at a
# load that a busy machine carries. The ratios and the deadlines are what is judged, not the pool's size.
PLACES = 10
POOL = 2 * PLACES  # frames: the least that the configuration allows
POOL_BYTES = POOL * frames.MAX_DATA_BYTES
RATE = POOL_BYTES / (DEADLINE / 2)  # bytes a second each way: the pool drains in half a deadline
HALF = RATE / 2  # what events, commands and their acknowledgements take of it

EVENT_BYTES = 1024
EVENT_FRAME = 1320  # an event's frame, about, its envelope included
COMMAND_BYTES = 16 * 1024  # of each command's argument: its bytes make the pace, and fewer commands cost less CPU
ACKS = 0.16 * HALF  # what the acknowledgements of the events take towards the worker, about
EVENT_RATE = HALF / EVENT_FRAME  # events a second
COMMAND_RATE = (HALF - ACKS) / (COMMAND_BYTES + 500)  # commands a second
SERVICE = frozenset({"open", "grant", "cancel", "head", "data", "end", "error", "mark"})

DOWNLOADS = 2  # that read all the time
STOPPED = 3  # that read their head and no more
FOLLOWERS = 2  # of a run that says nothing further
CANCELLED = 2  # left by their clients, their cancels not yet answered
ARTIFACT = "big.bin"
ARTIFACT_BYTES = 8 * 1024 * 1024  # more than any download gets of it while the test runs
ADDRESS_MARGIN = 64 * 1024 * 1024  # what the worker leaves of its address space, at the least
SEND_BUFFER = 64 * 1024  # of the controller's connections: a client that stops is soon found blocked


def engine_process(directory: str, argument: str) -> int:
    launch = engine_records.read_launch_argument(argument)
    run_dir = launch.pop("run_dir")
    paced = Paced(os.path.join(directory, ALLOWED), run_dir, clock=SystemClock(), fs=Unsynced(), **launch)
    return asyncio.run(paced.run())


def worker_process(directory: str) -> int:
    """``python -m ralphd.dist.worker`` over a disk that is not synced."""
    Filesystem.fsync = Unsynced.fsync
    Filesystem.fsync_dir = Unsynced.fsync_dir
    return worker_start.main([os.path.join(directory, "worker.json")])


class Reader:
    """A download that is read all the time, and when each part of it came."""

    def __init__(self, download: Download, clock: Any) -> None:
        self.download = download
        self.clock = clock
        self.came: list[float] = []
        self.size = 0
        self.task = asyncio.create_task(self._read())

    async def _read(self) -> None:
        while part := await self.download._reader.read(1 << 16):
            self.size += len(part)
            self.came.append(self.clock.monotonic())


def position(one: Stack) -> int:
    """The busy run's committed position."""
    query = "SELECT COALESCE(MAX(seq), 0) FROM events WHERE run_id = ?"
    return one.ledger.read(lambda view: view.one(query, (RUN,)))[0]


class Flow:
    """The events and the commands, each let out at its rate since the flow began or resumed, none while held."""

    def __init__(self, one: Stack, clock: Any) -> None:
        self.one = one
        self.clock = clock
        self.began = clock.monotonic()
        self.first = position(one)
        self.commands: list[asyncio.Task] = []
        self.allowed = self.first  # the events let out
        self.held = False
        self.events_began = self.began
        self.commands_began, self.commands_first = self.began, 0
        self.judged = False  # whether the judged window has begun
        self.samples: list[tuple[float, int, int]] = []  # when, the events let out and those committed

    def step(self) -> None:
        now = self.clock.monotonic()
        allowed = self.allowed if self.held else self.first + int((now - self.events_began) * EVENT_RATE)
        if allowed != self.allowed:  # a write of the file the engine reads, so only when it says more
            self.one.allow(allowed)
            self.allowed = allowed
        due = 0 if self.held else (now - self.commands_began) * COMMAND_RATE
        while len(self.commands) - self.commands_first < due:
            self.commands.append(asyncio.create_task(command(
                self.one.api, "release", f"release-{len(self.commands)}", "x" * COMMAND_BYTES,
                ask_again=not self.judged,
            )))
        if not self.samples or now - self.samples[-1][0] >= 0.25:
            self.samples.append((now, allowed, position(self.one)))

    def resume(self) -> None:
        self.held, self.first, self.events_began = False, self.allowed, self.clock.monotonic()
        # neither pace makes up for the time before: what fell due then is not let out into the judged window
        self.commands_began, self.commands_first = self.events_began, len(self.commands)
        self.judged = True

    def answered(self) -> bool:
        """Whether every command sent has its answer. One that failed raises, and is never taken for answered."""
        return all(sent.done() and sent.result() is None for sent in self.commands)

    async def until(self, there: Callable[[float], Any], what: str) -> Any:
        """Let the flow run until `there` of the time gives something."""

        def step() -> Any:
            self.step()
            return there(self.clock.monotonic())

        return await wait_for_event_async(step, what=what)


async def request(port: int, method: str, path: str, headers: list[str], body: bytes = b"") -> tuple[int, Any]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    head = [f"{method} /api/v1{path} HTTP/1.1", "Host: 127.0.0.1", "Connection: close", *headers]
    writer.write(("\r\n".join(head) + "\r\n\r\n").encode() + body)
    said = await reader.read()
    writer.close()
    head_said, _, body_said = said.partition(b"\r\n\r\n")
    return int(head_said.split()[1]), codec.decode(body_said)


async def command(port: int, kind: str, ident: str, fill: str = "", *, ask_again: bool = False) -> None:
    """One command for the busy run, answered by its engine.

    The controller says ``202`` when no answer has come within its request timeout, as after a pause of this
    process while the command was out. With `ask_again`, for those sent before the judged window, the same
    request is then made again, which sends nothing on the link, until the answer is there."""
    body = codec.canonical_dumps({"arguments": {"fill": fill} if fill else {}})
    while True:
        status, said = await request(port, "POST", f"/runs/{RUN}/commands/{kind}", [
            "Content-Type: application/json", f"Idempotency-Key: {ident}", f"Content-Length: {len(body)}",
        ], body)
        if status != 202 or not ask_again:
            break
    assert (status, said.get("state"), said.get("answer")) == (200, "answered", "ok"), said


def gaps(times: list[float], since: float, until: float) -> float:
    """The longest time between `since` and `until` without one of `times`."""
    within = [since, *(at for at in times if since < at < until), until]
    return max(later - earlier for earlier, later in pairwise(within))


async def starved(one: Stack, relay: PacedRelay, properties: list, judging: Any) -> None:
    clock = one.controller.clock
    link = one.link
    account = link.credit
    streams: list[Any] = []
    downloads: list[Download] = []
    readers: list[Reader] = []

    def charges() -> list[Any]:
        return list(account._charges)

    async def follower() -> None:
        reader, writer = await open_stream(one.api, SECOND)
        streams.append(writer)
        streams.append(asyncio.create_task(Received().read(reader)))

    try:
        one.put(ARTIFACT, ARTIFACT_BYTES)
        # the places that move nothing are taken first, while the link is fast
        for _ in range(STOPPED):
            download = await Download.open(one.api, ARTIFACT)
            download._writer.transport.pause_reading()
            downloads.append(download)
        await wait_for_event_async(
            lambda: (sum(not charge.taking for charge in charges()) == STOPPED) or None,
            what="the clients that stopped reading to block their downloads",
        )
        for _ in range(FOLLOWERS):
            await follower()
        assert account.taken_places == FOLLOWERS + STOPPED

        judged = judging.judged
        relay.rate = RATE
        flow = Flow(one, clock)
        for _ in range(DOWNLOADS):
            download = await Download.open(one.api, ARTIFACT)
            downloads.append(download)
            readers.append(Reader(download, clock))
        # the answers to the cancels of these are kept from the controller, as a longer queue would keep them
        relay.park = lambda frame: frame["type"] == "error" and frame.get("reason") == "cancelled"
        left = []
        for _ in range(CANCELLED):
            left.append(await Download.open(one.api, ARTIFACT))
        downloads += left
        for download in left:
            download.leave()
        await flow.until(
            lambda now: (len(relay.parked) == CANCELLED and all(reader.size for reader in readers)) or None,
            "the cancels to be answered and every download to begin",
        )
        relay.park = None  # those are kept; the answers from here on come
        await flow.until(lambda now: now - flow.began >= DEADLINE / 4 or None, "the link to fill")
        # what waited while the places were taken would count in the window as well
        flow.held = True
        await flow.until(lambda now: position(one) >= flow.allowed or None, "the events to catch up")
        await flow.until(lambda now: flow.answered() or None, "the commands sent to be answered")
        flow.resume()

        def taken() -> None:
            assert account.taken_places == PLACES - 1
            assert sum(charge.cancelled for charge in charges()) == CANCELLED
            assert sum(not charge.taking for charge in charges()) >= STOPPED
            assert sum(charge.lent for charge in charges() if not charge.taking) == account.pool - account.places

        # ---- in that state ---------------------------------------------------------------------------
        taken()
        since = clock.monotonic()
        carried = len(relay.carried)
        began = flow.allowed, position(one)

        async def timed(body: Any) -> tuple[float, Any]:
            asked = clock.monotonic()
            answer = await body
            return clock.monotonic() - asked, answer

        noted = asyncio.create_task(timed(command(one.api, "note", "the-note")))
        read = asyncio.create_task(timed(request(one.api, "GET", f"/runs/{SECOND}/status", [])))
        await flow.until(lambda now: (noted.done() and read.done()) or None, "the note and the small read")
        noted_after, _ = noted.result()
        read_after, (status, said) = read.result()
        assert noted_after < DEADLINE, noted_after
        assert status == 200 and said["state"] == "running", (status, said)
        assert read_after < DEADLINE, read_after

        # with every place taken the same read is refused
        await follower()
        assert account.taken_places == PLACES
        status, said = await request(one.api, "GET", f"/runs/{SECOND}/status", [])
        assert (status, said["reason"]) == (503, "busy"), said
        streams.pop().cancel()
        streams.pop().close()
        await flow.until(lambda now: account.taken_places == PLACES - 1 or None, "the last place to be free")

        await flow.until(lambda now: now - since >= 1.25 * DEADLINE or None, "a deadline and a quarter")
        until = clock.monotonic()
        taken()
        # said before the rates are judged: whether the events were let out and did not commit
        properties.append(("events_let_out_and_committed", f"{flow.allowed - began[0]} {position(one) - began[1]}"))

        # no heartbeat deadline is missed, in either direction: the one link, and no silence as long
        assert relay.accepted == 1 and one.link is link and link.eligible
        window = relay.carried[carried:]
        # said first: whether the link kept its rate, when the events took too little of it
        full = sum(frame.size for frame in window if frame.sender == frames.WORKER) / (until - since)
        properties.append(("worker_way_of_rate", f"{full / RATE:.2f}"))
        for sender in (frames.WORKER, frames.CONTROLLER):
            mine = [frame for frame in window if frame.sender == sender]
            assert gaps([frame.at for frame in mine], since, until) < DEADLINE
            assert any(frame.kind == "heartbeat" for frame in mine), sender
            # events, commands and their acknowledgements took half the link's pace
            own = sum(frame.size for frame in mine if frame.kind not in SERVICE) / (until - since)
            properties.append((f"{sender}_events_and_commands_of_rate", f"{own / RATE:.2f}"))
            assert 0.4 * RATE < own < 0.6 * RATE, (sender, own / RATE)
        commands = sum(frame.kind == "command" for frame in relay.carried)
        properties.append(("command_frames_of_commands", f"{commands} {len(flow.commands) + 1}"))  # and the note
        # and the worker's way was full: the downloads took what was left
        assert full > 0.8 * RATE, full / RATE
        events = [frame.size for frame in window if frame.kind == "events"]
        assert events and min(events) > EVENT_BYTES

        # the events commit: each within one deadline of being let out
        for at, allowed, _ in flow.samples:
            if since <= at <= until - DEADLINE:
                assert max(done for then, _, done in flow.samples if then <= at + DEADLINE) >= allowed
        # every reading client advances within each deadline
        slowest = max(gaps(reader.came, since, until) for reader in readers)
        assert slowest < DEADLINE, slowest
        assert all(reader.size < ARTIFACT_BYTES / 2 and not reader.task.done() for reader in readers)
        properties += [
            ("note_seconds", f"{noted_after:.2f}"), ("small_read_seconds", f"{read_after:.2f}"),
            ("reader_longest_gap_seconds", f"{slowest:.2f}"),
        ]
        worker = one.worker
        assert worker.poll() is None and address_space_limit(worker.pid) == WORKER_ADDRESS_SPACE
        peak = memory_of(worker.pid, "VmPeak")
        properties.append(("worker_peak_address_bytes", str(peak)))
        assert peak < WORKER_ADDRESS_SPACE - ADDRESS_MARGIN, peak

        # what was let out arrives whole once the link is let go
        relay.release()
        relay.rate = None
        assert flow.commands
        await asyncio.gather(*flow.commands)
        await one.committed(flow.allowed)
        # and the oracle judged each of those deliveries
        judged = judging.judged - judged
        properties.append(("deliveries_judged_under_load", str(judged)))
        assert judged > len(events) and not judging.found, (judged, judging.found)
    finally:
        relay.rate = None
        relay.release()
        for reader in readers:
            reader.task.cancel()
        for download in downloads:
            download.leave()
        for stream in streams:
            stream.cancel() if isinstance(stream, asyncio.Task) else stream.close()


def scenario(capsys, directory: Path, properties: list, judging: Any) -> None:
    identity = worker_start.init_installation(str(directory / "state"), str(directory / "runs"))
    journalled.init_catalogue(str(directory / "catalogue.db"))
    config = directory / "controller.json"
    config.write_bytes(codec.canonical_dumps({
        "listen_host": own_host(), "listen_port": 0,
        "catalogue": str(directory / "catalogue.db"), **journalled.directories(str(directory / "catalogue.db")), "admin_socket": str(directory / "admin.sock"),
        "heartbeat_interval": INTERVAL, "heartbeat_deadline": DEADLINE, "call_limit": CALL_LIMIT,
        "link_max_calls": PLACES, "link_credit_frames": POOL,
        "auth": "none", "node_auth": "none", "api_host": "127.0.0.1", "api_port": 0,
        # past the test: a client that stops reading keeps its place
        "download_stall_timeout": 100 * DEADLINE, "viewer_stall_timeout": 100 * DEADLINE,
    }))
    (directory / "launcher.json").write_bytes(codec.canonical_dumps({
        "socket": str(directory / "s"), "run_root": str(directory / "runs"),
        "engine_command": [*PROGRAM, "engine", str(directory)], "launch_timeout": 600,
    }))
    printed: list[str] = []

    def listening() -> list[int] | None:
        printed.append(capsys.readouterr().out)
        lines = "".join(printed).splitlines()
        return [int(line.rsplit(":", 1)[1]) for line in lines] if len(lines) == 2 else None

    async def serve(controller: Any, loaded: dict, ledger: Any) -> None:
        controller.retransmit_interval = DEADLINE  # as the worker's: its configuration has no key for this
        serving = asyncio.create_task(start.serve_forever(controller, loaded, ledger))
        one: Stack | None = None
        try:
            worker_port, api = await wait_for_event_async(listening, what="the controller to listen")
            one = Stack(directory, controller, ledger, api)
            one.proxy = FrameProxy(seed=61)  # one that reads no frame: the relay keeps what it carried
            await one.admin("register", node=NODE, identity=identity)
            target = f"ws://{own_host()}:{worker_port}"
            async with PacedRelay(one.proxy, target, name=NODE, clock=SystemClock()) as relay:
                (directory / "worker.json").write_bytes(codec.canonical_dumps({
                    "node": NODE, "controller_url": relay.url,
                    "state_dir": str(directory / "state"), "run_root": str(directory / "runs"),
                    "launcher_socket": str(directory / "s"),
                    "heartbeat_interval": INTERVAL, "heartbeat_deadline": DEADLINE,
                    "backoff_base": 1, "backoff_ceiling": 2, "retransmit_interval": DEADLINE,
                }))
                one.spawn("launcher", sys.executable, "-m", "ralphd.dist.launcher", str(directory / "launcher.json"))
                await wait_for_event_async(lambda: (directory / "s").exists() or None, what="the launcher's socket")
                one.worker = one.spawn("worker", *PROGRAM, "worker", str(directory))
                resource.prlimit(one.worker.pid, resource.RLIMIT_AS, (WORKER_ADDRESS_SPACE, WORKER_ADDRESS_SPACE))
                await one.welcomed()
                await one.admin("submit", run=RUN, node=NODE, payload={"events": 100_000, "event_bytes": EVENT_BYTES})
                await one.admin("submit", run=SECOND, node=NODE, payload={"events": 2, "hold_at": 1, "hold_timeout": 600})
                one.allow(3)
                await wait_for_event_async(
                    lambda: len(one.committed_now()) >= 3 or None, what="the busy run to begin"
                )
                await wait_for_event_async(
                    lambda: (directory / "runs" / SECOND / "status.json").exists() or None, what="the other run"
                )
                await starved(one, relay, properties, judging)
        except OSError as exc:  # `start.main` would take it for a listener's own
            raise AssertionError("the scenario failed") from exc
        finally:
            if one is not None:
                one.close()
            end_engine(directory / "runs" / SECOND)
            serving.cancel()
            await asyncio.wait({serving})

    assert start.main([str(config)], serve=serve) == 0


def end_engine(run_dir: Path) -> None:
    """End the engine of the run in `run_dir`, by its own identity: it is nobody's child."""
    with contextlib.suppress(FileNotFoundError, ProcessLookupError):
        identity = codec.decode(Path(engine_records.identity_path(run_dir)).read_bytes())
        if engine_records.proc_running(identity["pid"], identity["start_time"]):
            os.kill(identity["pid"], signal.SIGKILL)


def test_nothing_starves_on_a_slow_link_with_all_places_but_one_taken(
    capsys, monkeypatch, request: pytest.FixtureRequest, judging
) -> None:
    listen = socket.create_server

    def listening(*arguments: Any, **named: Any) -> socket.socket:
        sock = listen(*arguments, **named)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SEND_BUFFER)  # its connections' too
        return sock

    pragmas = catalogue._apply_pragmas

    def unsynced(conn: Any, **named: Any) -> None:
        pragmas(conn, **named)
        conn.execute("PRAGMA synchronous=OFF")

    monkeypatch.setattr(socket, "create_server", listening)
    monkeypatch.setattr(catalogue, "_apply_pragmas", unsynced)
    judging.keeping = True
    properties: list[tuple[str, str]] = [("scale", str(SCALE))]
    try:
        with tempfile.TemporaryDirectory(prefix="sv-") as short:  # a socket path is short
            scenario(capsys, Path(short), properties, judging)
    finally:
        request.node.user_properties.extend(properties)
        print(*properties)


if __name__ == "__main__":
    role, *arguments = sys.argv[1:]
    sys.exit({"engine": engine_process, "worker": worker_process}[role](*arguments))
