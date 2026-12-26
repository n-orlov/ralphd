"""The witnesses of ``audit_with_write``, ``request_bound_once`` and ``upgrade_needs_drain``: the real
admin interface and the real start, with only its serving replaced."""

from __future__ import annotations

import contextlib
import sqlite3
from contextlib import closing

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.protocol import codec
from ralphd.testing.distfake import nominated
from tests.component.distributed.test_dist_admin import Served, refused, short  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_upgrade_check import STATES, _catalogue

pytestmark = pytest.mark.component


@pytest.fixture
def served(short):
    return Served(short)


@pytest.mark.parametrize("failure", ["a_row_that_cannot_be_written"])
def test_guard_audit_with_write(failure, served):
    with closing(sqlite3.connect(served.path, isolation_level=None)) as other:
        other.execute("CREATE TRIGGER no_row BEFORE INSERT ON audit_log BEGIN SELECT RAISE(ABORT, 'no row'); END")
        with nominated.transition(), contextlib.suppress(AssertionError):  # the failed commit ends the ledger
            served.ask("register", node="node-a", identity="inst-a")
        kept = other.execute("SELECT name FROM nodes").fetchall()
    assert kept == [], "audit: a write whose audit row could not be written took effect"


@pytest.mark.parametrize("reuse", ["another_run"])
def test_guard_request_bound_once(reuse, served):
    assert served.ask("submit", id="r-1", run="run-1", payload={})["ok"]
    with nominated.transition():
        reply = served.ask("submit", id="r-1", run="run-2", payload={})
    assert reply == refused("command_id_reused", 409), (
        "refusal: a bound id used for another request was not refused command_id_reused"
    )


@pytest.mark.parametrize("state", ["queued_run"])
def test_guard_upgrade_needs_drain(state, short):
    path = _catalogue(short, *STATES[state][0])
    config = short / "controller.json"
    config.write_bytes(codec.canonical_dumps({
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": str(path),
        "admin_socket": str(short / "admin.sock"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
        "auth": "none", "node_auth": "none",
    }))
    served: list[str] = []

    async def serve(controller, config, ledger) -> None:
        served.append("controller")

    with nominated.transition():
        code = start.main([str(config)], serve=serve)
    assert (code, served) == (start.EXIT_REFUSED, []), (
        "refusal: an undrained version 1 catalogue was not refused upgrade_needs_drain"
    )
