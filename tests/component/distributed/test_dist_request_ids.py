"""D.3: what a request id answers when its request comes again, over the real admin socket as `local`,
and between two principals at the ledger.

The controller, its ledger, the socket's server and the clients are real; the worker is the links and
frames a test writes (``test_dist_commands_controller.Commanding``), so an answer comes when the test
gives it and a waiting request's timeout when the test moves the clock. Every attempt leaves its own
audit row and an id has one binding, whatever is asked of it again. A controller killed on either side
of a write's commit is in ``test_dist_version2_crashes``, and the differences between two requests of
the command family in ``test_dist_version2_restarts``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist import admin
from ralphd.dist.controller import admin_server, audit, policy
from ralphd.dist.protocol import codec, equality
from ralphd.dist.protocol import line as wire
from ralphd.testing.distfake import line as socket_line
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixture
from tests.component.distributed.test_dist_commands_controller import (
    Commanding,
    answer,
    pending,
    refused,
)
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

ID = "r-1"
FAMILY = ("command", "abort")
VERBS = ("register", "submit", "resume", *FAMILY, "backup")
OTHER = audit.Principal("bootstrap", "bootstrap", "admin")
REUSED = refused("command_id_reused", 409)


class Socketed(Commanding):
    """`Commanding` with its admin interface served on a socket, each attempt on a connection of its
    own."""

    def __init__(self, directory: Path) -> None:
        super().__init__(directory)
        self.directory = directory
        self.socket = str(directory / "s")
        self.clients: list[asyncio.StreamWriter] = []
        # several waits pass in one test, and together they stay short of the first retransmission
        self.controller.request_timeout = self.controller.retransmit_interval / 10

    # ---- the client ----------------------------------------------------------------------------------

    async def send(self, verb: str, ident: str = ID, **arguments) -> asyncio.StreamReader:
        """One attempt written to the socket; where its reply will come."""
        reader, writer = await asyncio.open_unix_connection(self.socket)
        self.clients.append(writer)
        writer.write(socket_line.line({"verb": verb, "id": ident, **arguments}) + b"\n")
        await writer.drain()
        return reader

    async def reply(self, reader: asyncio.StreamReader) -> dict:
        return json.loads(await asyncio.wait_for(reader.readline(), wait_bound()))

    async def call(self, verb: str, ident: str = ID, **arguments) -> dict:
        return await self.reply(await self.send(verb, ident, **arguments))

    async def lost(self, verb: str, ident: str = ID, **arguments) -> None:
        """An attempt whose reply never reaches the client: it goes away once the write has committed."""
        before = len(self.attempts(ident))
        await self.send(verb, ident, **arguments)
        await self.rows_of(ident, before + 1)
        self.clients.pop().close()

    async def rows_of(self, ident: str, count: int) -> None:
        await wait_for_event_async(lambda: len(self.attempts(ident)) >= count or None, what=f"{count} rows")

    async def waiting(self, count: int, ident: str = ID) -> None:
        """`count` requests wait for the command's answer."""
        await wait_for_event_async(
            lambda: len(self.controller.awaited.get(ident, [])) == count or None, what=f"{count} requests waiting"
        )

    def times_out(self) -> None:
        self.controller.clock.advance(self.controller.request_timeout)

    # ---- the worker ----------------------------------------------------------------------------------

    def answers(self, verb: str, ident: str = ID) -> None:
        if verb == "abort":
            self.result(ident, answer="stopped", result=None)
        else:
            self.result(ident)

    # ---- the catalogue -------------------------------------------------------------------------------

    def attempts(self, ident: str = ID) -> list[tuple]:
        """The outcome, reason and state of every audit row of an id, in their order."""
        return self.rows(
            f"SELECT outcome, reason, state FROM audit_log WHERE request_id = '{ident}' ORDER BY number"
        )

    def bindings(self, ident: str = ID) -> tuple[list, list]:
        """The request bindings and the command bindings of an id."""
        return (
            self.rows(f"SELECT principal, action, target, digest FROM request_bindings WHERE request_id = '{ident}'"),
            self.rows(f"SELECT run_id, epoch, assignment_id, kind, arguments FROM command_bindings"
                      f" WHERE command_id = '{ident}'"),
        )

    def one_binding(self, verb: str, ident: str = ID) -> tuple[list, list]:
        requests, commands = self.bindings(ident)
        action = "note" if verb == "command" else verb
        assert [row[:2] for row in requests] == [("local", action)] and len(commands) == (verb in FAMILY)
        return requests, commands

    def effects(self) -> tuple:
        """Everything a write does besides its bindings and rows."""
        return (
            self.rows("SELECT name, installation FROM nodes ORDER BY name"),
            self.rows("SELECT job_id, run_id FROM jobs ORDER BY job_id"),
            self.rows("SELECT assignment_id, run_id, epoch FROM assignments ORDER BY assignment_id"),
            sorted(path.name for path in self.directory.glob("*.copy")),
        )

    # ---- the writes ----------------------------------------------------------------------------------

    def write_of(self, verb: str) -> tuple[dict, dict]:
        """A write of `verb` this catalogue takes, and the same with other content."""
        given = {
            "register": ({"node": "node-c", "identity": "inst-c"}, {"identity": "inst-z"}),
            "submit": ({"run": "run-9", "payload": {}}, {"payload": {"n": 1}}),
            "resume": ({"run": "run-1"}, {"payload": {"n": 1}}),
            "command": ({"run": "run-1", "kind": "note", "arguments": {}}, {"arguments": {"n": 1}}),
            "abort": ({"run": "run-1"}, {"run": "run-2"}),
            "backup": ({"path": str(self.directory / "one.copy")}, {"path": str(self.directory / "two.copy")}),
        }
        request, change = given[verb]
        if verb == "resume" and not self.rows("SELECT 1 FROM verdicts"):
            self.settle(1)
        return request, {**request, **change}

    def outcome(self, verb: str, ident: str = ID) -> dict:
        """What the write of `verb` comes to, by what the catalogue holds of it."""
        if verb == "register":
            return {"ok": True, "node": "node-c"}
        if verb == "submit":
            [(job,)] = self.rows("SELECT job_id FROM jobs WHERE run_id = 'run-9'")
            return {"ok": True, "job": job, "run": "run-9"}
        if verb == "resume":
            [(assignment,)] = self.rows("SELECT assignment_id FROM assignments WHERE run_id = 'run-1' AND epoch = 2")
            return {"ok": True, "run": "run-1", "assignment": assignment, "epoch": 2}
        if verb == "command":
            return answer(ident)
        if verb == "abort":
            return answer(ident, "stopped", None)
        return {"ok": True, "path": str(self.directory / "one.copy")}


def first_rows(verb: str) -> list[tuple]:
    """The rows of the attempt that made the write."""
    if verb == "backup":
        return [("started", None, "pending"), ("succeeded", None, "final")]
    return [("accepted", None, "pending" if verb in FAMILY else "final")]


def replayed(state: str = "final") -> tuple:
    return ("replayed", None, state)


REFUSED_ROW = ("refused", "command_id_reused", None)


@contextlib.asynccontextmanager
async def socketed(directory: Path) -> AsyncIterator[Socketed]:
    one = Socketed(directory)
    try:
        await one.connect()
        server = await admin_server.serve(one.admin, one.socket)
        try:
            yield one
        finally:
            for client in one.clients:
                client.close()
            one.times_out()  # releases what still waits for an answer
            server.close()
            await asyncio.wait_for(server.wait_closed(), wait_bound())
    finally:
        one.conn.close()


async def made(one: Socketed, verb: str, request: dict) -> None:
    """The write of `verb` made, its reply lost, and its outcome recorded."""
    await one.lost(verb, **request)
    if verb in FAMILY:
        one.answers(verb)
    await one.rows_of(ID, len(first_rows(verb)))


# ---- over the socket, as `local` ----------------------------------------------------------------------


@pytest.mark.parametrize("verb", VERBS)
async def test_a_retry_after_a_lost_response_answers_the_outcome_and_does_nothing_again(short, verb) -> None:  # noqa: F811
    async with socketed(short) as one:
        request, _ = one.write_of(verb)
        await made(one, verb, request)
        binding, effects = one.one_binding(verb), one.effects()

        assert await one.call(verb, **request) == one.outcome(verb)

        assert (one.one_binding(verb), one.effects()) == (binding, effects)
        assert one.attempts() == [*first_rows(verb), replayed()]


@pytest.mark.parametrize("verb", VERBS)
async def test_two_concurrent_retries_get_the_one_outcome(short, verb) -> None:  # noqa: F811
    async with socketed(short) as one:
        request, _ = one.write_of(verb)
        await one.lost(verb, **request)
        if verb == "backup":
            await one.rows_of(ID, 2)

        # both are written before either is answered
        readers = [await one.send(verb, **request), await one.send(verb, **request)]
        if verb in FAMILY:
            await one.waiting(3)  # the lost request still waits beside them
            one.answers(verb)
        replies = [await one.reply(reader) for reader in readers]

        assert replies == [one.outcome(verb)] * 2
        one.one_binding(verb)
        state = "pending" if verb in FAMILY else "final"
        assert one.attempts() == [*first_rows(verb), replayed(state), replayed(state)]
        if verb in FAMILY:
            assert one.sent() == [("command", ID)]  # the frame of the binding's commit, and no other


@pytest.mark.parametrize("verb", FAMILY)
async def test_a_retry_while_a_command_is_pending_waits_and_one_after_it_collects(short, verb) -> None:  # noqa: F811
    async with socketed(short) as one:
        request, _ = one.write_of(verb)
        for count in (1, 2):
            reader = await one.send(verb, **request)
            await one.waiting(1)
            one.times_out()
            assert await one.reply(reader) == pending(ID), count
        binding = one.one_binding(verb)
        one.answers(verb)

        assert await one.call(verb, **request) == one.outcome(verb)

        assert one.one_binding(verb) == binding
        assert one.attempts() == [*first_rows(verb), replayed("pending"), replayed()]
        assert one.sent() == [("command", ID)]


async def test_a_retry_while_a_backup_copies_is_pending_and_one_after_it_has_the_path(short, monkeypatch) -> None:  # noqa: F811
    copy, gate = admin_server.backup.backup, threading.Event()

    def held(catalogue: str, path: str) -> None:
        assert gate.wait(wait_bound()), "the copy was never released"
        copy(catalogue, path)

    monkeypatch.setattr(admin_server.backup, "backup", held)
    async with socketed(short) as one:
        request, _ = one.write_of("backup")
        first = await one.send("backup", **request)
        try:
            await one.rows_of(ID, 1)
            assert await one.call("backup", **request) == {"ok": True, "state": "pending"}
        finally:
            gate.set()
        assert await one.reply(first) == one.outcome("backup")
        binding = one.one_binding("backup")

        assert await one.call("backup", **request) == one.outcome("backup")

        assert one.one_binding("backup") == binding and one.effects()[3] == ["one.copy"]
        started, finished = first_rows("backup")
        assert one.attempts() == [started, replayed("pending"), finished, replayed()]


@pytest.mark.parametrize("verb", VERBS)
async def test_other_content_under_the_same_id_is_refused_and_changes_nothing(short, verb) -> None:  # noqa: F811
    async with socketed(short) as one:
        request, other = one.write_of(verb)
        await made(one, verb, request)
        another = VERBS[(VERBS.index(verb) + 1) % len(VERBS)]
        another_request, _ = one.write_of(another)
        binding, effects = one.one_binding(verb), one.effects()

        assert await one.call(verb, **other) == REUSED
        assert await one.call(another, **another_request) == REUSED

        assert (one.one_binding(verb), one.effects()) == (binding, effects)
        assert one.attempts() == [*first_rows(verb), REFUSED_ROW, REFUSED_ROW]


@pytest.mark.parametrize("answered", [True, False], ids=["answered", "unanswered"])
@pytest.mark.parametrize("verb", FAMILY)
async def test_a_retry_after_the_run_was_resumed_never_reaches_the_new_epoch(short, verb, answered) -> None:  # noqa: F811
    async with socketed(short) as one:
        request, _ = one.write_of(verb)
        first = await one.send(verb, **request)
        await one.waiting(1)
        if answered:
            one.answers(verb)
            assert await one.reply(first) == one.outcome(verb)
        else:
            one.times_out()
            assert await one.reply(first) == pending(ID)
        binding = one.one_binding(verb)
        one.settle(1)
        assert (await one.call("resume", "m-1", run="run-1"))["epoch"] == 2
        one.sent()

        retry = await one.send(verb, **request)
        if answered:
            assert await one.reply(retry) == one.outcome(verb)
        else:
            await one.waiting(1)
            one.times_out()
            assert await one.reply(retry) == pending(ID)

        assert one.one_binding(verb) == binding and binding[1][0][1:3] == (1, "a-1")
        assert one.sent() == []  # nothing of it goes to the node again, for either epoch
        state = "final" if answered else "pending"
        assert one.attempts() == [*first_rows(verb), replayed(state)]


async def test_a_resume_retried_after_a_later_resume_answers_its_own_epoch(short) -> None:  # noqa: F811
    async with socketed(short) as one:
        request, _ = one.write_of("resume")
        await made(one, "resume", request)
        first, binding = one.outcome("resume"), one.one_binding("resume")
        one.write(
            "INSERT INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position, committed_generation) VALUES ('run-1', 2, ?, 'failed', ?, 0, 7)",
            (first["assignment"], codec.canonical_dumps({
                "assignment": first["assignment"], "epoch": 2, "outcome": "failed", "evidence": "child", "final": 0,
            }).decode()),
        )
        assert (await one.call("resume", "m-2", run="run-1"))["epoch"] == 3
        effects = one.effects()

        assert await one.call("resume", **request) == first

        assert (one.one_binding("resume"), one.effects()) == (binding, effects)
        assert one.attempts() == [*first_rows("resume"), replayed()]


@pytest.mark.parametrize("verb", VERBS)
async def test_a_legacy_id_is_refused_for_a_command_and_for_every_other_action(short, verb) -> None:  # noqa: F811
    async with socketed(short) as one:
        one.write(
            "INSERT INTO command_bindings VALUES ('old', 'run-1', 1, 'a-1', 'note', '{}', 3, ?, NULL, NULL, 1)",
            (equality.answer_record({"answer": "ok", "result": 7}),),
        )
        request, _ = one.write_of(verb)  # for a command, the legacy binding's own content
        binding, effects = one.bindings("old"), one.effects()
        assert binding == ([], [("run-1", 1, "a-1", "note", "{}")])

        for _ in range(2):
            assert await one.call(verb, "old", **request) == REUSED

        assert (one.bindings("old"), one.effects(), one.sent()) == (binding, effects, [])
        assert one.attempts("old") == [REFUSED_ROW] * 2


# ---- between two principals, at the ledger ------------------------------------------------------------


async def as_principal(one: Socketed, principal: audit.Principal, verb: str, request: dict) -> None:
    """The write of the line, asked of the ledger by `principal`: the socket knows `local` alone."""
    line = wire.decode_envelope(socket_line.line({"verb": verb, "id": ID, **request}))
    asked = admin_server._request(line, principal, wire.decode_args(line, policy.KINDS))
    await one.admin._effects.get(asked.action, one.admin._bound)(asked)


@pytest.mark.parametrize("content", ["the_same", "changed", "another_action"])
@pytest.mark.parametrize("verb", VERBS)
async def test_another_principals_reuse_is_refused_before_any_other_field_and_says_nothing(
    short, verb, content  # noqa: F811
) -> None:
    async with socketed(short) as one:
        request, other = one.write_of(verb)
        await made(one, verb, request)
        asked_as = verb
        if content == "another_action":
            asked_as = VERBS[(VERBS.index(verb) + 1) % len(VERBS)]
            other, _ = one.write_of(asked_as)
        elif content == "the_same":
            other = request
        binding, effects, rows = one.one_binding(verb), one.effects(), one.attempts()
        one.sent()

        with pytest.raises(admin.Refused) as refusal:
            await as_principal(one, OTHER, asked_as, other)

        # one wording whatever the original was and however the two differ: nothing else was compared
        assert str(refusal.value) == "command_id_reused: the id is another principal's"
        assert admin.refusal(refusal.value.reason) == REUSED
        assert (one.one_binding(verb), one.effects(), one.sent()) == (binding, effects, [])
        assert one.attempts() == [*rows, REFUSED_ROW]  # both attempts are in the log
        assert one.rows("SELECT principal FROM audit_log ORDER BY number DESC LIMIT 1") == [("bootstrap",)]


# ---- a principal that has lost the right --------------------------------------------------------------


@pytest.mark.parametrize("verb", FAMILY)
async def test_a_retry_without_the_right_is_refused_and_what_was_bound_is_still_delivered(
    short, monkeypatch, verb  # noqa: F811
) -> None:
    async with socketed(short) as one:
        request, _ = one.write_of(verb)
        await one.lost(verb, **request)
        one.disconnect()  # before any worker has the frame
        binding = one.one_binding(verb)

        with monkeypatch.context() as lowered:
            lowered.setattr(audit, "LOCAL", audit.Principal("local", "local", "viewer"))
            assert await one.call(verb, **request) == refused("not_allowed", 403)

            assert await one.connect() == [("command", ID)]
            one.answers(verb)
            assert await one.call(verb, **request) == refused("not_allowed", 403)  # not the outcome either

        assert one.one_binding(verb) == binding
        recorded = one.rows(f"SELECT answer FROM command_bindings WHERE command_id = '{ID}'")
        assert codec.decode(recorded[0][0])["answer"] == one.outcome(verb)["answer"]
        not_allowed = ("refused", "not_allowed", None)
        assert one.attempts() == [*first_rows(verb), not_allowed, not_allowed]
        assert await one.call(verb, **request) == one.outcome(verb)  # with the right again


async def test_a_submit_retried_without_the_right_is_refused_and_its_job_stays(short, monkeypatch) -> None:  # noqa: F811
    async with socketed(short) as one:
        request, _ = one.write_of("submit")
        await made(one, "submit", request)
        binding, effects = one.one_binding("submit"), one.effects()

        monkeypatch.setattr(audit, "LOCAL", audit.Principal("local", "local", "viewer"))
        assert await one.call("submit", **request) == refused("not_allowed", 403)

        assert (one.one_binding("submit"), one.effects()) == (binding, effects)
        assert one.attempts() == [*first_rows("submit"), ("refused", "not_allowed", None)]
