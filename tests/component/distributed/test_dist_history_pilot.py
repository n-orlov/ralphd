"""A finished run of 200 MB read whole and in parts: the history pilot (PRD F.3).

The controller, node-a's worker and launcher and both fake engines are real processes on loopback, and the
worker runs under a limit on its address space. The run is made once for the module: 2,000 iterations with
200 MB of logs between them and an artifact of 100 MB, beside a second, small run. Every item reads the
two processes' memory when its reads are done, so it holds whatever items ran before it.

What was written for the run is flushed to the disk before the first item. The controller syncs each
commit, and on a slow disk a commit made while those 300 MB are written back waits for them, longer than
the heartbeat deadline: the link is lost in the middle of an item's read.

Run as a program, this module is the engine (``engine <launch argument>``): the package's own, whose files
are not synced one by one, so that 2,000 iterations are written in seconds. No item kills a machine.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import http.client
import json
import math
import os
import sqlite3
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from ralphd.dist.protocol import codec
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.protocol import engine_records
from ralphd.dist.protocol.clock import SystemClock
from ralphd.dist.worker import start as worker_start
from ralphd.log_merge import OUTPUT_FILENAME
from ralphd.testing.distfake.engine import FakeEngine
from ralphd.testing.distfake.history import ARTIFACTS_DIR, iteration_dir
from ralphd.testing.distfake.relay import own_host
from tests.component.distributed.test_dist_stream_viewers import (
    NODE,
    WORKER_ADDRESS_SPACE,
    Processes,
    Unsynced,
    address_space_limit,
    cpu_seconds,
)
from tests.event_wait import scaled, wait_bound, wait_for_event
from tests.component.distributed import journalled, stores_agree

pytestmark = pytest.mark.component

PROGRAM = [sys.executable, "-m", "tests.component.distributed.test_dist_history_pilot"]

BIG, OTHER = "run-1", "run-2"
MiB = 1024 * 1024
ITERATIONS = 2000
LOG_BYTES = math.ceil(200 * MiB / ITERATIONS)  # of each iteration
TOTAL = ITERATIONS * LOG_BYTES
ARTIFACT = "big.bin"
ARTIFACT_BYTES = 100 * MiB
CONTROLLER_GROWTH = 64 * MiB
DEADLINE = math.ceil(scaled(8))  # both ends' heartbeat deadline and the call limit, seconds


def engine_process(argument: str) -> int:
    launch = engine_records.read_launch_argument(argument)
    run_dir = launch.pop("run_dir")
    return asyncio.run(FakeEngine(run_dir, clock=SystemClock(), fs=Unsynced(), **launch).run())


# --- the run, made once ------------------------------------------------------------------------------


class Pilot(NamedTuple):
    processes: Processes
    ends: list[int]  # where each iteration's log ends in the stream
    log_hash: str
    artifact_hash: str
    baseline: int  # the controller's resident memory before the first read of the big run
    made: float  # seconds it took to make all this

    def log_bytes(self, start_at: int, end: int) -> bytes:
        """The bytes of the stream from `start_at` to `end`, from the run directory."""
        said = b""
        number = start_at // LOG_BYTES + 1
        while (base := (number - 1) * LOG_BYTES) < end:
            data = log_path(self.processes, number).read_bytes()
            said += data[max(0, start_at - base) : end - base]
            number += 1
        return said


def log_path(processes: Processes, number: int) -> Path:
    return Path(iteration_dir(processes.directory / "runs" / BIG, number)) / OUTPUT_FILENAME


def memory_of(pid: int, name: str) -> int:
    """The number of bytes that the system says of the live process `pid` as `name`."""
    lines = Path(f"/proc/{pid}/status").read_text(encoding="ascii").splitlines()
    [line] = [one for one in lines if one.startswith(f"{name}:")]
    value, unit = line.split()[1:]
    assert unit == "kB", line
    return int(value) * 1024


def settled(processes: Processes) -> int:
    with contextlib.closing(sqlite3.connect(f"file:{processes.directory / 'catalogue.db'}?mode=ro", uri=True)) as db:
        [(count,)] = db.execute("SELECT COUNT(*) FROM verdicts WHERE outcome = 'succeeded'")
    return count


@pytest.fixture(scope="module")
def pilot() -> Iterator[Pilot]:
    began = time.perf_counter()
    # a socket path is short; the directory is judged as it is removed
    with stores_agree.over_a_module(), tempfile.TemporaryDirectory(prefix="hp-") as short:
        directory = Path(short)
        identity = worker_start.init_installation(str(directory / "state"), str(directory / "runs"))
        journalled.init_catalogue(str(directory / "catalogue.db"))
        (directory / "controller.json").write_bytes(codec.canonical_dumps({
            "listen_host": own_host(), "listen_port": 0,
            "catalogue": str(directory / "catalogue.db"), **journalled.directories(str(directory / "catalogue.db")), "admin_socket": str(directory / "admin.sock"),
            "heartbeat_interval": 1, "heartbeat_deadline": DEADLINE, "call_limit": DEADLINE,
            "auth": "none", "node_auth": "none", "api_host": "127.0.0.1", "api_port": 0,
        }))
        (directory / "launcher.json").write_bytes(codec.canonical_dumps({
            "socket": str(directory / "s"), "run_root": str(directory / "runs"),
            "engine_command": [*PROGRAM, "engine"], "launch_timeout": 600,
        }))
        processes = Processes(directory)
        try:
            controller = processes.spawn(
                "controller", sys.executable, "-m", "ralphd.dist.controller", str(directory / "controller.json")
            )

            def listening() -> list[int] | None:
                assert controller.poll() is None, processes.log("controller")
                said = processes.log("controller").splitlines(keepends=True)
                ports = [int(line.rsplit(":", 1)[1]) for line in said if line.endswith("\n")]
                return ports if len(ports) == 2 else None

            worker_port, processes.api = wait_for_event(listening, what="the controller to listen")
            processes.admin("register", node=NODE, identity=identity)
            (directory / "worker.json").write_bytes(codec.canonical_dumps({
                "node": NODE, "controller_url": f"ws://{own_host()}:{worker_port}",
                "state_dir": str(directory / "state"), "run_root": str(directory / "runs"),
                "launcher_socket": str(directory / "s"),
                "heartbeat_interval": 1, "heartbeat_deadline": DEADLINE,
                "backoff_base": 1, "backoff_ceiling": 2, "retransmit_interval": 2,
            }))
            processes.spawn("launcher", sys.executable, "-m", "ralphd.dist.launcher", str(directory / "launcher.json"))
            wait_for_event(lambda: (directory / "s").exists() or None, what="the launcher's socket")
            processes.spawn(
                "worker", sys.executable, "-m", "ralphd.dist.worker", str(directory / "worker.json"),
                limit=WORKER_ADDRESS_SPACE,
            )
            processes.admin("submit", run=BIG, node=NODE, payload={
                "events": 2, "iterations": ITERATIONS, "log_bytes": LOG_BYTES, "line_bytes": [80, 200, 4000],
                "artifacts": {ARTIFACT: ARTIFACT_BYTES},
            })
            processes.admin("submit", run=OTHER, node=NODE, payload={"events": 2})
            wait_for_event(
                lambda: settled(processes) == 2 or None, what="both runs to succeed", bound=scaled(90)
            )

            digest, ends = hashlib.sha256(), []
            for number in range(1, ITERATIONS + 1):
                data = log_path(processes, number).read_bytes()
                digest.update(data)
                ends.append(len(data) + (ends[-1] if ends else 0))
            assert ends == [LOG_BYTES * number for number in range(1, ITERATIONS + 1)]
            artifact = (directory / "runs" / BIG / ARTIFACTS_DIR / ARTIFACT).read_bytes()
            assert len(artifact) == ARTIFACT_BYTES
            artifact_hash = hashlib.sha256(artifact).hexdigest()
            del artifact
            os.sync()  # here and not under an item's read (see above)
            # a flush that took long has cost the link: an answer through the worker says it is there again
            wait_for_event(
                lambda: get(processes, f"/runs/{OTHER}/status")[0] == 200 or None,
                what="the worker to answer after the flush",
            )
            status, _, _ = get(processes, f"/runs/{OTHER}/status")
            assert status == 200
            yield Pilot(
                processes, ends, digest.hexdigest(), artifact_hash,
                memory_of(controller.pid, "VmRSS"), time.perf_counter() - began,
            )
        finally:
            processes.close()


@pytest.fixture(autouse=True)
def measured(request: pytest.FixtureRequest, pilot: Pilot) -> Iterator[list[tuple[str, str]]]:
    """Each item's wall and CPU times, and after it the memory of the worker and of the controller."""
    processes = pilot.processes
    wall, cpu = time.perf_counter(), time.process_time()
    before = {name: cpu_seconds(process.pid) for name, process in processes.started.items()}
    properties: list[tuple[str, str]] = [("made_seconds", f"{pilot.made:.2f}")]
    yield properties
    worker, controller = processes.started["worker"], processes.started["controller"]
    assert worker.poll() is None and controller.poll() is None, (processes.log("worker"), processes.log("controller"))
    properties += [("wall_seconds", f"{time.perf_counter() - wall:.2f}"),
                   ("cpu_seconds", f"{time.process_time() - cpu:.2f}")]
    properties += [(f"{name}_cpu_seconds", f"{cpu_seconds(process.pid) - before[name]:.2f}")
                   for name, process in processes.started.items()]
    address, resident = memory_of(worker.pid, "VmPeak"), memory_of(worker.pid, "VmHWM")
    growth = memory_of(controller.pid, "VmHWM") - pilot.baseline
    properties += [("worker_peak_address_bytes", str(address)), ("worker_peak_resident_bytes", str(resident)),
                   ("controller_growth_bytes", str(growth))]
    # not `record_property`, which warns of the report's family at every item
    request.node.user_properties.extend(properties)
    print(*properties)
    assert address_space_limit(worker.pid) == WORKER_ADDRESS_SPACE
    assert address <= WORKER_ADDRESS_SPACE and resident <= WORKER_ADDRESS_SPACE, (address, resident)
    assert growth < CONTROLLER_GROWTH, (growth, pilot.baseline)


# --- the client --------------------------------------------------------------------------------------


@contextlib.contextmanager
def answer(processes: Processes, path: str, headers: dict[str, str] | None = None):
    connection = http.client.HTTPConnection("127.0.0.1", processes.api, timeout=wait_bound())
    try:
        connection.request("GET", f"/api/v1{path}", headers=headers or {})
        yield connection.getresponse()
    finally:
        connection.close()


def get(processes: Processes, path: str, headers: dict[str, str] | None = None) -> tuple[int, Any, bytes]:
    with answer(processes, path, headers) as response:
        return response.status, response.headers, response.read()


def window(pilot: Pilot, query: str) -> tuple[Any, bytes]:
    status, headers, body = get(pilot.processes, f"/runs/{BIG}/logs?{query}")
    assert status == 200, body
    assert int(headers["x-log-size"]) == TOTAL
    return headers, body


class Download:
    """A whole download in a thread of its own, hashed as it comes. It takes its first part and waits at
    `begun`; then it takes all but the last part and waits for `finish`, so it is under way from the one
    to the other, however fast it is."""

    LAST = MiB

    def __init__(self, processes: Processes, path: str, begun: threading.Barrier, finish: threading.Event) -> None:
        self.size = 0
        self.length: int | None = None
        self.digest = hashlib.sha256()
        self.error: BaseException | None = None
        self.thread = threading.Thread(target=self._run, args=(processes, path, begun, finish), daemon=True)
        self.thread.start()

    def _run(self, processes: Processes, path: str, begun: threading.Barrier, finish: threading.Event) -> None:
        try:
            with answer(processes, path) as response:
                assert response.status == 200, response.read()
                self.length = int(response.headers["content-length"])
                while part := response.read(64 * 1024):
                    self.digest.update(part)
                    first, self.size = not self.size, self.size + len(part)
                    if first:
                        begun.wait(wait_bound())
                    if self.size >= self.length - self.LAST:
                        assert finish.wait(wait_bound())
        except BaseException as error:  # said to the test's thread
            self.error = error
            begun.abort()

    def under_way(self) -> bool:
        assert self.error is None, self.error
        return self.length is None or self.size < self.length - self.LAST


# --- the test ----------------------------------------------------------------------------------------


def test_the_iteration_list_is_walked_in_pages(pilot: Pilot) -> None:
    numbers, query, pages = [], "", 0
    while query is not None:
        status, _, body = get(pilot.processes, f"/runs/{BIG}/iterations{query}")
        assert status == 200, body
        said = json.loads(body)
        assert 0 < len(said["items"]) <= 100
        numbers += [(item["number"], item["epoch"]) for item in said["items"]]
        query = None if said["cursor"] is None else f"?cursor={said['cursor']}"
        pages += 1
    assert numbers == [(number, 1) for number in range(1, ITERATIONS + 1)]
    assert pages == ITERATIONS // 100


def test_a_tail_starts_at_a_line_and_reaches_the_end(pilot: Pilot) -> None:
    wanted = 3 * LOG_BYTES + 12345
    headers, body = window(pilot, f"tail={wanted}")
    start_at = int(headers["x-log-start"])
    assert TOTAL - wanted <= start_at < TOTAL - wanted + 4000 and headers["x-log-eof"] == "1"
    assert pilot.log_bytes(start_at - 1, start_at) == b"\n"  # no line between it and the byte asked for
    assert b"\n" not in pilot.log_bytes(TOTAL - wanted - 1, start_at - 1)
    assert body == pilot.log_bytes(start_at, TOTAL)


def test_a_range_across_iteration_borders(pilot: Pilot) -> None:
    into = 50000
    status, headers, body = get(pilot.processes, f"/runs/{BIG}/logs?iteration=1000&limit={into}")
    assert status == 200 and int(headers["x-log-size"]) == LOG_BYTES, body
    start_at, length = 999 * LOG_BYTES + into, 3 * LOG_BYTES
    headers, body = window(pilot, f"cursor={headers['x-log-next']}&limit={length}")
    assert (int(headers["x-log-start"]), headers["x-log-eof"]) == (start_at, "0")
    assert body == pilot.log_bytes(start_at, start_at + length)
    headers, body = window(pilot, f"cursor={headers['x-log-next']}&limit=1000")
    assert int(headers["x-log-start"]) == start_at + length
    assert body == pilot.log_bytes(start_at + length, start_at + length + 1000)


def test_the_whole_log_is_read_by_its_hash(pilot: Pilot) -> None:
    with answer(pilot.processes, f"/runs/{BIG}/logs?limit={TOTAL}") as response:
        assert response.status == 200, response.read()
        assert (int(response.headers["content-length"]), response.headers["x-log-eof"]) == (TOTAL, "1")
        digest, size = hashlib.sha256(), 0
        while part := response.read(64 * 1024):
            digest.update(part)
            size += len(part)
    assert (size, digest.hexdigest()) == (TOTAL, pilot.log_hash)


def test_the_whole_artifact_and_a_resumed_range_of_it(pilot: Pilot) -> None:
    path = f"/runs/{BIG}/artifacts/{ARTIFACT}"
    status, headers, body = get(pilot.processes, path)
    assert (status, len(body)) == (200, ARTIFACT_BYTES)
    assert hashlib.sha256(body).hexdigest() == pilot.artifact_hash

    # a download that is left part way, and resumed from where it was left
    taken = 37 * MiB + 17
    with answer(pilot.processes, path) as response:
        first, tag = response.read(taken), response.headers["etag"]
    assert len(first) == taken and tag == headers["etag"]
    status, headers, rest = get(pilot.processes, path, {"Range": f"bytes={taken}-", "If-Range": tag})
    assert (status, headers["content-range"]) == (206, f"bytes {taken}-{ARTIFACT_BYTES - 1}/{ARTIFACT_BYTES}")
    assert hashlib.sha256(first + rest).hexdigest() == pilot.artifact_hash


def test_two_whole_downloads_run_while_another_runs_status_answers(pilot: Pilot, measured) -> None:
    begun, finish = threading.Barrier(3), threading.Event()
    downloads = [
        Download(pilot.processes, f"/runs/{BIG}/logs?limit={TOTAL}", begun, finish),
        Download(pilot.processes, f"/runs/{BIG}/artifacts/{ARTIFACT}", begun, finish),
    ]
    clock = SystemClock()
    answers: list[tuple[float, bool]] = []
    try:
        with contextlib.suppress(threading.BrokenBarrierError):  # a download's error is said below
            begun.wait(wait_bound())
        while True:
            running = all(one.under_way() for one in downloads)
            asked = clock.monotonic()
            status, _, body = get(pilot.processes, f"/runs/{OTHER}/status")
            took = clock.monotonic() - asked
            assert status == 200 and json.loads(body)["state"] == "succeeded", body
            # both had more to take when it was asked, and neither can end before `finish`: they ran beside it
            answers.append((took, running))
            if not running:
                break
    finally:
        finish.set()
        for one in downloads:
            one.thread.join(wait_bound())
    assert all(one.error is None and not one.thread.is_alive() for one in downloads), [one.error for one in downloads]
    log, artifact = downloads
    assert (log.size, log.digest.hexdigest()) == (TOTAL, pilot.log_hash)
    assert (artifact.size, artifact.digest.hexdigest()) == (ARTIFACT_BYTES, pilot.artifact_hash)
    beside = [took for took, running in answers if running]
    assert beside and max(took for took, _ in answers) < DEADLINE, answers
    measured += [("statuses_beside_two_downloads", str(len(beside))), ("status_seconds_most", f"{max(beside):.3f}")]


if __name__ == "__main__":
    role, argument = sys.argv[1:]
    sys.exit({"engine": engine_process}[role](argument))
