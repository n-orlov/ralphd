"""`RALPHD_PORT=0` makes the engine API bind an ephemeral port and report it.

The engine binds the socket itself and writes the number to `api.port` in its
run dir, so a caller never probes for a free port (probe-then-bind is a race
every parallel process on the host can win). Two engines and an in-process hub
started together on port 0 each get a port of their own. The file is written
only once the API is listening, so a fixed port the engine cannot bind leaves
no `api.port` behind.
"""

from __future__ import annotations

import os
import select
import socket
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from tests.event_wait import wait_for_event


def test_two_engines_and_a_hub_on_port_zero_read_back_three_distinct_ports(
        tmp_path, live, hub_in_process):
    first = live(run_id="port-zero-a")
    second = live(run_id="port-zero-b")
    hub = hub_in_process(tmp_path / "hub-registry")

    ports = [first.port, second.port, hub.port]

    assert all(isinstance(p, int) and p > 0 for p in ports), ports
    assert len(set(ports)) == 3, f"expected three distinct bound ports: {ports}"
    # The file is the engine's own report, and it names the port serving.
    for run in (first, second):
        assert int((run.run_dir / "api.port").read_text()) == run.port
        run.wait_api()
        with urllib.request.urlopen(
                f"http://127.0.0.1:{run.port}/healthz", timeout=10) as resp:
            assert resp.status == 200
    assert hub.get("/api/runs")[0] == 200


def _start_together(factories, *, timeout: float = 60):
    """Run each zero-argument start call on its own thread, released by one
    barrier, so every engine and hub start (spawn, bind, port report) is in
    flight at the same moment instead of one finishing before the next begins.
    `live(...)` itself waits for the engine's port file, so calling it in a
    loop serialises the very attempts this node exists to overlap."""
    barrier = threading.Barrier(len(factories), timeout=30)

    def go(factory):
        barrier.wait()
        return factory()

    with ThreadPoolExecutor(max_workers=len(factories)) as pool:
        futures = [pool.submit(go, f) for f in factories]
        return [f.result(timeout=timeout) for f in futures]


def _assert_each_serves_its_own_port(engines, hubs):
    ports = [e.port for e in engines] + [h.port for h in hubs]
    assert all(isinstance(p, int) and p > 0 for p in ports), ports
    assert len(set(ports)) == len(ports), f"ports collided: {ports}"
    for engine in engines:
        # The engine's own report names the port it serves on ...
        assert int((engine.run_dir / "api.port").read_text()) == engine.port
        engine.wait_api()
        # ... and a request to that port is answered by that engine's run.
        with urllib.request.urlopen(
                f"http://127.0.0.1:{engine.port}/healthz", timeout=10) as resp:
            assert resp.status == 200
        status, body = engine.api("GET", "/status")
        assert status == 200
        assert engine.run_id in (body.get("runId"), body.get("run_id")), body
    for hub in hubs:
        assert hub.get("/api/runs")[0] == 200


def test_two_engines_and_a_hub_started_at_the_same_moment_on_port_zero(
        tmp_path, live, hub_in_process):
    first, second, hub = _start_together([
        lambda: live(run_id="port-zero-sim-a"),
        lambda: live(run_id="port-zero-sim-b"),
        lambda: hub_in_process(tmp_path / "hub-registry"),
    ])

    _assert_each_serves_its_own_port([first, second], [hub])


def test_four_engines_and_two_hubs_started_at_the_same_moment_on_port_zero(
        tmp_path, live, hub_in_process):
    engines_and_hubs = _start_together(
        [lambda i=i: live(run_id=f"port-zero-many-{i}") for i in range(4)]
        + [lambda i=i: hub_in_process(tmp_path / f"hub-{i}") for i in range(2)])

    _assert_each_serves_its_own_port(engines_and_hubs[:4], engines_and_hubs[4:])


def test_a_fixed_port_held_during_a_simultaneous_start_fails_only_that_engine(
        tmp_path, live, hub_in_process):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as holder:
        holder.bind(("0.0.0.0", 0))
        holder.listen(1)
        held = holder.getsockname()[1]

        free_a, blocked, free_b = _start_together([
            lambda: live(run_id="port-sim-free-a"),
            lambda: live(run_id="port-sim-blocked", port=held),
            lambda: live(run_id="port-sim-free-b"),
        ])
        output = _read_until(blocked.proc, "address already in use", timeout=60)

        assert "address already in use" in output.lower(), output
        assert not (blocked.run_dir / "api.port").exists()
        # The two zero-port engines starting beside it are unaffected, and
        # neither took the held port.
        _assert_each_serves_its_own_port([free_a, free_b], [])
        assert held not in (free_a.port, free_b.port)


def _read_until(proc, needle: str, timeout: float) -> str:
    """Read the engine's merged output until `needle` appears (or it exits)."""
    fd = proc.stdout.fileno()
    seen = b""

    def check():
        nonlocal seen
        if needle.encode() in seen.lower():
            return True
        ready, _, _ = select.select([fd], [], [], 0)
        if not ready:
            return None
        chunk = os.read(fd, 65536)
        if not chunk:
            return False
        seen += chunk
        return True if needle.encode() in seen.lower() else None

    try:
        wait_for_event(check, what=f"engine output {needle!r}", bound=timeout)
    except TimeoutError:
        pass
    return seen.decode(errors="replace")


def test_a_fixed_port_already_held_writes_no_api_port(live):
    # A test-owned listener holds the port on every interface, so the
    # engine's bind of its fixed `RALPHD_PORT` fails with EADDRINUSE.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as holder:
        holder.bind(("0.0.0.0", 0))
        holder.listen(1)
        held = holder.getsockname()[1]

        run = live(run_id="port-held", port=held)
        output = _read_until(run.proc, "address already in use", timeout=60)

        assert "address already in use" in output.lower(), output
        # The bind failed, and `api.port` is written only after a successful
        # startup, so the engine reports no port -- least of all the one
        # another process holds.
        assert not (run.run_dir / "api.port").exists(), (
            (run.run_dir / "api.port").read_text())
