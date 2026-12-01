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
import urllib.request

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
