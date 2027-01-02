"""Ten viewers of a busy run, one of a second run and one that never reads (PRD F.3).

The controller, node-a's worker and launcher and both fake engines are real processes on loopback, and the
worker runs under a limit on its address space. The clock is the real one: the engines emit at the pace the
test allows, which lasts longer than the stall time. The stall time, the engines' pace and the times the
test lets pass take one whole multiplier of the wait scale: a slow agent's worker takes longer from one
look at its engines' events to the next, and the committed position is to advance in each half of a stall.
What holds that position is to be the viewers' doing or nobody's, not the disk's: neither the engines, nor
the worker, nor the catalogue sync what they write. No item kills a machine.

Run as a program, this module is an engine (``engine <dir> <launch argument>``), that worker
(``worker <dir>``) or that controller (``controller <dir>``): the package's own, which also
writes down when a viewer is found stalled, and since when, and, while the test asks for it, the memory
that Python holds. It gives its listeners' connections a small send buffer in the kernel: left to itself,
the kernel takes megabytes of the log for a client that reads nothing, and a controller that bounded nothing
would hold little of its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import math
import os
import re
import resource
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path
from typing import Any

import pytest

from ralphd.dist.protocol import codec, frames
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import config as configuration
from ralphd.dist.controller import start, streaming
from ralphd.dist.protocol import engine_records
from ralphd.dist.protocol.clock import SystemClock
from ralphd.dist.protocol.durable import Filesystem
from ralphd.dist.store import catalogue
from ralphd.dist.worker import start as worker_start
from ralphd.log_merge import OUTPUT_FILENAME
from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake.history import iteration_dir
from ralphd.testing.distfake.paced import Paced
from ralphd.testing.distfake.relay import own_host
from tests.component.distributed.test_dist_history_failures import ALLOWED
from tests.event_wait import scaled, wait_bound, wait_for_event_async, wait_scale
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

PROGRAM = [sys.executable, "-m", "tests.component.distributed.test_dist_stream_viewers"]
REPOSITORY = Path(__file__).resolve().parents[3]

NODE = "node-a"
BUSY, SECOND = "run-1", "run-2"
MiB = 1024 * 1024
WORKER_ADDRESS_SPACE = 256 * MiB
SCALE = math.ceil(wait_scale())  # the one multiplier of the stall time and of what it is compared with
# both runs emit this many events, each with its share of the log
EVENTS = 160
RATE = 10 / SCALE  # events a second in each run, as far as the test lets the engines go
HELD = EVENTS - 10  # no further until the viewer that never reads is dropped: both runs stay live
# nor further past what both runs have committed, so that engines that lagged behind the pace and catch up do
# not run to `HELD` before the stall is over
LEAD = 10
BUSY_LOG = 6 * MiB
SECOND_LOG = 2 * MiB
FAT_LINES = [200, 4000, 20000]  # some longer than one message holds
VIEWERS = 10  # of the busy run
STALL_SECONDS = 5 * SCALE
# what one viewer's buffer holds at most: its share of the link's credit, which is all of the pool but one
# frame for each other place
VIEWER_FRAMES = configuration.LIMITS["link_credit_frames"] - configuration.LIMITS["link_max_calls"] + 1
# and what the controller's memory may grow by for one viewer: that share twice, as the frames and as the
# messages made of them, which holds too what its connection buffers and what the other viewers happen to have
# in flight at a sample. By the drop the busy run has logged more than twice as much.
GROWTH_BOUND = 2 * VIEWER_FRAMES * frames.MAX_DATA_BYTES
SEND_BUFFER = 256 * 1024
TRACE = "trace"
SAID = re.compile(rb"(?:id: (\S+)\n)?event: (\w+)\ndata: (.*)\n\n")


# --- the processes' programs ------------------------------------------------------------------------


class Unsynced(Filesystem):
    def fsync(self, fd: int) -> None:
        pass

    def fsync_dir(self, directory: str) -> None:
        pass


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


def controller_process(directory: str) -> int:
    clock = SystemClock()
    memory = open(os.path.join(directory, "memory"), "a", buffering=1, encoding="ascii")  # noqa: SIM115
    asked = os.path.join(directory, TRACE)  # there while the memory is to be measured
    stalled = streaming._Stall._stalled

    def noted(stall: streaming._Stall) -> None:
        with open(os.path.join(directory, "stalls"), "a", encoding="ascii") as out:
            out.write(json.dumps([stall._since, stall.clock.monotonic()]) + "\n")
        stalled(stall)

    streaming._Stall._stalled = noted
    listen = socket.create_server

    def listening(*arguments: Any, **named: Any) -> socket.socket:
        sock = listen(*arguments, **named)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SEND_BUFFER)  # its connections' too
        return sock

    socket.create_server = listening
    pragmas = catalogue._apply_pragmas

    def unsynced(conn: Any, **named: Any) -> None:
        pragmas(conn, **named)
        conn.execute("PRAGMA synchronous=OFF")

    catalogue._apply_pragmas = unsynced

    async def serve(controller: Any, loaded: dict, ledger: Any) -> None:
        def sample() -> None:
            if not os.path.exists(asked):
                tracemalloc.stop()
            elif tracemalloc.is_tracing():
                memory.write(f"{clock.monotonic()} {tracemalloc.get_traced_memory()[0]}\n")
            else:
                tracemalloc.start()
            clock.call_later(0.05, sample)

        sample()
        await start.serve_forever(controller, loaded, ledger)

    return start.main([os.path.join(directory, "controller.json")], serve=serve)


# --- the processes ----------------------------------------------------------------------------------


def cpu_seconds(pid: int) -> float:
    """The processor time that the live process `pid` has used."""
    fields = Path(f"/proc/{pid}/stat").read_text(encoding="ascii").rpartition(")")[2].split()
    return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")


def address_space_limit(pid: int) -> int:
    """The limit on the address space of the process `pid`, as the system says it."""
    lines = Path(f"/proc/{pid}/limits").read_text(encoding="ascii").splitlines()
    [line] = [one for one in lines if one.startswith("Max address space")]
    return int(line.split()[-3])  # the soft limit


class Processes:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.started: dict[str, subprocess.Popen] = {}
        self.api = 0

    def spawn(self, name: str, *command: str, limit: int | None = None) -> subprocess.Popen:
        def prepare() -> None:
            signal.signal(signal.SIGINT, signal.SIG_DFL)
            if limit is not None:
                resource.setrlimit(resource.RLIMIT_AS, (limit, limit))

        with open(self.directory / f"{name}.log", "ab") as log:
            process = subprocess.Popen(
                command, cwd=REPOSITORY, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                preexec_fn=prepare,  # noqa: PLW1509
            )
        self.started[name] = process
        return process

    def log(self, name: str) -> str:
        return (self.directory / f"{name}.log").read_text(errors="replace")

    def admin(self, verb: str, **arguments: Any) -> None:
        with socket.socket(socket.AF_UNIX) as asking:
            asking.settimeout(wait_bound())
            asking.connect(str(self.directory / "admin.sock"))
            asking.sendall(socket_line.line({"verb": verb, **arguments}) + b"\n")
            reply = codec.decode(asking.makefile("rb").readline())
        assert reply["ok"], reply

    def committed(self, run: str) -> int:
        """The position of `run` in the catalogue: the highest committed event."""
        with contextlib.closing(sqlite3.connect(f"file:{self.directory / 'catalogue.db'}?mode=ro", uri=True)) as db:
            [(position,)] = db.execute("SELECT COALESCE(MAX(seq), 0) FROM events WHERE run_id = ?", (run,))
        return position

    def allow(self, count: int) -> None:
        temporary = self.directory / f"{ALLOWED}.new"
        temporary.write_text(str(count), encoding="ascii")
        temporary.replace(self.directory / ALLOWED)

    def log_of(self, run: str) -> Path:
        return Path(iteration_dir(self.directory / "runs" / run, 1)) / OUTPUT_FILENAME

    def stalls(self) -> list[list[float]]:
        try:
            said = (self.directory / "stalls").read_text(encoding="ascii")
        except FileNotFoundError:
            return []
        return [json.loads(line) for line in said.splitlines(keepends=True) if line.endswith("\n")]

    def memory(self, since: float, until: float) -> int:
        """The most that the controller held between the two times, on the monotonic clock."""
        lines = (self.directory / "memory").read_text(encoding="ascii").splitlines(keepends=True)
        samples = [line.split() for line in lines if line.endswith("\n")]
        return max(int(held) for at, held in samples if since <= float(at) <= until)

    def close(self) -> None:
        for process in self.started.values():
            process.kill()
            process.wait(wait_bound())
        for run in (BUSY, SECOND):  # an engine is nobody's child once its launcher is gone
            with contextlib.suppress(FileNotFoundError, ProcessLookupError):
                identity = json.loads(
                    Path(engine_records.identity_path(self.directory / "runs" / run)).read_bytes()
                )
                if engine_records.proc_running(identity["pid"], identity["start_time"]):
                    os.kill(identity["pid"], signal.SIGKILL)


@contextlib.asynccontextmanager
async def running():
    """The controller, node-a's worker and launcher, and both runs submitted to the node."""
    with tempfile.TemporaryDirectory(prefix="vw-") as short:  # a socket path is short
        directory = Path(short)
        identity = worker_start.init_installation(str(directory / "state"), str(directory / "runs"))
        journalled.init_catalogue(str(directory / "catalogue.db"))
        (directory / "controller.json").write_bytes(codec.canonical_dumps({
            "listen_host": own_host(), "listen_port": 0,
            "catalogue": str(directory / "catalogue.db"), **journalled.directories(str(directory / "catalogue.db")), "admin_socket": str(directory / "admin.sock"),
            "heartbeat_interval": 1, "heartbeat_deadline": int(scaled(15)),
            "auth": "none", "node_auth": "none", "api_host": "127.0.0.1", "api_port": 0,
            "viewer_stall_timeout": STALL_SECONDS,
        }))
        (directory / "launcher.json").write_bytes(codec.canonical_dumps({
            "socket": str(directory / "s"), "run_root": str(directory / "runs"),
            "engine_command": [*PROGRAM, "engine", short], "launch_timeout": 600,
        }))
        processes = Processes(directory)
        try:
            controller = processes.spawn("controller", *PROGRAM, "controller", short)

            def listening() -> list[int] | None:
                assert controller.poll() is None, processes.log("controller")
                said = processes.log("controller").splitlines(keepends=True)
                ports = [int(line.rsplit(":", 1)[1]) for line in said if line.endswith("\n")]
                return ports if len(ports) == 2 else None

            worker_port, processes.api = await wait_for_event_async(listening, what="the controller to listen")
            processes.admin("register", node=NODE, identity=identity)
            (directory / "worker.json").write_bytes(codec.canonical_dumps({
                "node": NODE, "controller_url": f"ws://{own_host()}:{worker_port}",
                "state_dir": str(directory / "state"), "run_root": str(directory / "runs"),
                "launcher_socket": str(directory / "s"),
                "heartbeat_interval": 1, "heartbeat_deadline": int(scaled(15)),
                "backoff_base": 1, "backoff_ceiling": 2, "retransmit_interval": 2,
            }))
            launcher = str(directory / "launcher.json")
            processes.spawn("launcher", sys.executable, "-m", "ralphd.dist.launcher", launcher)
            await wait_for_event_async(lambda: (directory / "s").exists() or None, what="the launcher's socket")
            processes.spawn("worker", *PROGRAM, "worker", short, limit=WORKER_ADDRESS_SPACE)
            processes.allow(3)
            for seed, (run, size) in enumerate(((BUSY, BUSY_LOG), (SECOND, SECOND_LOG))):
                processes.admin("submit", run=run, node=NODE, payload={
                    "events": EVENTS, "log_bytes": size, "line_bytes": FAT_LINES, "seed": seed,
                })
            await wait_for_event_async(
                lambda: (processes.committed(BUSY) >= 3 and processes.committed(SECOND) >= 3) or None,
                what="both runs to begin",
            )
            yield processes
        finally:
            processes.close()


# --- the clients ------------------------------------------------------------------------------------


async def open_stream(port: int, run: str, *, last: str | None = None, rcvbuf: int | None = None):
    """A client of the log stream of `run` that has read the head of its answer."""
    sock = socket.socket()
    if rcvbuf is not None:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
    sock.setblocking(False)
    await asyncio.get_running_loop().sock_connect(sock, ("127.0.0.1", port))
    reader, writer = await asyncio.open_connection(sock=sock)
    named = "" if last is None else f"Last-Event-ID: {last}\r\n"
    writer.write(f"GET /api/v1/runs/{run}/logs/stream HTTP/1.1\r\nHost: 127.0.0.1\r\n{named}\r\n".encode())
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), wait_bound())
    assert head.startswith(b"HTTP/1.1 200 "), head
    return reader, writer


class Received:
    """What a client of a log stream has been told: the log's bytes, hashed and counted, the time each
    part of them came, the last id, and the messages that are not the log's."""

    def __init__(self) -> None:
        self.digest = hashlib.sha256()
        self.size = 0
        self.progress: list[tuple[float, int]] = []
        self.last: str | None = None
        self.others: list[tuple[str, dict]] = []
        self.clock = SystemClock()

    async def read(self, reader: asyncio.StreamReader) -> Received:
        """Take everything up to the connection's end."""
        came = b""
        with contextlib.suppress(ConnectionResetError):
            while more := await asyncio.wait_for(reader.read(1 << 20), wait_bound()):
                came += more
                end = 0
                for found in SAID.finditer(came):
                    end = found.end()
                    data = json.loads(found[3])
                    if found[2] != b"log":
                        self.others.append((found[2].decode(), data))
                        continue
                    text = data["text"].encode()
                    self.digest.update(text)
                    self.size += len(text)
                    self.last = found[1].decode()
                came = came[end:]
                self.progress.append((self.clock.monotonic(), self.size))
        return self

    def at(self, moment: float) -> int:
        """The bytes of the log that had come by `moment`."""
        return max((size for when, size in self.progress if when <= moment), default=0)

    def endings(self) -> list[str]:
        return [name for name, _ in self.others if name != "source"]


def ended_whole(received: Received, path: Path) -> None:
    log = path.read_bytes()
    assert received.endings() == ["end"], received.others
    assert (received.size, received.digest.hexdigest()) == (len(log), hashlib.sha256(log).hexdigest())


# --- the test ---------------------------------------------------------------------------------------


async def ten_viewers(properties: list) -> None:
    clock = SystemClock()
    async with running() as processes:
        worker = processes.started["worker"]
        assert address_space_limit(worker.pid) == WORKER_ADDRESS_SPACE

        viewers: list[Received] = []
        readers: list[asyncio.Task] = []
        writers = []
        for run in [BUSY] * VIEWERS + [SECOND]:
            reader, writer = await open_stream(processes.api, run)
            writers.append(writer)
            viewers.append(Received())
            readers.append(asyncio.create_task(viewers[-1].read(reader)))

        began = clock.monotonic()
        positions: list[tuple[float, int]] = []
        allowed, paced_at = 3.0, began

        def paced(until):
            """A step that lets the engines go on at `RATE`, notes the committed position and asks `until`."""

            def step():
                nonlocal allowed, paced_at
                now = clock.monotonic()
                reached = min(processes.committed(BUSY), processes.committed(SECOND))
                allowed, paced_at = min(allowed + (now - paced_at) * RATE, reached + LEAD, HELD), now
                processes.allow(int(allowed))
                if not positions or now - positions[-1][0] >= 0.2:
                    positions.append((now, processes.committed(BUSY)))
                for task in readers:
                    assert not task.done(), task.result().others
                return until(now)

            return step

        # the baseline: all eleven are being served
        await wait_for_event_async(
            paced(lambda now: (now - began >= SCALE and all(one.size for one in viewers)) or None),
            what="the eleven to be served",
        )
        (processes.directory / TRACE).touch()
        traced = clock.monotonic()
        # a slow machine's engines are behind the pace: the log is waited for, not a time
        await wait_for_event_async(
            paced(lambda now: (now - traced >= 2 * SCALE
                               and processes.log_of(BUSY).stat().st_size >= 2 * GROWTH_BOUND) or None),
            what="a baseline of the memory and a log of twice what a viewer may grow it by",
        )

        # it takes no more than its head: its socket fills, and the controller finds it stalled
        connected = clock.monotonic()
        stalled_reader, stalled_writer = await open_stream(processes.api, BUSY, rcvbuf=64 * 1024)
        writers.append(stalled_writer)
        stalled_reader._transport.pause_reading()
        [[since, dropped]] = await wait_for_event_async(
            paced(lambda now: processes.stalls() or None), what="the viewer that never reads to be dropped"
        )
        (processes.directory / TRACE).unlink()
        written = processes.log_of(BUSY).stat().st_size
        position = processes.committed(BUSY)

        # dropped while the run is live, after the stall time of taking nothing
        assert connected < since and dropped - since >= STALL_SECONDS
        assert position < EVENTS and written < BUSY_LOG

        # during the stall itself the eleven and the committed position keep advancing
        middle = (since + dropped) / 2
        for one in viewers:
            assert one.at(since) < one.at(middle) < one.at(dropped), (since, dropped, one.progress[-5:])
        sampled = [(at, seq) for at, seq in positions if since <= at <= dropped]
        early = [seq for at, seq in sampled if at <= middle]
        late = [seq for at, seq in sampled if at > middle]
        assert early[0] < early[-1] < late[-1] and late[0] < late[-1], sampled

        # its memory is bounded, while much more than the bound was there to be buffered for it
        held_before = processes.memory(connected - 2 * SCALE, connected)  # the baseline, however long the log took
        held_during = processes.memory(connected, dropped)
        growth = held_during - held_before
        assert written >= 2 * GROWTH_BOUND
        assert growth <= GROWTH_BOUND, (growth, held_before, held_during, written)

        # it resumes from its last id to the full sequence, while the run goes on
        stalled = Received()
        stalled_reader._transport.resume_reading()
        await stalled.read(stalled_reader)
        assert stalled.endings() in ([], ["dropped"]), stalled.others
        cut = stalled.size
        assert 0 < cut < written
        log = processes.log_of(BUSY).read_bytes()
        assert stalled.digest.hexdigest() == hashlib.sha256(log[:cut]).hexdigest()
        stalled.others.clear()
        reader, writer = await open_stream(processes.api, BUSY, last=stalled.last)
        writers.append(writer)
        resumed = asyncio.create_task(stalled.read(reader))

        processes.allow(EVENTS)
        await asyncio.wait_for(asyncio.gather(resumed, *readers), wait_bound())
        for one in viewers[:VIEWERS]:
            ended_whole(one, processes.log_of(BUSY))
        ended_whole(viewers[VIEWERS], processes.log_of(SECOND))
        ended_whole(stalled, processes.log_of(BUSY))
        assert processes.log_of(BUSY).stat().st_size == BUSY_LOG
        assert len(processes.stalls()) == 1  # no other viewer was dropped or closed for stalling
        assert worker.poll() is None and address_space_limit(worker.pid) == WORKER_ADDRESS_SPACE

        for writer in writers:
            writer.close()
        properties += [
            (f"{name}_cpu_seconds", f"{cpu_seconds(process.pid):.2f}")
            for name, process in processes.started.items()
        ]
        properties += [("controller_growth_bytes", str(growth)), ("stall_seconds", f"{dropped - since:.2f}")]


def test_the_eleven_that_read_get_every_byte_while_the_one_that_never_reads_is_dropped(request) -> None:
    wall, cpu = time.perf_counter(), time.process_time()
    properties: list[tuple[str, str]] = []
    try:
        asyncio.run(ten_viewers(properties))
    finally:
        properties += [
            ("wall_seconds", f"{time.perf_counter() - wall:.2f}"),
            ("cpu_seconds", f"{time.process_time() - cpu:.2f}"),
        ]
        # not `record_property`, which warns of the report's family at every item
        request.node.user_properties.extend(properties)
        print(*properties)


if __name__ == "__main__":
    role, *arguments = sys.argv[1:]
    sys.exit({"controller": controller_process, "engine": engine_process, "worker": worker_process}[role](*arguments))
