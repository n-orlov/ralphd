"""The stop governs runs, not security (PRD B.7): what still commits under it, and the start over the
catalogue that leaves.

`assert_starts_again` is that check, for every security write done under the stop to use.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.protocol import codec
from tests.component.distributed.test_dist_admin import refused, served, short  # noqa: F401 - fixtures
from tests.component.distributed import journalled

pytestmark = pytest.mark.component


def assert_starts_again(catalogue: str, directory: Path) -> None:
    """An ordinary start over `catalogue`, its consistency check included, comes to serve; only the
    serving is left out. `directory` is a private one with a short path, for the start's config."""
    config = directory / "starts.json"
    config.write_bytes(codec.canonical_dumps({
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": catalogue, **journalled.directories(catalogue),
        "admin_socket": str(directory / "starts.sock"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
        "auth": "none", "node_auth": "none",
    }))
    came_to_serve: list[bool] = []

    async def serve(controller, configured, ledger) -> None:
        came_to_serve.append(True)

    code = start.main([str(config)], serve=serve)
    assert (code, came_to_serve) == (0, [True]), "the controller did not start again on its catalogue"


def test_under_the_stop_the_audit_and_backup_commit_and_nothing_a1_bars(served, short):
    served.register()
    served.assign()
    served.stop()
    state = ("jobs", "runs", "assignments", "nodes", "command_bindings", "verdicts", "queue")
    before = {table: served.rows(f"SELECT * FROM {table}") for table in state}
    [(rows,)] = served.rows("SELECT COUNT(*) FROM audit_log")

    assert served.ask("submit", run="run-2", payload={}, id="s-1") == refused("stopped", 503)
    assert served.ask("resume", run="run-1", payload={}, id="r-1") == refused("stopped", 503)
    assert served.ask("command", run="run-1", kind="note", arguments={}, id="c-1") == refused("stopped", 503)
    assert served.ask("abort", run="run-1", id="a-1") == refused("stopped", 503)
    assert served.ask("register", node="node-b", identity="inst-b", id="n-1") == refused("stopped", 503)
    target = str(short / "copy.db")
    assert served.ask("backup", path=target, id="b-1") == {"ok": True, "path": target}
    assert served.ask("events") == refused("run_required", 400)

    assert {table: served.rows(f"SELECT * FROM {table}") for table in state} == before
    assert served.rows(f"SELECT action, outcome, reason FROM audit_log WHERE number > {rows} ORDER BY number") == [
        *((action, "refused", "stopped") for action in ("submit", "resume", "note", "abort", "register")),
        ("backup", "started", None), ("backup", "succeeded", None), ("events", "refused", "run_required"),
    ]
    assert served.rows("SELECT request_id, state FROM request_bindings WHERE action = 'backup'") == [("b-1", "final")]
    assert_starts_again(served.path, short)
