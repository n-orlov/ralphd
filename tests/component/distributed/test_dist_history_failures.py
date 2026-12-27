"""A finite read that fails after its head, over real links (PRD E.5, E.2): the client is dropped without a
clean end, the call is disposed of with the link's credit whole, the link's other traffic goes on, and
what failed works again.

The controller is the real one in the test's process, with its API and its real clock. node-a's worker
and launcher and the fake engine are real processes, and the worker's link runs through the fault proxy.
The worker is the package's own but for two artifact names: the read of ``silent.bin`` never returns
after its first data frame, and no disk budget answers `busy` for it, so the worker sends nothing more
for that call; the second read of ``error.bin`` fails, so the worker answers `error`.

Run as a program, this module is that worker (``worker <dir>``) or the engine, which emits no event past
what the test allows and takes its commands meanwhile (``engine <dir> <launch argument>``).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import math
import os
import random
import signal
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.controller.admin_server import Admin
from ralphd.dist.protocol import codec, engine_records, frames
from ralphd.dist.protocol.clock import SystemClock
from ralphd.dist.worker import history, reading
from ralphd.dist.worker import start as worker_start
from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake.engine import FakeEngine, read_oracle
from ralphd.testing.distfake.proxy import SENDERS, Data, FrameProxy, of_type
from ralphd.testing.distfake.relay import FrameRelay, own_host
from tests.event_wait import scaled, wait_bound, wait_for_event, wait_for_event_async

pytestmark = pytest.mark.component

MODULE = [sys.executable, "-m", "tests.component.distributed.test_dist_history_failures"]
REPOSITORY = Path(__file__).resolve().parents[3]

NODE = "node-a"
RUN = "run-1"
EVENTS = 40
# the engine stays live to the end of a test, and takes its commands
SCRIPT = {"events": EVENTS, "hold_at": EVENTS, "hold_timeout": 600}
ALLOWED = "allowed"  # how far the engine may emit
NOTE = '{"arguments":{}}'
# the call limit, and both ends' heartbeat deadline: seconds
LIMIT = math.ceil(scaled(8))
SILENT = "silent.bin"
ERRING = "error.bin"
MEDIUM = 200 * 1024  # several data frames
# more than the socket buffers of both ends take, so a client that stops reading stops the download
LARGE = 8 * 1024 * 1024


# --- the processes ----------------------------------------------------------------------------------


class Paced(FakeEngine):
    """The fake engine, emitting no event past what the test allows; it takes its commands meanwhile."""

    def __init__(self, directory: str, run_dir: str, **launch: Any) -> None:
        super().__init__(run_dir, **launch)
        self.allowed = os.path.join(directory, ALLOWED)

    def step(self) -> bool:
        try:
            allowed = int(Path(self.allowed).read_text(encoding="ascii"))
        except FileNotFoundError:
            allowed = 0
        if allowed <= self.count < self.script.events and not self.at_barrier:
            return self._take_command()
        return super().step()


def engine_process(directory: str, argument: str) -> int:
    launch = engine_records.read_launch_argument(argument)
    run_dir = launch.pop("run_dir")
    return asyncio.run(Paced(directory, run_dir, clock=SystemClock(), **launch).run())


def worker_process(directory: str) -> int:
    """``python -m ralphd.dist.worker`` over the two artifacts whose reads go wrong."""
    read, serve = history.Artifact.read, reading.Readers.serve

    def faulted(body: history.Artifact, limit: int) -> bytes:
        name = body.name.rsplit("/", 1)[-1]
        if body.offset and name == SILENT:
            threading.Event().wait()  # as a read of a disk that hangs: its thread stays
        if body.offset and name == ERRING:
            raise OSError("the disk failed")
        return read(body, limit)

    def unbudgeted(readers, call, operation, arguments, budget: int) -> None:
        if arguments.get("name") == SILENT:
            budget = 10**9  # a worker that answers nothing for it, no `busy` either
        serve(readers, call, operation, arguments, budget)

    history.Artifact.read = faulted
    reading.Readers.serve = unbudgeted
    return worker_start.main([os.path.join(directory, "worker.json")])


# --- the client's side ------------------------------------------------------------------------------


class Download:
    """One ``GET`` of an artifact, read as far as the test says."""

    def __init__(self) -> None:
        self.body = b""
        self.status = self.length = 0
        self._reader: asyncio.StreamReader
        self._writer: asyncio.StreamWriter

    @classmethod
    async def open(cls, port: int, name: str) -> Download:
        """Ask for `name`, and read the answer's head."""
        one = cls()
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
        sock.setblocking(False)
        await asyncio.get_running_loop().sock_connect(sock, ("127.0.0.1", port))
        one._reader, one._writer = await asyncio.open_connection(sock=sock)
        one._writer.write(
            f"GET /api/v1/runs/{RUN}/artifacts/{name} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode()
        )
        head = await asyncio.wait_for(one._reader.readuntil(b"\r\n\r\n"), wait_bound())
        status, *lines = head.decode("latin-1").rstrip().split("\r\n")
        headers = {key.lower(): value.strip() for key, _, value in (line.partition(":") for line in lines)}
        one.status, one.length = int(status.split()[1]), int(headers["content-length"])
        return one

    async def some(self) -> Download:
        """Read the first data frame's worth of the body, and no more."""
        self.body += await asyncio.wait_for(
            self._reader.readexactly(frames.MAX_DATA_BYTES - len(self.body)), wait_bound()
        )
        return self

    async def rest(self) -> bytes:
        """All of the body that comes until the connection is over."""
        with contextlib.suppress(ConnectionResetError):
            while more := await asyncio.wait_for(self._reader.read(1 << 20), wait_bound()):
                self.body += more
        self._writer.close()
        return self.body

    def leave(self) -> None:
        self._writer.close()

    async def dropped(self) -> None:
        """Read to the end of a connection that ends without the body being whole."""
        assert self.status == 200 and len(await self.rest()) < self.length


def content(name: str, size: int) -> bytes:
    return random.Random(name).randbytes(size)


# --- the test's side --------------------------------------------------------------------------------


class Stack:
    """The controller, node-a's processes, run-1 with a live engine, and every frame of the link with
    the time the relay had it, on the controller's clock."""

    def __init__(self, directory: Path, controller: Any, ledger: Any, api: int) -> None:
        self.directory = directory
        self.controller = controller
        self.ledger = ledger
        self.api = api
        self.run_dir = directory / "runs" / RUN
        self.proxy = FrameProxy(seed=54)
        self.heard: list[tuple[float, str, dict]] = []  # the frames that are not data
        for sender in SENDERS:
            self.proxy.set_mode("drop", sender=sender, match=partial(self._tap, sender))
        self.worker: subprocess.Popen | None = None
        self.processes: list[subprocess.Popen] = []

    def now(self) -> float:
        """The controller's clock, which its call limit runs on."""
        return self.controller.clock.monotonic()

    def _tap(self, sender: str, data: Data) -> bool:
        if not isinstance(data, bytes):
            self.heard.append((self.now(), sender, codec.decode(data)))
        return False  # nothing is dropped

    def said(self, sender: str, kind: str, since: float = 0.0) -> list[tuple[float, dict]]:
        """`sender`'s frames of this type that the relay had after `since`."""
        return [(at, one) for at, by, one in self.heard if by == sender and one["type"] == kind and at > since]

    # ---- processes ---------------------------------------------------------------------------------

    def spawn(self, name: str, *command: str) -> subprocess.Popen:
        with open(self.directory / f"{name}.log", "ab") as log:
            process = subprocess.Popen(
                command, cwd=REPOSITORY, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),  # noqa: PLW1509
            )
        self.processes.append(process)
        return process

    def start_worker(self) -> None:
        self.worker = self.spawn("worker", *MODULE, "worker", str(self.directory))

    def kill_worker(self) -> None:
        assert self.worker.poll() is None, self.log("worker")
        self.worker.kill()
        self.worker.wait(wait_bound())

    def close(self) -> None:
        for process in self.processes:
            process.kill()
            process.wait(wait_bound())
        # the engine is nobody's child once its launcher is gone: it is ended by its own identity
        with contextlib.suppress(FileNotFoundError, ProcessLookupError):
            identity = json.loads(Path(engine_records.identity_path(self.run_dir)).read_bytes())
            engine = identity["pid"], identity["start_time"]
            if engine_records.proc_running(*engine):
                os.kill(engine[0], signal.SIGKILL)
                wait_for_event(lambda: not engine_records.proc_running(*engine) or None, what="the engine to end")

    def log(self, name: str) -> str:
        return (self.directory / f"{name}.log").read_text(errors="replace")

    # ---- the link ----------------------------------------------------------------------------------

    @property
    def link(self) -> Any:
        return self.controller.links.get(NODE)

    async def welcomed(self, after: Any = None) -> None:
        """Wait for a welcomed link of node-a other than `after`."""
        await wait_for_event_async(
            lambda: (self.link is not None and self.link is not after and self.link.eligible) or None,
            what="the worker to be welcomed",
        )

    async def freed(self, link: Any) -> None:
        """No call of `link` holds a place or a frame, its credit is whole and no client is counted."""
        account = link.credit
        await wait_for_event_async(
            lambda: (not account.taken_places and not self.controller.clients.count) or None,
            what="the calls to be disposed of",
        )
        assert (account.free, len(link.service)) == (account.pool, 0)

    async def admin(self, verb: str, **arguments: Any) -> dict:
        served = Admin(self.controller, self.ledger, catalogue=str(self.directory / "catalogue.db"))
        reply = await served.handle(socket_line.line({"verb": verb, **arguments}))
        assert reply["ok"], reply
        return reply

    # ---- the run -----------------------------------------------------------------------------------

    def allow(self, count: int) -> None:
        temporary = self.directory / f"{ALLOWED}.new"
        temporary.write_text(str(count), encoding="ascii")
        temporary.replace(self.directory / ALLOWED)

    def emitted(self) -> list[tuple]:
        return [
            (one["epoch"], one["seq"], one["content"])
            for one in read_oracle(self.run_dir) if one["record"] == "event"
        ]

    def committed_now(self) -> list[tuple]:
        rows = self.ledger.read(
            lambda view: view.rows("SELECT epoch, seq, content FROM events WHERE run_id = ? ORDER BY seq", (RUN,))
        )
        return [(epoch, seq, codec.decode(kept)) for epoch, seq, kept in rows]

    async def committed(self, count: int) -> float:
        """Wait for position `count`; the catalogue then holds the engine's events 1 to `count`, each
        once. The time they were there."""
        await wait_for_event_async(lambda: len(self.committed_now()) >= count or None, what=f"event {count}")
        at = self.now()
        kept = self.committed_now()
        assert [seq for _, seq, _ in kept] == list(range(1, count + 1))
        assert kept == self.emitted()[:count]
        return at

    async def note(self, ident: str) -> float:
        """A `note` for the run, answered by its engine. The time the answer came."""
        reader, writer = await asyncio.open_connection("127.0.0.1", self.api)
        head = [
            f"POST /api/v1/runs/{RUN}/commands/note HTTP/1.1", "Host: 127.0.0.1", "Connection: close",
            "Content-Type: application/json", f"Idempotency-Key: {ident}", f"Content-Length: {len(NOTE)}",
        ]
        writer.write(("\r\n".join(head) + "\r\n\r\n" + NOTE).encode())
        said = await asyncio.wait_for(reader.read(), wait_bound())
        at = self.now()
        writer.close()
        head, _, body = said.partition(b"\r\n\r\n")
        answered = codec.decode(body)
        said = int(head.split()[1]), answered.get("state"), answered.get("answer")
        assert said == (200, "answered", "ok"), answered
        return at

    async def goes_on(self, failed: float, events: int) -> None:
        """A heartbeat of the worker, the commit of events up to `events` and the answer to a `note`, each
        after the failure and within one deadline of it: the call limit."""
        deadline = failed + LIMIT
        link = self.link
        self.allow(events)
        committed, noted = await asyncio.gather(self.committed(events), self.note(f"note-{events}"))

        def beat() -> float | None:
            return next((at for at, _ in self.said(frames.WORKER, "heartbeat", failed)), None)

        beaten = await wait_for_event_async(beat, what="a heartbeat")
        assert max(beaten, committed, noted) < deadline, (beaten - failed, committed - failed, noted - failed)
        assert self.link is link and link.eligible

    def put(self, name: str, size: int) -> bytes:
        data = content(name, size)
        path = self.run_dir / "artifacts" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return data

    async def whole(self, name: str) -> str:
        """The hash of one download of `name` that ends as it should."""
        download = await Download.open(self.api, name)
        body = await download.rest()
        assert (download.status, len(body)) == (200, download.length), name
        return hashlib.sha256(body).hexdigest()


def scenario(capsys, body: Callable[[Stack], Awaitable[None]]) -> None:
    """Run `body` beside the controller, node-a's processes welcomed and run-1's first three events
    committed."""
    with tempfile.TemporaryDirectory(prefix="hf-") as short:  # a socket path is short
        directory = Path(short)
        identity = worker_start.init_installation(str(directory / "state"), str(directory / "runs"))
        start.init_catalogue(str(directory / "catalogue.db"))
        config = directory / "controller.json"
        config.write_bytes(codec.canonical_dumps({
            "listen_host": own_host(),
            "listen_port": 0,
            "catalogue": str(directory / "catalogue.db"),
            "admin_socket": str(directory / "admin.sock"),
            "heartbeat_interval": 1,
            "heartbeat_deadline": LIMIT,
            "call_limit": LIMIT,
            "auth": "none",
            "node_auth": "none",
            "api_host": "127.0.0.1",
            "api_port": 0,
            # past the test: a client that waits here is not cut for taking nothing
            "download_stall_timeout": math.ceil(scaled(600)),
        }))
        (directory / "launcher.json").write_bytes(codec.canonical_dumps({
            "socket": str(directory / "s"),
            "run_root": str(directory / "runs"),
            "engine_command": [*MODULE, "engine", short],
            "launch_timeout": 600,
        }))
        printed: list[str] = []

        def listening() -> list[int] | None:
            printed.append(capsys.readouterr().out)
            lines = "".join(printed).splitlines()
            return [int(line.rsplit(":", 1)[1]) for line in lines] if len(lines) == 2 else None

        async def serve(controller: Any, loaded: dict, ledger: Any) -> None:
            serving = asyncio.create_task(start.serve_forever(controller, loaded, ledger))
            one: Stack | None = None
            try:
                worker_port, api = await wait_for_event_async(listening, what="the controller to listen")
                one = Stack(directory, controller, ledger, api)
                await one.admin("register", node=NODE, identity=identity)
                async with FrameRelay(one.proxy, f"ws://{own_host()}:{worker_port}", name=NODE) as relay:
                    (directory / "worker.json").write_bytes(codec.canonical_dumps({
                        "node": NODE,
                        "controller_url": relay.url,
                        "state_dir": str(directory / "state"),
                        "run_root": str(directory / "runs"),
                        "launcher_socket": str(directory / "s"),
                        "heartbeat_interval": 1,
                        "heartbeat_deadline": LIMIT,
                        "backoff_base": 1,
                        "backoff_ceiling": 2,
                        "retransmit_interval": 2,
                    }))
                    launcher = str(directory / "launcher.json")
                    one.spawn("launcher", sys.executable, "-m", "ralphd.dist.launcher", launcher)
                    await wait_for_event_async(
                        lambda: (directory / "s").exists() or None, what="the launcher's socket"
                    )
                    one.start_worker()
                    await one.welcomed()
                    await one.admin("submit", run=RUN, payload=SCRIPT, node=NODE)
                    one.allow(3)
                    await one.committed(3)
                    await body(one)
            except OSError as exc:  # `start.main` would take it for a listener's own
                raise AssertionError("the scenario failed") from exc
            finally:
                if one is not None:
                    one.close()
                serving.cancel()
                await asyncio.wait({serving})

        assert start.main([str(config)], serve=serve) == 0


# --- a failure that leaves the worker and its link --------------------------------------------------


def test_a_read_whose_worker_sends_nothing_more_is_dropped_at_the_call_limit(capsys) -> None:
    async def body(one: Stack) -> None:
        one.put(SILENT, MEDIUM)
        kept = one.put("kept", MEDIUM)
        link = one.link
        asked = one.now()
        download = await (await Download.open(one.api, SILENT)).some()
        failed = one.now()  # the worker's read now hangs
        [charge] = link.credit._charges
        assert charge.sent  # its credit is out

        await one.goes_on(failed, 6)
        # all that while the call was on the link, neither given up nor answered by the worker
        assert link.credit.taken_places == 1 and charge.sent
        assert not one.said(frames.CONTROLLER, "cancel") and not one.said(frames.WORKER, "error")

        await download.dropped()
        [(cancelled, _)] = one.said(frames.CONTROLLER, "cancel", asked)
        assert cancelled - asked >= LIMIT  # given up by the call limit, not by a budget of the disk
        await one.freed(link)
        [(_, answer)] = one.said(frames.WORKER, "error", asked)  # its only ending, the cancel's answer
        assert answer["reason"] == "cancelled"
        assert await one.whole("kept") == hashlib.sha256(kept).hexdigest() and one.link is link

    scenario(capsys, body)


def test_a_read_whose_worker_answers_error_drops_the_client(capsys) -> None:
    async def body(one: Stack) -> None:
        one.put(ERRING, MEDIUM)
        kept = one.put("kept", MEDIUM)
        link = one.link
        asked = one.now()
        download = await Download.open(one.api, ERRING)
        await download.dropped()
        failed = one.now()

        [(_, answer)] = one.said(frames.WORKER, "error", asked)
        assert answer["reason"] == "unreadable" and not one.said(frames.CONTROLLER, "cancel")
        await one.freed(link)
        await one.goes_on(failed, 6)
        assert await one.whole("kept") == hashlib.sha256(kept).hexdigest() and one.link is link

    scenario(capsys, body)


def test_a_client_that_leaves_in_a_body_gets_its_call_cancelled(capsys) -> None:
    async def body(one: Stack) -> None:
        one.put("large", LARGE)
        kept = one.put("kept", MEDIUM)
        link = one.link
        download = await (await Download.open(one.api, "large")).some()
        asked = one.now()
        one.proxy.set_mode("delay", sender=frames.WORKER, match=of_type("error"))  # the cancel's answer

        download.leave()
        await wait_for_event_async(lambda: one.proxy.held() or None, what="the worker's answer to the cancel")
        failed = one.now()

        [(_, cancel)], [answer] = one.said(frames.CONTROLLER, "cancel", asked), one.proxy.held()
        assert codec.decode(answer.data)["call"] == cancel["call"]
        assert codec.decode(answer.data)["reason"] == "cancelled"
        await one.goes_on(failed, 6)
        assert link.credit.taken_places == 1  # the place waits for the answer

        one.proxy.release(answer)
        await one.freed(link)
        assert await one.whole("kept") == hashlib.sha256(kept).hexdigest() and one.link is link

    scenario(capsys, body)


# --- a lost link and a killed worker ----------------------------------------------------------------


def test_a_link_cut_after_the_head_drops_the_client_and_the_read_succeeds_again(capsys) -> None:
    async def body(one: Stack) -> None:
        kept = one.put("large", LARGE)
        link = one.link
        download = await (await Download.open(one.api, "large")).some()

        one.proxy.set_mode("cut", name=NODE)
        await download.dropped()
        await one.freed(link)
        one.allow(12)  # written during the outage
        await wait_for_event_async(lambda: len(one.emitted()) == 12 or None, what="the engine to emit 12")
        assert len(one.committed_now()) == 3

        one.proxy.set_mode("pass", name=NODE)
        await one.welcomed(after=link)
        await one.committed(12)
        await one.note("note-after")
        assert await one.whole("large") == hashlib.sha256(kept).hexdigest()
        await one.freed(one.link)

    scenario(capsys, body)


def test_a_worker_killed_during_four_downloads_fails_them_and_serves_them_again(capsys) -> None:
    async def body(one: Stack) -> None:
        names = [f"large-{n}" for n in range(4)]
        hashes = [hashlib.sha256(one.put(name, LARGE)).hexdigest() for name in names]
        link = one.link
        downloads = [await (await Download.open(one.api, name)).some() for name in names]
        assert link.credit.taken_places == 4

        one.kill_worker()
        await asyncio.gather(*(download.dropped() for download in downloads))
        await one.freed(link)
        one.allow(12)  # written while there is no worker
        await wait_for_event_async(lambda: len(one.emitted()) == 12 or None, what="the engine to emit 12")
        assert len(one.committed_now()) == 3

        one.start_worker()
        await one.welcomed(after=link)
        await one.committed(12)
        await one.note("note-after")
        assert await asyncio.gather(*(one.whole(name) for name in names)) == hashes
        await one.freed(one.link)

    scenario(capsys, body)


# --- run as a program -------------------------------------------------------------------------------


def main(argv: list[str]) -> int:
    role, arguments = argv[0], argv[1:]
    return {"worker": worker_process, "engine": engine_process}[role](*arguments)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
