"""A `backup`'s outcome is recorded whatever happens after ``started`` (PRD B.7).

A real controller under `auth` `token`, asked over its socket. This module run as a script is that
controller: it holds the first backup between its ``started`` transition and the copy, commits the
event there (the revocation of the asking token, or the stop), says so by a file, and goes on when the
test has looked.
"""

from __future__ import annotations

import asyncio
import json
import socket
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import admin_server, audit, start, stop_holds, tokens
from ralphd.dist.controller.ledger import Decision
from ralphd.dist.protocol import codec
from ralphd.dist.protocol import line as wire
from tests.component.distributed.test_dist_admin import children, refused, short  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_authority import id_of
from tests.component.distributed.test_dist_closed_socket import (
    catalogue_rows,
    configure,
    over_socket,
)
from tests.component.distributed.test_dist_under_the_stop import assert_starts_again
from tests.event_wait import wait_bound, wait_for_event
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

HELD = [sys.executable, "-m", "tests.component.distributed.test_dist_backup_outcome"]
REPLY_AFTER = {
    "revoked": lambda path: refused("revoked", 401),
    "stopped": lambda path: {"ok": True, "path": path},
}


@pytest.mark.parametrize("event", list(REPLY_AFTER))
def test_the_outcome_of_a_started_backup_is_recorded_after_the_event(short, children, event: str) -> None:  # noqa: F811
    config = configure(short)
    catalogue = str(short / "catalogue.db")
    journalled.init_catalogue(catalogue)
    children(short).kill()  # the first start mints the first admin's token
    made = (short / "secrets" / "first-admin").read_text().strip()
    admin = id_of(made)
    paused, go = short / "paused", short / "go"
    copy = short / "copy.db"
    child = children(short, [*HELD, str(config), str(short), event])

    def journal() -> list[tuple]:
        return catalogue_rows(short, (
            "SELECT principal, outcome, reason FROM audit_log WHERE action = 'backup' ORDER BY number"
        ))

    def binding() -> list[tuple]:
        return catalogue_rows(short, (
            "SELECT principal, state, outcome FROM request_bindings WHERE request_id = 'b-1'"
        ))

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as asking:
        asking.settimeout(wait_bound())
        asking.connect(str(short / "admin.sock"))
        line = wire.encode_line("backup", {"path": str(copy)}, token=made, request_id="b-1")
        asking.sendall(line + b"\n")
        wait_for_event(lambda: paused.exists() or None, what="the backup held after `started`")

        # the event is committed, and the backup has `started` and nothing more
        assert journal() == [(admin, "started", None)]
        assert binding() == [(admin, "pending", None)]
        assert not copy.exists()
        revoked = catalogue_rows(short, "SELECT revoked_at IS NOT NULL FROM api_tokens")
        stops = catalogue_rows(short, "SELECT cause FROM stop")
        assert (revoked, stops) == (([(1,)], []) if event == "revoked" else ([(0,)], [("gen_ahead",)]))

        go.touch()
        with asking.makefile("rb") as replies:
            assert json.loads(replies.readline())  # what it says is not this test's subject

    succeeded = codec.canonical_dumps({"outcome": "succeeded", "reason": None}).decode()
    assert journal() == [(admin, "started", None), (admin, "succeeded", None)]
    assert binding() == [(admin, "final", succeeded)]
    with closing(sqlite3.connect(f"file:{copy}?mode=ro", uri=True)) as made_copy:
        assert made_copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)

    # a retry with the first file gone: were a second one made, it would be there again
    copy.unlink()
    assert over_socket(short, made, "backup", "b-1", path=str(copy)) == REPLY_AFTER[event](str(copy))
    assert not copy.exists()
    retried = (None, "refused", "revoked") if event == "revoked" else (admin, "replayed", None)
    assert journal() == [(admin, "started", None), (admin, "succeeded", None), retried]
    assert binding() == [(admin, "final", succeeded)]

    child.kill()
    assert_starts_again(catalogue, short)


def held_controller(config: str, directory: str, event: str) -> int:
    """A controller that holds its first backup after ``started`` and commits `event` meanwhile."""
    real = admin_server.Admin._copy
    paused, go = Path(directory) / "paused", Path(directory) / "go"

    async def copy(interface, command, path):
        if not paused.exists():
            controller, ledger = interface.controller, interface.ledger
            if event == "revoked":
                [principal] = ledger.read(lambda view: view.one(
                    "SELECT principal FROM request_bindings WHERE request_id = ?", (command,)
                ))
                request = audit.Request(audit.LOCAL, "api", "token_revoke", principal, request_id="revoke-during")
                tokens.revoke(controller, ledger, request)
            else:
                cause = stop_holds.StopCause("gen_ahead", {"seen": 9})
                ledger.transition(lambda view: Decision(stop_holds.stop_writes(view, [cause])))
            paused.touch()
            # in a thread, so that the controller goes on serving while the backup is held
            await asyncio.to_thread(wait_for_event, lambda: go.exists() or None, what="the test's go")
        return await real(interface, command, path)

    admin_server.Admin._copy = copy
    return start.main([config])


if __name__ == "__main__":
    sys.exit(held_controller(*sys.argv[1:]))
