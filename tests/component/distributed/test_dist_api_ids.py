"""D.3: request ids across the API and the admin socket, under ``auth: token``.

Both interfaces are served over one catalogue: the real listener and the real socket, and a worker that
is the links a test writes (``test_dist_request_ids.Socketed``). `submit` and `resume` are offered by
both, and each of their cases runs over every ordered pair of the two, the first attempt on one and what
follows on the other; the four writes that only the API offers run the same cases from the API to the
API. Every test ends in a start over the catalogue it left, which runs the consistency check.

A controller killed on either side of a write's commit is in ``test_dist_api_ids_crashes``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import writes
from ralphd.dist.protocol import codec, equality, seam
from ralphd.dist.protocol import line as wire
from ralphd.testing.distfake import manifests
from tests.component.distributed import test_dist_api_gate as gate
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixture
from tests.component.distributed.test_dist_api_writes import ENROLMENT, key_of, of_the_line
from tests.component.distributed.test_dist_request_ids import Socketed, socketed
from tests.component.distributed.test_dist_under_the_stop import assert_starts_again
from tests.event_wait import wait_bound

pytestmark = pytest.mark.component

SOCKET, API = "socket", "api"
PAIRS = [(API, API), (API, SOCKET), (SOCKET, API), (SOCKET, SOCKET)]
PAIR_IDS = [f"{first}-{then}" for first, then in PAIRS]
TOKENS = "/api/v1/tokens"
ID = "r-1"


@dataclass(frozen=True)
class Asked:
    """One write as either interface takes it: the line's verb and arguments, the route's method, path
    and body."""

    action: str
    method: str
    path: str
    body: dict
    args: dict = field(default_factory=dict)


def line_write(verb: str, args: dict) -> Asked:
    """`submit` or `resume`, which both interfaces offer."""
    path, body = of_the_line(verb, args)
    return Asked(verb, "POST", path, body, args)


def submit(run: str = "run-9", **more: Any) -> Asked:
    return line_write("submit", {"run": run, "payload": {}, **more})


def resume(**more: Any) -> Asked:
    return line_write("resume", {"run": "run-1", **more})


def creation(name: str = "n-new") -> Asked:
    return Asked("token_create", "POST", TOKENS, {"name": name, "role": "viewer"})


def revocation(token_id: str) -> Asked:
    return Asked("token_revoke", "DELETE", f"{TOKENS}/{token_id}", {})


def enrolment(node: str = "node-a") -> Asked:
    return Asked("enrolment_token", "POST", ENROLMENT, {"node": node})


def node_revocation(node: str = "node-a") -> Asked:
    return Asked("node_revoke", "DELETE", key_of(node), {})


def id_of(token: str) -> str:
    return token.split("_")[3]


# ---- the two clients ------------------------------------------------------------------------------------


def request_bytes(asked: Asked, ident: str, bearer: str) -> bytes:
    body = codec.canonical_dumps(asked.body) if asked.body else b""
    head = [
        f"{asked.method} {asked.path} HTTP/1.1", "Connection: close", "Host: 127.0.0.1",
        f"Authorization: Bearer {bearer}", "Content-Type: application/json", f"Idempotency-Key: {ident}",
        f"Content-Length: {len(body)}",
    ]
    return ("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + body


async def written(
    socket_path: str, port: int, interface: str, asked: Asked, ident: str, bearer: str
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """One attempt written whole to `interface`; where its reply will come."""
    if interface == SOCKET:
        reader, writer = await asyncio.open_unix_connection(socket_path)
        writer.write(wire.encode_line(asked.action, asked.args, token=bearer, request_id=ident) + b"\n")
    else:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(request_bytes(asked, ident, bearer))
    await writer.drain()
    return reader, writer


async def replied(interface: str, reader: asyncio.StreamReader) -> dict:
    """The reply as the socket words it, whichever interface gave it."""
    if interface == SOCKET:
        return json.loads(await asyncio.wait_for(reader.readline(), wait_bound()))
    head, _, said = (await asyncio.wait_for(reader.read(), wait_bound())).partition(b"\r\n\r\n")
    status, document = int(head.split()[1]), codec.decode(said)
    if status in (200, 202):  # 202: a command or an abort still pending
        return {"ok": True, **document}
    assert document["status"] == status
    return document


def refusal(reason: str, status: int) -> dict:
    return {"ok": False, "status": status, "reason": reason}


REUSED = refusal("command_id_reused", 409)
REVOKED = refusal("revoked", 401)


@dataclass
class Both:
    """The two interfaces over one catalogue, and the audit rows and effects of what they are asked."""

    world: Socketed
    port: int

    def token(self, role: str = "admin") -> str:
        return gate.token(self.world, role)

    async def call(self, interface: str, asked: Asked, bearer: str, ident: str = ID) -> dict:
        reader, writer = await written(self.world.socket, self.port, interface, asked, ident, bearer)
        try:
            return await replied(interface, reader)
        finally:
            writer.close()

    async def lost(self, interface: str, asked: Asked, bearer: str, ident: str = ID) -> None:
        """An attempt whose reply never reaches the client: it goes away once the write has committed."""
        before = len(self.rows(ident))
        _, writer = await written(self.world.socket, self.port, interface, asked, ident, bearer)
        await self.world.rows_of(ident, before + 1)
        writer.close()

    def rows(self, ident: str = ID) -> list[tuple]:
        """The interface, principal, action, outcome and reason of each row of an id."""
        return self.world.rows(
            "SELECT interface, principal, action, outcome, reason FROM audit_log"
            f" WHERE request_id = '{ident}' ORDER BY number"
        )

    def last_row(self) -> tuple:
        [row] = self.world.rows(
            "SELECT interface, principal, action, outcome, reason FROM audit_log ORDER BY number DESC LIMIT 1"
        )
        return row

    def bound(self, ident: str = ID) -> list[tuple]:
        return self.world.rows(f"SELECT * FROM request_bindings WHERE request_id = '{ident}'")

    def effects(self, *victims: str) -> tuple:
        """Everything the writes of this module make besides bindings and rows; of the tokens, those a
        write made and the `victims`, not the ones the callers hold."""
        of_victims = ", ".join(f"'{one}'" for one in victims) or "''"
        return (
            self.world.rows("SELECT job_id, run_id FROM jobs ORDER BY job_id"),
            self.world.rows("SELECT assignment_id, run_id, epoch FROM assignments ORDER BY assignment_id"),
            self.world.rows(
                "SELECT token_id, name, revoked_at FROM api_tokens"
                f" WHERE name LIKE 'n-%' OR token_id IN ({of_victims}) ORDER BY token_id"
            ),
            self.world.rows("SELECT token_id, node, state FROM enrolment_tokens ORDER BY token_id"),
            self.world.rows("SELECT name, revoked_generation FROM nodes ORDER BY name"),
        )

    def settle(self, run: str) -> None:
        """The latest assignment of `run` ends failed."""
        [(assignment, epoch)] = self.world.rows(
            f"SELECT assignment_id, epoch FROM assignments WHERE run_id = '{run}' ORDER BY epoch DESC LIMIT 1"
        )
        record = codec.canonical_dumps(
            {"assignment": assignment, "epoch": epoch, "outcome": "failed", "evidence": "child", "final": 0}
        ).decode()
        self.world.write(
            "INSERT INTO verdicts (run_id, epoch, assignment_id, outcome, tuple_json, final_position, committed_generation) VALUES (?, ?, ?, 'failed', ?, 0, (SELECT generation + 1 FROM catalogue_meta))",
            (run, epoch, assignment, record),
        )


@pytest.fixture
def checked(short, monkeypatch):  # noqa: F811
    """A directory whose catalogue a start accepts once the test is over."""
    monkeypatch.setattr(manifests, "CATALOGUE", "a" * 32)  # a token names it
    seam.reset_hits()
    yield short
    assert_starts_again(str(short / "catalogue.db"), short)


@contextlib.asynccontextmanager
async def both(directory: Path) -> AsyncIterator[Both]:
    async with socketed(directory) as world:
        world.controller.auth = "token"
        async with gate.listening(world, max_body=4096) as port:
            yield Both(world, port)


def revoking_during(one: Both, monkeypatch, bearer: str, action: str) -> list[str]:
    """Revoke `bearer` once the next `action` has been authenticated, before its transition. The list
    takes the principal of the request it happened to."""
    real = writes.commit
    met: list[str] = []

    def commit(controller, ledger, request, *, judge):
        if request.action == action and not met:
            met.append(request.principal.id)
            monkeypatch.setattr(writes, "commit", real)
            gate.revoke(one.world, bearer)
        return real(controller, ledger, request, judge=judge)

    monkeypatch.setattr(writes, "commit", commit)
    return met


# ---- (1): submit and resume, over the ordered pairs ------------------------------------------------------

SHARED = ("submit", "resume")


def shared_write(one: Both, verb: str) -> tuple[Asked, Asked]:
    """A write of `verb` this catalogue takes, and the same with other content."""
    if verb == "submit":
        return submit(), submit(payload={"n": 1})
    one.world.settle(1)
    return resume(), resume(payload={"n": 1})


def outcome_of(one: Both, verb: str) -> dict:
    return one.world.outcome(verb)


def made_once(one: Both, verb: str) -> None:
    run = "run-9" if verb == "submit" else "run-1"
    table = "jobs" if verb == "submit" else "assignments"
    assert len(one.world.rows(f"SELECT 1 FROM {table} WHERE run_id = '{run}'")) == (1 if verb == "submit" else 2)


@pytest.mark.parametrize(("first", "then"), PAIRS, ids=PAIR_IDS)
@pytest.mark.parametrize("verb", SHARED)
async def test_a_retry_after_a_lost_response_answers_the_outcome(checked, verb, first, then) -> None:
    async with both(checked) as one:
        bearer = one.token("operator")
        asked, _ = shared_write(one, verb)
        await one.lost(first, asked, bearer)
        effects, binding = one.effects(), one.bound()

        assert await one.call(then, asked, bearer) == outcome_of(one, verb)

        made_once(one, verb)
        assert (one.effects(), one.bound()) == (effects, binding)
        who = id_of(bearer)
        assert one.rows() == [(first, who, verb, "accepted", None), (then, who, verb, "replayed", None)]


@pytest.mark.parametrize(("first", "then"), PAIRS, ids=PAIR_IDS)
@pytest.mark.parametrize("verb", SHARED)
async def test_two_concurrent_retries_get_the_one_outcome(checked, verb, first, then) -> None:
    async with both(checked) as one:
        bearer = one.token("operator")
        asked, _ = shared_write(one, verb)
        await one.lost(first, asked, bearer)
        effects = one.effects()

        replies = await asyncio.gather(one.call(then, asked, bearer), one.call(then, asked, bearer))

        assert replies == [outcome_of(one, verb)] * 2
        made_once(one, verb)
        assert one.effects() == effects
        who = id_of(bearer)
        assert one.rows() == [
            (first, who, verb, "accepted", None), *[(then, who, verb, "replayed", None)] * 2,
        ]


@pytest.mark.parametrize(("first", "then"), PAIRS, ids=PAIR_IDS)
@pytest.mark.parametrize("case", ["another_principal", "other_content"])
@pytest.mark.parametrize("verb", SHARED)
async def test_another_principal_or_other_content_is_refused(checked, verb, case, first, then) -> None:
    async with both(checked) as one:
        bearer = one.token("operator")
        asked, other = shared_write(one, verb)
        await one.lost(first, asked, bearer)
        effects, binding = one.effects(), one.bound()
        if case == "another_principal":
            second, again = one.token("operator"), asked
        else:
            second, again = bearer, other

        assert await one.call(then, again, second) == REUSED

        made_once(one, verb)
        assert (one.effects(), one.bound()) == (effects, binding)
        assert one.rows() == [
            (first, id_of(bearer), verb, "accepted", None),
            (then, id_of(second), verb, "refused", "command_id_reused"),
        ]


@pytest.mark.parametrize(("first", "then"), PAIRS, ids=PAIR_IDS)
@pytest.mark.parametrize("verb", SHARED)
async def test_a_token_revoked_before_the_retry_learns_nothing(checked, verb, first, then) -> None:
    async with both(checked) as one:
        bearer = one.token("operator")
        asked, _ = shared_write(one, verb)
        await one.lost(first, asked, bearer)
        effects, binding, rows = one.effects(), one.bound(), one.rows()
        gate.revoke(one.world, bearer)

        assert await one.call(then, asked, bearer) == REVOKED

        assert (one.effects(), one.bound(), one.rows()) == (effects, binding, rows)
        # no principal was authenticated: the attempt is counted, on the interface it came by
        assert one.last_row() == (then, None, verb, "refused", "revoked")


@pytest.mark.parametrize(("first", "then"), PAIRS, ids=PAIR_IDS)
@pytest.mark.parametrize("verb", SHARED)
async def test_a_token_revoked_during_the_retry_gets_no_outcome(checked, monkeypatch, verb, first, then) -> None:
    async with both(checked) as one:
        bearer = one.token("operator")
        asked, _ = shared_write(one, verb)
        await one.lost(first, asked, bearer)
        effects, binding = one.effects(), one.bound()
        met = revoking_during(one, monkeypatch, bearer, verb)

        assert await one.call(then, asked, bearer) == REVOKED

        assert met == [id_of(bearer)]
        assert (one.effects(), one.bound()) == (effects, binding)
        assert one.rows() == [
            (first, id_of(bearer), verb, "accepted", None), (then, id_of(bearer), verb, "refused", "revoked"),
        ]


# ---- (2): the writes only the API offers ------------------------------------------------------------------

API_ONLY = ("token_create", "token_revoke", "enrolment_token", "node_revoke")
RECORDED = {  # the members of a retry's reply: a creation's has no secret
    "token_create": ["expires_at", "id", "name", "ok"],
    "token_revoke": ["id", "ok", "revoked_at"],
    "enrolment_token": ["expires_at", "id", "node", "ok"],
    "node_revoke": ["node", "ok"],
}


def api_write(one: Both, action: str) -> tuple[Asked, Asked, tuple[str, ...]]:
    """A write of `action`, the same with other content, and the tokens it may act on."""
    if action == "token_revoke":
        victims = (id_of(one.token("viewer")), id_of(one.token("viewer")))
        return revocation(victims[0]), revocation(victims[1]), victims
    made = {
        "token_create": (creation(), creation("n-other")),
        "enrolment_token": (enrolment(), enrolment("node-c")),
        "node_revoke": (node_revocation(), node_revocation("node-b")),
    }[action]
    return *made, ()


def assert_recorded(one: Both, action: str, reply: dict, victims: tuple[str, ...]) -> None:
    """`reply` is the recorded outcome of the one effect there is."""
    assert sorted(reply) == RECORDED[action] and reply["ok"] is True
    if action == "token_create":
        assert one.world.rows("SELECT token_id, name FROM api_tokens WHERE name = 'n-new'") == [(reply["id"], "n-new")]
    elif action == "token_revoke":
        assert one.world.rows("SELECT token_id FROM api_tokens WHERE revoked_at IS NOT NULL") == [(victims[0],)]
        assert reply["id"] == victims[0]
    elif action == "enrolment_token":
        assert one.world.rows("SELECT token_id, node, state FROM enrolment_tokens") == [(reply["id"], "node-a", "open")]
    else:
        assert reply["node"] == "node-a"
        assert one.world.rows("SELECT name FROM nodes WHERE revoked_generation IS NOT NULL") == [("node-a",)]


@pytest.mark.parametrize("action", API_ONLY)
async def test_an_api_write_retried_after_a_lost_response_answers_its_outcome(checked, action) -> None:
    async with both(checked) as one:
        bearer = one.token()
        asked, _, victims = api_write(one, action)
        await one.lost(API, asked, bearer)
        effects, binding = one.effects(*victims), one.bound()

        reply = await one.call(API, asked, bearer)

        assert_recorded(one, action, reply, victims)
        assert (one.effects(*victims), one.bound()) == (effects, binding)
        who = id_of(bearer)
        assert one.rows() == [(API, who, action, "accepted", None), (API, who, action, "replayed", None)]


@pytest.mark.parametrize("action", API_ONLY)
async def test_two_concurrent_retries_of_an_api_write_get_the_one_outcome(checked, action) -> None:
    async with both(checked) as one:
        bearer = one.token()
        asked, _, victims = api_write(one, action)
        await one.lost(API, asked, bearer)
        effects = one.effects(*victims)

        replies = await asyncio.gather(one.call(API, asked, bearer), one.call(API, asked, bearer))

        assert replies[0] == replies[1]
        assert_recorded(one, action, replies[0], victims)
        assert one.effects(*victims) == effects
        who = id_of(bearer)
        assert one.rows() == [(API, who, action, "accepted", None), *[(API, who, action, "replayed", None)] * 2]


@pytest.mark.parametrize("case", ["another_principal", "other_content"])
@pytest.mark.parametrize("action", API_ONLY)
async def test_another_principal_or_other_content_of_an_api_write_is_refused(checked, action, case) -> None:
    async with both(checked) as one:
        bearer = one.token()
        asked, other, victims = api_write(one, action)
        await one.lost(API, asked, bearer)
        effects, binding = one.effects(*victims), one.bound()
        second, again = (one.token(), asked) if case == "another_principal" else (bearer, other)

        assert await one.call(API, again, second) == REUSED

        assert (one.effects(*victims), one.bound()) == (effects, binding)
        assert one.rows() == [
            (API, id_of(bearer), action, "accepted", None),
            (API, id_of(second), action, "refused", "command_id_reused"),
        ]


@pytest.mark.parametrize("when", ["before", "during"])
@pytest.mark.parametrize("action", API_ONLY)
async def test_a_revoked_token_gets_no_outcome_of_an_api_write(checked, monkeypatch, action, when) -> None:
    async with both(checked) as one:
        bearer = one.token()
        asked, _, victims = api_write(one, action)
        await one.lost(API, asked, bearer)
        effects, binding, rows = one.effects(*victims), one.bound(), one.rows()
        if when == "before":
            gate.revoke(one.world, bearer)
        else:
            met = revoking_during(one, monkeypatch, bearer, action)

        assert await one.call(API, asked, bearer) == REVOKED

        assert (one.effects(*victims), one.bound()) == (effects, binding)
        if when == "before":
            assert one.rows() == rows and one.last_row() == (API, None, action, "refused", "revoked")
        else:
            assert met == [id_of(bearer)]
            assert one.rows() == [*rows, (API, id_of(bearer), action, "refused", "revoked")]


# ---- (3): one id across actions -------------------------------------------------------------------------


async def refused_as_reused(one: Both, attempts: list[tuple[str, Asked]], bearer: str, ident: str = ID) -> None:
    """Each attempt is refused `command_id_reused`, with no effect, no new binding and its one row."""
    effects, binding, rows = one.effects(), one.bound(ident), one.rows(ident)
    for interface, asked in attempts:
        assert await one.call(interface, asked, bearer, ident) == REUSED, (interface, asked.action)
    assert (one.effects(), one.bound(ident)) == (effects, binding)
    assert one.rows(ident) == [
        *rows,
        *[(interface, id_of(bearer), asked.action, "refused", "command_id_reused") for interface, asked in attempts],
    ]


async def test_the_id_of_a_token_s_creation_is_no_submit_s_on_either_interface(checked) -> None:
    async with both(checked) as one:
        bearer = one.token()
        assert (await one.call(API, creation(), bearer))["ok"]

        await refused_as_reused(one, [(API, submit()), (SOCKET, submit())], bearer)


@pytest.mark.parametrize("first", [API, SOCKET])
async def test_the_id_of_a_submit_is_no_token_creation_s(checked, first) -> None:
    async with both(checked) as one:
        bearer = one.token()
        assert (await one.call(first, submit(), bearer))["ok"]

        await refused_as_reused(one, [(API, creation())], bearer)


@pytest.mark.parametrize(("first", "then"), PAIRS, ids=PAIR_IDS)
async def test_the_id_of_a_submit_is_no_resume_s(checked, first, then) -> None:
    async with both(checked) as one:
        bearer = one.token("operator")
        one.world.settle(1)  # so that the resume would be taken under another id
        assert (await one.call(first, submit(), bearer))["ok"]

        await refused_as_reused(one, [(then, resume())], bearer)


async def test_a_legacy_id_is_no_new_write_s(checked) -> None:
    async with both(checked) as one:
        bearer = one.token()
        one.world.write(
            "INSERT INTO command_bindings VALUES ('old', 'run-1', 1, 'a-1', 'note', '{}', 3, ?, NULL, NULL, 1)",
            (equality.answer_record({"answer": "ok", "result": 7}),),
        )

        await refused_as_reused(one, [(API, creation()), (API, submit()), (SOCKET, submit())], bearer, "old")


# ---- (4): after the run was resumed ----------------------------------------------------------------------


@pytest.mark.parametrize(("first", "then"), PAIRS, ids=PAIR_IDS)
@pytest.mark.parametrize("verb", SHARED)
async def test_a_retry_after_the_run_was_resumed_makes_no_new_epoch(checked, verb, first, then) -> None:
    async with both(checked) as one:
        bearer = one.token("operator")
        if verb == "submit":
            run, asked = "run-9", submit(node="node-a")
        else:
            run, asked = "run-1", resume()
            one.world.settle(1)
        await one.lost(first, asked, bearer)
        outcome = outcome_of(one, verb)
        one.settle(run)
        later = await one.call(then, line_write("resume", {"run": run}), bearer, "m-2")
        assert later["epoch"] == (2 if verb == "submit" else 3), later
        effects, binding = one.effects(), one.bound()

        assert await one.call(then, asked, bearer) == outcome

        assert (one.effects(), one.bound()) == (effects, binding)
        who = id_of(bearer)
        assert one.rows() == [(first, who, verb, "accepted", None), (then, who, verb, "replayed", None)]
