"""`RALPHD_PORT=0` makes the engine API bind an ephemeral port and report it.

The engine binds the socket itself and writes the number to `api.port` in its
run dir, so a caller never probes for a free port (probe-then-bind is a race
every parallel process on the host can win). Two engines and an in-process hub
started together on port 0 each get a port of their own.
"""

from __future__ import annotations

import urllib.request


def test_two_engines_and_a_hub_on_port_zero_read_back_three_distinct_ports(
        tmp_path, live, hub_in_process):
    first = live(run_id="port-zero-a", stub_env={"STUB_TASKS": "1"})
    second = live(run_id="port-zero-b", stub_env={"STUB_TASKS": "1"})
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
