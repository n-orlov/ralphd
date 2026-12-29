"""D.3: the controller is killed on either side of a write's commit, the write asked on the API or on the
admin socket and retried on either, under ``auth: token``.

The controller is a real process, started for the write under test with the trap of
``test_dist_version2_crashes``: it stops for good before or after the ``COMMIT`` that binds the request
id, and is killed there. No reply reaches the client. An ordinary controller takes the same catalogue and
the client sends the same request again; then another starts over what is left, which runs the
consistency check. `resume` needs the run's node welcomed, so its cases run with a real worker, launcher
and fake engine.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
from collections.abc import AsyncIterator
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec
from ralphd.dist.protocol import line as wire
from ralphd.testing.distfake import children as fake
from tests.component.distributed.test_dist_admin import AFTER_COMMIT
from tests.component.distributed.test_dist_api_ids import (
    API,
    PAIR_IDS,
    PAIRS,
    Asked,
    creation,
    enrolment,
    id_of,
    node_revocation,
    replied,
    resume,
    revocation,
    submit,
    written,
)
from tests.component.distributed.test_dist_loopback import NODE, RUN, Loopback, loopback
from tests.component.distributed.test_dist_resume import FAILS
from tests.component.distributed.test_dist_version2_crashes import (
    BARRIERS,
    BOUND,
    SELF,
    _rows,
    _verdicts,
)
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

ID = "r-1"
LISTENING = "controller: API listening on "


class Tokened:
    """A loopback's controller, restarted under ``auth: token`` with an API listener, and its first
    admin."""

    def __init__(self, one: Loopback) -> None:
        self.one = one
        self.port = 0
        self.bearer = ""

    async def switch(self) -> None:
        one = self.one
        path = one.directory / "controller.json"
        published = one.directory / "first-admin"
        one.configure("controller", **{
            **codec.decode(path.read_bytes()), "auth": "token", "api_host": "127.0.0.1", "api_port": 0,
            "first_admin_file": str(published),
        })
        one.kill("controller")
        await self.start()
        self.bearer = published.read_text().strip()

    async def start(self) -> None:
        """Start the controller and take the port of its API listener."""
        one = self.one
        await one.start_controller()
        log = one.directory / f"controller-{len(one.started) - 1}.log"

        def listening() -> int | None:
            found = [line for line in log.read_text().splitlines() if line.startswith(LISTENING)]
            return int(found[0].rsplit(":", 1)[1]) if found else None

        self.port = await wait_for_event_async(listening, what="the API to listen")

    async def call(self, interface: str, asked: Asked, ident: str) -> dict:
        reader, writer = await written(self.one.admin, self.port, interface, asked, ident, self.bearer)
        try:
            return await replied(interface, reader)
        finally:
            writer.close()

    async def welcomed(self) -> None:
        """Wait until node-a is welcomed, asked on the socket with the admin's token."""

        def eligible() -> bool | None:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(wait_bound())
                client.connect(self.one.admin)
                client.sendall(wire.encode_line("nodes", {}, token=self.bearer) + b"\n")
                with client.makefile("rb") as replies:
                    nodes = json.loads(replies.readline())["items"]
            return any(node["node"] == NODE and node["eligible"] for node in nodes) or None

        await wait_for_event_async(eligible, what="node-a to be welcomed")

    def trapped(self, barrier: str, config: str) -> list[str]:
        """The command line of a controller that stops for good at `barrier` of the binding's commit."""
        return [*SELF, str(self.one.directory), barrier, BOUND, ID, config]

    async def killed_at(self, barrier: str, interface: str, asked: Asked) -> None:
        """Restart the controller trapped, ask `asked` on `interface`, kill it at the barrier and start
        an ordinary one. The client hears nothing."""
        one = self.one
        one.kill("controller")
        os.mkfifo(one.directory / fake.RELEASE_FIFO)
        config = str(one.directory / "controller.json")
        before = one.__dict__.get("command_line")  # a subclass's own, put back once it has started
        one.command_line = lambda role, *options: self.trapped(barrier, config)
        try:
            await self.start()
        finally:
            if before is None:
                del one.command_line
            else:
                one.command_line = before
        if "worker" in one.processes:
            await self.welcomed()
        reader, writer = await written(one.admin, self.port, interface, asked, ID, self.bearer)
        try:
            await wait_for_event_async(
                lambda: (one.directory / fake.REACHED_FILE).exists() or None, what=f"the {barrier} barrier"
            )
            one.kill("controller")
            heard = b""
            with contextlib.suppress(ConnectionResetError):
                heard = await asyncio.wait_for(reader.read(), wait_bound())
            assert heard == b""  # no reply: the client cannot know what became of it
        finally:
            writer.close()

    async def recovered(self) -> None:
        await self.start()
        if "worker" in self.one.processes:
            await self.welcomed()

    async def starts_again(self) -> None:
        self.one.kill("controller")
        await self.start()

    def rows(self) -> list[tuple]:
        return _rows(
            self.one,
            "SELECT interface, principal, action, outcome, reason FROM audit_log"
            f" WHERE request_id = '{ID}' ORDER BY number",
        )

    def bound(self) -> list[tuple]:
        return _rows(self.one, f"SELECT principal, action, state FROM request_bindings WHERE request_id = '{ID}'")

    def expected_rows(self, barrier: str, first: str, then: str, action: str) -> list[tuple]:
        """The killed attempt has a row only if its commit was made, and then the retry replays it."""
        who = id_of(self.bearer)
        if barrier == AFTER_COMMIT:
            return [(first, who, action, "accepted", None), (then, who, action, "replayed", None)]
        return [(then, who, action, "accepted", None)]


@contextlib.asynccontextmanager
async def tokened(*, worker: bool = False, settled: bool = False) -> AsyncIterator[Tokened]:
    """A loopback under ``auth: token``. With a `worker`, node-a runs the fake engine; `settled` leaves
    `RUN` failed, so that it can be resumed. Without a worker, node-a is registered and no more."""
    async with loopback() as one:
        if worker:
            await one.join()
            await one.linked()
        else:
            await one.ask("register", node=NODE, identity="inst-a")
        if settled:
            assert (await one.ask("submit", id="seed", run=RUN, payload=FAILS, node=NODE))["ok"]
            await _verdicts(one, 1)
        served = Tokened(one)
        await served.switch()
        yield served


@pytest.mark.parametrize(("first", "then"), PAIRS, ids=PAIR_IDS)
@pytest.mark.parametrize("barrier", BARRIERS)
async def test_a_submit_across_a_controller_kill_makes_one_job(barrier: str, first: str, then: str) -> None:
    async with tokened() as served:
        asked, jobs = submit(node=NODE), "SELECT job_id, run_id FROM jobs"

        await served.killed_at(barrier, first, asked)
        kept = _rows(served.one, jobs)
        assert len(kept) == (barrier == AFTER_COMMIT) == len(served.bound())
        await served.recovered()

        reply = await served.call(then, asked, ID)

        [(job, run)] = _rows(served.one, jobs)
        assert reply == {"ok": True, "job": job, "run": run} and kept in ([], [(job, run)])
        assert served.bound() == [(id_of(served.bearer), "submit", "final")]
        assert served.rows() == served.expected_rows(barrier, first, then, "submit")
        await served.starts_again()


@pytest.mark.parametrize(("first", "then"), PAIRS, ids=PAIR_IDS)
@pytest.mark.parametrize("barrier", BARRIERS)
async def test_a_resume_across_a_controller_kill_issues_one_epoch(barrier: str, first: str, then: str) -> None:
    async with tokened(worker=True, settled=True) as served:
        asked, issued = resume(), "SELECT assignment_id, epoch FROM assignments ORDER BY epoch"
        before = _rows(served.one, issued)

        await served.killed_at(barrier, first, asked)
        kept = _rows(served.one, issued)[1:]
        assert len(kept) == (barrier == AFTER_COMMIT) == len(served.bound())
        await served.recovered()

        reply = await served.call(then, asked, ID)

        [assignment] = _rows(served.one, issued)[1:]
        assert reply == {"ok": True, "run": RUN, "assignment": assignment[0], "epoch": 2}
        assert _rows(served.one, issued) == [*before, assignment] and kept in ([], [assignment])
        assert served.bound() == [(id_of(served.bearer), "resume", "final")]
        assert served.rows() == served.expected_rows(barrier, first, then, "resume")
        await _verdicts(served.one, 2)
        assert served.one.starts() == [("start", 1), ("lock", 1), ("start", 2), ("lock", 2)]
        await served.starts_again()


API_ONLY = ("token_create", "token_revoke", "enrolment_token", "node_revoke")
# what each of them leaves: the rows it makes or changes
EFFECT = {
    "token_create": "SELECT token_id FROM api_tokens WHERE name = 'n-new'",
    "token_revoke": "SELECT token_id FROM api_tokens WHERE revoked_at IS NOT NULL",
    "enrolment_token": "SELECT token_id FROM enrolment_tokens",
    "node_revoke": "SELECT name FROM nodes WHERE revoked_generation IS NOT NULL",
}


async def api_write(served: Tokened, action: str) -> tuple[Asked, Any]:
    """A write of `action` and, for a revocation, what it acts on."""
    if action == "token_revoke":
        victim = await served.call(API, creation("n-victim"), "v-1")
        return revocation(victim["id"]), victim["id"]
    return {
        "token_create": (creation(), None),
        "enrolment_token": (enrolment(), None),
        "node_revoke": (node_revocation(), NODE),
    }[action]


@pytest.mark.parametrize("barrier", BARRIERS)
@pytest.mark.parametrize("action", API_ONLY)
async def test_an_api_write_across_a_controller_kill_takes_effect_once(barrier: str, action: str) -> None:
    async with tokened() as served:
        asked, target = await api_write(served, action)

        await served.killed_at(barrier, API, asked)
        kept = _rows(served.one, EFFECT[action])
        assert len(kept) == (barrier == AFTER_COMMIT) == len(served.bound())
        await served.recovered()

        reply = await served.call(API, asked, ID)

        [(made,)] = _rows(served.one, EFFECT[action])
        assert reply["ok"] is True and kept in ([], [(made,)])
        assert (reply["node"] if action == "node_revoke" else reply["id"]) == (target or made)
        # a creation whose commit was made is answered without its secret; one made by the retry has it
        secret = action in ("token_create", "enrolment_token") and barrier != AFTER_COMMIT
        assert ("token" in reply) is secret
        assert served.bound() == [(id_of(served.bearer), action, "final")]
        assert served.rows() == served.expected_rows(barrier, API, API, action)
        await served.starts_again()
