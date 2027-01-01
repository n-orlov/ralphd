"""The end-to-end scenarios on a single box (PRD H.1): the controller, two nodes' workers and launchers,
their engines and the client are processes of this machine, under ``auth: none`` and ``node_auth: none``
on loopback, and the nodes are known through ``register``.

The scenarios themselves are `ralphd.testing.distfake.scenarios`; this module is their setup.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TypeVar

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec, engine_records
from ralphd.testing.distfake import paced, scenarios
from ralphd.testing.distfake.relay import own_host
from tests.component.distributed.test_dist_client_pull import Tap, environment
from tests.component.distributed.test_dist_stream_viewers import REPOSITORY
from tests.event_wait import scaled, wait_bound, wait_for_event
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

T = TypeVar("T")

CLIENT = [sys.executable, "-m", "ralphd.dist.client"]


def heartbeat() -> dict[str, int]:
    return {"heartbeat_interval": 1, "heartbeat_deadline": int(scaled(15))}


class Followed:
    """A client that goes on, its API behind a tap of its own that sees it answered."""

    def __init__(self, process: subprocess.Popen, tap: Tap, out: Path, err: Path) -> None:
        self.process = process
        self.tap = tap
        self.out = out
        self.err = err

    def output(self) -> bytes:
        return self.out.read_bytes()

    def said(self) -> str:
        return self.err.read_text(errors="replace")

    def code(self) -> int | None:
        return self.process.poll()

    def answered(self) -> bool:
        return any(
            b"/stream" in sent and got.startswith(b"HTTP/1.1 200 ")
            for sent, got in zip(list(self.tap.sent), list(self.tap.got), strict=False)
        )


class Client:
    def __init__(self, box: Box, name: str) -> None:
        self.box = box
        self.scratch = str(box.directory / name)
        os.mkdir(self.scratch)
        self.followed = 0

    def environment(self, port: int) -> dict[str, str]:
        return environment(Path(self.scratch), f"http://{self.box.host}:{port}")

    def run(self, *argv: str, stdin: bytes = b"") -> scenarios.Answer:
        done = subprocess.run(
            [*CLIENT, *argv], cwd=REPOSITORY, env=self.environment(self.box.api), input=stdin,
            capture_output=True, timeout=wait_bound(),
        )
        return scenarios.Answer(done.returncode, done.stdout, done.stderr.decode(errors="replace"))

    @contextlib.contextmanager
    def follow(self, *argv: str) -> Iterator[Followed]:
        self.followed += 1
        out, err = (Path(self.scratch) / f"{stream}-{self.followed}" for stream in ("out", "err"))
        with self.box.tapped() as tap, open(out, "wb") as to_out, open(err, "wb") as to_err:
            env = environment(Path(self.scratch), tap.url)
            process = subprocess.Popen(
                [*CLIENT, *argv], cwd=REPOSITORY, env=env, stdin=subprocess.DEVNULL, stdout=to_out, stderr=to_err
            )
            try:
                yield Followed(process, tap, out, err)
            finally:
                process.kill()
                process.wait(wait_bound())

    def tree(self, directory: str) -> dict[str, bytes]:
        found = Path(directory)
        return {
            path.relative_to(found).as_posix(): path.read_bytes() for path in found.rglob("*") if path.is_file()
        }


class Box:
    """The setup of one machine. Each node has a directory with its state, run root and launcher socket."""

    def __init__(self, directory: Path, loop: asyncio.AbstractEventLoop) -> None:
        self.directory = directory
        self.loop = loop  # of the taps, in a thread of its own
        self.host = own_host()
        self.api = 0
        self.ports = {"listen_port": 0, "api_port": 0}  # once taken, the same at every start
        self.processes: list[subprocess.Popen] = []
        self.workers: dict[str, subprocess.Popen] = {}
        self.starts = 0

    # ---- processes ---------------------------------------------------------------------------------

    def spawn(self, name: str, module: str, *arguments: str) -> subprocess.Popen:
        with open(self.directory / f"{name}.log", "ab") as log:
            process = subprocess.Popen(
                [sys.executable, "-m", module, *arguments], cwd=REPOSITORY, stdin=subprocess.DEVNULL,
                stdout=log, stderr=log,
                preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),  # noqa: PLW1509
            )
        self.processes.append(process)
        return process

    def command(self, module: str, *arguments: str) -> str:
        done = subprocess.run(
            [sys.executable, "-m", module, *arguments], cwd=REPOSITORY, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=wait_bound(),
        )
        assert done.returncode == 0, (module, arguments, done.stdout, done.stderr)
        return done.stdout.strip()

    def write(self, path: Path, config: dict) -> str:
        path.write_bytes(codec.canonical_dumps(config))
        return str(path)

    # ---- the controller ----------------------------------------------------------------------------

    def configure(self) -> str:
        return self.write(self.directory / "controller.json", {
            "listen_host": self.host, "api_host": self.host, **self.ports, **heartbeat(),
            "api_host_names": ["127.0.0.1"],  # as the taps are named
            "catalogue": str(self.directory / "catalogue.db"), **journalled.directories(str(self.directory / "catalogue.db")), "admin_socket": str(self.directory / "admin.sock"),
            "auth": "none", "node_auth": "none", "request_timeout": int(scaled(30)),
        })

    def start_controller(self) -> None:
        name = f"controller-{self.starts}"
        self.starts += 1
        self.controller = self.spawn(name, "ralphd.dist.controller", self.configure())

        def listening() -> list[int] | None:
            said = (self.directory / f"{name}.log").read_text(errors="replace")
            assert self.controller.poll() is None, said
            ports = [
                int(line.rsplit(":", 1)[1]) for line in said.splitlines(keepends=True)
                if line.endswith("\n") and "listening on " in line
            ]
            return ports if len(ports) == 2 else None

        worker_port, self.api = self.until(listening, "the controller to listen")
        self.ports = {"listen_port": worker_port, "api_port": self.api}

    def stop_controller(self) -> None:
        assert self.controller.poll() is None
        self.controller.kill()
        self.controller.wait(wait_bound())

    # ---- the nodes ---------------------------------------------------------------------------------

    def add_node(self, node: str) -> None:
        own = self.directory / node
        own.mkdir(mode=0o700)
        self.write(own / "launcher.json", {
            "socket": str(own / "s"), "run_root": str(own / "runs"), "launch_timeout": 600,
            "engine_command": [sys.executable, "-m", "ralphd.testing.distfake.paced", "1"],
        })
        worker = self.write(own / "worker.json", {
            "node": node, "controller_url": f"ws://{self.host}:{self.ports['listen_port']}",
            "state_dir": str(own / "state"), "run_root": str(own / "runs"), "launcher_socket": str(own / "s"),
            "backoff_base": 1, "backoff_ceiling": 2, "retransmit_interval": 2, **heartbeat(),
        })
        identity = self.command("ralphd.dist.worker", "--init", worker)
        self.command(
            "ralphd.dist.admin", str(self.directory / "admin.sock"), "register",
            json.dumps({"node": node, "identity": identity}),
        )
        self.spawn(f"launcher-{node}", "ralphd.dist.launcher", str(own / "launcher.json"))
        self.until(lambda: (own / "s").exists() or None, "the launcher's socket")
        self.bring_back(node)

    def take_offline(self, node: str) -> None:
        worker = self.workers.pop(node)
        assert worker.poll() is None
        worker.kill()
        worker.wait(wait_bound())

    def bring_back(self, node: str) -> None:
        config = str(self.directory / node / "worker.json")
        self.workers[node] = self.spawn(f"worker-{node}", "ralphd.dist.worker", config)

    def allow(self, node: str, run: str, count: int) -> None:
        paced.allow(self.directory / node / "runs" / run / paced.ALLOWED_FILE, count)

    # ---- the clients -------------------------------------------------------------------------------

    @contextlib.contextmanager
    def tapped(self) -> Iterator[Tap]:
        tap = Tap(lambda: self.api, self.host)
        self.on_loop(tap.__aenter__())
        try:
            yield tap
        finally:
            self.on_loop(tap.__aexit__())

    def on_loop(self, coroutine) -> None:
        asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(wait_bound())

    def until(self, check: Callable[[], T | None], what: str) -> T:
        return wait_for_event(check, what=what)

    # ---- the end -----------------------------------------------------------------------------------

    def close(self) -> None:
        for process in self.processes:
            process.kill()
            process.wait(wait_bound())
        # an engine is nobody's child once its launcher is gone: it is ended by its own identity
        for run_dir in self.directory.glob("*/runs/*"):
            with contextlib.suppress(FileNotFoundError, NotADirectoryError, ProcessLookupError):
                identity = json.loads(Path(engine_records.identity_path(run_dir)).read_bytes())
                engine = identity["pid"], identity["start_time"]
                if engine_records.proc_running(*engine):
                    os.kill(engine[0], signal.SIGKILL)
                    ended = lambda e=engine: not engine_records.proc_running(*e) or None  # noqa: E731
                    wait_for_event(ended, what="an engine to end")


@contextlib.contextmanager
def box() -> Iterator[Box]:
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory(prefix="sb-") as short:  # a socket path is short
            one = Box(Path(short), loop)
            try:
                one.command("ralphd.dist.controller", "--init", one.configure())
                one.start_controller()
                for node in scenarios.NODES:
                    one.add_node(node)
                one.clients = (Client(one, "client-1"), Client(one, "client-2"))
                yield one
            finally:
                one.close()
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(wait_bound())
        loop.close()


@pytest.mark.parametrize("scenario", [
    scenarios.two_nodes, scenarios.aborted_and_resumed, scenarios.a_worker_offline, scenarios.a_controller_restart,
], ids=lambda scenario: scenario.__name__)
def test_a_scenario_on_a_single_box(scenario: Callable[[scenarios.Setup], None]) -> None:
    with box() as one:
        scenario(one)
