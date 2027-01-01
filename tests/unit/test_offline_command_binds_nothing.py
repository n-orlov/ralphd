"""C.1 (PRD P.12): a command for a node that is not connected and welcomed binds nothing.

The admin `command` verb on a catalogue whose run-1 is assigned to node-a, with no link, with a link
not yet welcomed and then with a welcomed one.
"""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import admin_server
from ralphd.dist.controller.controller import Controller, NodeLink
from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.protocol import seam
from ralphd.dist.store import catalogue as store
from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed import journalled

NOTE = {"verb": "command", "id": "c-1", "run": "run-1", "kind": "note", "arguments": {}}
BINDINGS = "SELECT command_id, run_id, epoch, assignment_id, kind, arguments, answer FROM command_bindings"


@pytest.fixture
def served(tmp_path):
    path = tmp_path / "catalogue.db"
    path.touch()
    store.create_catalogue(path, manifests.CATALOGUE).close()
    conn = sqlite3.connect(path, isolation_level=None)
    manifests.seed_catalogue(conn)
    conn.close()
    conn = store.open_connection(path)
    ledger = Ledger(conn, die=pytest.fail, records=journalled.records(path, conn))
    controller = Controller(clock=FakeClock(), node_auth="none")
    yield controller, ledger, admin_server.Admin(controller, ledger, catalogue=str(path))
    conn.close()


async def _asked(controller, admin) -> dict:
    """The reply to the `command` request. A bound one that nothing answers times out on the clock."""
    asked = asyncio.create_task(admin.handle(socket_line.line(NOTE)))
    await asyncio.sleep(0)
    controller.clock.advance(controller.request_timeout)
    return await asked


@pytest.mark.parametrize("link", [None, NodeLink(1, eligible=False, attempt=1)], ids=["no-link", "not-welcomed"])
def test_an_offline_command_binds_nothing_and_contacts_no_worker(served, link) -> None:
    controller, ledger, admin = served
    if link is not None:
        controller.links["inst-a"] = link
    before = ledger.read(lambda view: view.generation)
    seam.reset_hits()

    reply = asyncio.run(_asked(controller, admin))

    assert reply == {"ok": False, "status": 503, "reason": "node_unreachable"}
    assert ledger.read(lambda view: view.rows(BINDINGS)) == []
    # the refusal's own audit row is all it commits
    assert ledger.read(lambda view: view.generation) == before + 1
    assert ledger.read(lambda view: view.rows("SELECT action, request_id, outcome, reason FROM audit_log")) == [
        ("note", "c-1", "refused", "node_unreachable")
    ]
    assert link is None or (link.outbox.empty() and not link.unacked)
    assert seam.hits()["command_refused_offline"] > 0


def test_the_refused_id_binds_once_its_node_is_welcomed(served) -> None:
    controller, ledger, admin = served

    async def refused_then_asked_again() -> dict:
        assert not (await _asked(controller, admin))["ok"]
        controller.links["inst-a"] = NodeLink(1, eligible=True, attempt=1, installation="inst-a", node="node-a")
        return await _asked(controller, admin)

    reply = asyncio.run(refused_then_asked_again())

    assert reply == {"ok": True, "id": "c-1", "state": "pending"}
    assert ledger.read(lambda view: view.rows(BINDINGS)) == [("c-1", "run-1", 1, "a-1", "note", "{}", None)]
