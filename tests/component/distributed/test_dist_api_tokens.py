"""The token routes (PRD D.2, D.3, B.5): creation, listing and revocation over the real listener."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import policy
from ralphd.dist.protocol import codec
from tests.component.distributed import test_dist_api_gate as gate
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixture
from tests.component.distributed.test_dist_api_gate import ask, refusal, token, world  # noqa: F401 - fixture
from tests.component.distributed.test_dist_under_the_stop import assert_starts_again

pytestmark = pytest.mark.component

TOKENS = "/api/v1/tokens"
JSON = "Content-Type: application/json"
_serial = itertools.count()


@contextlib.asynccontextmanager
async def listening(world):  # noqa: F811
    async with gate.listening(world, max_body=4096) as port:
        yield port


async def create(port, bearer: str, ident: str | None = None, **body: Any) -> tuple[int, Any]:
    ident = f"create-{next(_serial)}" if ident is None else ident
    given = {"name": f"name-{ident}", "role": "viewer", **body}
    return await ask(
        port, TOKENS, method="POST", bearer=bearer, headers=(JSON, f"Idempotency-Key: {ident}"),
        body=codec.canonical_dumps(given),
    )


async def revoke(port, bearer: str, token_id: str, ident: str | None = None, body: bytes = b"") -> tuple[int, Any]:
    ident = f"end-{next(_serial)}" if ident is None else ident
    return await ask(
        port, f"{TOKENS}/{token_id}", method="DELETE", bearer=bearer, headers=(JSON, f"Idempotency-Key: {ident}"),
        body=body,
    )


def audit(world) -> list[tuple]:  # noqa: F811
    return world.rows("SELECT action, target, outcome, reason FROM audit_log WHERE interface = 'api' ORDER BY number")


def held(world) -> list[tuple]:  # noqa: F811
    return world.rows("SELECT token_id, revoked_at FROM api_tokens ORDER BY token_id")


def id_of(made: str) -> str:
    return made.split("_")[3]


# -- (1) who may ---------------------------------------------------------------------------------------


async def test_an_admin_creates_lists_and_revokes_a_token(world) -> None:  # noqa: F811
    admin = token(world)
    async with listening(world) as port:
        status, made = await create(port, admin, "new-1", role="operator", actions=["runs", "submit"], expires_days=2)
        assert status == 200
        assert sorted(made) == ["expires_at", "id", "name", "token"]
        assert await ask(port, bearer=made["token"]) == refusal("not_allowed", 403)  # narrowed: no `whoami`
        status, page = await ask(port, TOKENS, bearer=admin)
        assert (status, page["cursor"]) == (200, None)
        [listed] = [item for item in page["items"] if item["id"] == made["id"]]
        assert listed == {
            "id": made["id"], "name": "name-new-1", "role": "operator", "actions": ["runs", "submit"],
            "creator": id_of(admin), "created_at": listed["created_at"], "expires_at": made["expires_at"],
            "revoked_at": None,
        }
        status, ended = await revoke(port, admin, made["id"], body=b"{}")
        assert (status, sorted(ended), ended["id"]) == (200, ["id", "revoked_at"], made["id"])
        [listed] = [i for i in (await ask(port, TOKENS, bearer=admin))[1]["items"] if i["id"] == made["id"]]
        assert listed["revoked_at"] == ended["revoked_at"]
    assert [row for row in audit(world) if row[2] == "accepted"][-2:] == [
        ("token_create", "name-new-1", "accepted", None), ("token_revoke", made["id"], "accepted", None),
    ]


@pytest.mark.parametrize("role", ["viewer", "operator"])
async def test_a_viewer_and_an_operator_are_not_allowed_and_a_refused_write_has_its_row(world, role) -> None:  # noqa: F811
    weak, other = token(world, role), token(world, "viewer")
    before, rows = held(world), audit(world)
    denied = refusal("not_allowed", 403)
    async with listening(world) as port:
        assert await create(port, weak) == denied
        assert await ask(port, TOKENS, bearer=weak) == denied
        assert await revoke(port, weak, id_of(other)) == denied
    assert held(world) == before
    world.controller.refusals.write_counts(world.ledger)
    made = audit(world)[len(rows):]
    assert made[:3] == [
        ("token_create", None, "refused", "not_allowed"), ("token_list", None, "refused", "not_allowed"),
        ("token_revoke", id_of(other), "refused", "not_allowed"),
    ]
    refused = f"SELECT COUNT(*) FROM audit_log WHERE principal = '{id_of(weak)}' AND outcome = 'refused'"
    assert world.rows(refused) == [(3,)]


async def test_the_list_is_paged_without_a_gap_or_a_repeat_while_tokens_are_made(world) -> None:  # noqa: F811
    admin = token(world)
    for _ in range(4):
        token(world, "viewer")
    seen: list[str] = []
    async with listening(world) as port:
        cursor = ""
        while True:
            status, page = await ask(port, f"{TOKENS}?limit=2{cursor}", bearer=admin)
            assert status == 200 and 1 <= len(page["items"]) <= 2
            seen += [item["id"] for item in page["items"]]
            if page["cursor"] is None:
                break
            cursor = f"&cursor={page['cursor']}"
            if len(seen) == 2:
                token(world, "viewer")  # made while the listing is read
        for query, reason in (
            ("limit=0", "bad_limit"), ("limit=101", "bad_limit"), ("limit=two", "bad_limit"), ("limit=", "bad_limit"),
            ("limit=" + "9" * 20, "bad_limit"), ("cursor=", "bad_cursor"), ("cursor=nothing", "bad_cursor"),
            ("run=run-1", "bad_request"), ("limit=1&limit=1", "bad_request"), ("limit", "bad_request"),
            ("cursor=%ff", "bad_request"),
        ):
            assert await ask(port, f"{TOKENS}?{query}", bearer=admin) == refusal(reason, 400), query
    assert sorted(seen) == [token_id for token_id, _ in held(world)] and len(seen) == len(set(seen)) == 6


async def test_a_revocation_between_the_request_and_its_snapshot_answers_no_list(world, monkeypatch) -> None:  # noqa: F811
    admin = token(world)
    decide = policy.allowed

    def and_then_revoke(principal, action, run=None):
        verdict = decide(principal, action, run)
        gate.revoke(world, admin)
        return verdict

    async with listening(world) as port:
        monkeypatch.setattr(policy, "allowed", and_then_revoke)
        assert await ask(port, TOKENS, bearer=admin) == refusal("revoked", 401)


# -- (2) the request id --------------------------------------------------------------------------------


async def test_a_write_without_one_request_id_is_refused_with_its_row(world) -> None:  # noqa: F811
    admin, other = token(world), token(world, "viewer")
    before = held(world)
    body = codec.canonical_dumps({"name": "a", "role": "viewer"})
    async with listening(world) as port:
        required = refusal("request_id_required", 400)
        assert await ask(port, TOKENS, method="POST", bearer=admin, headers=(JSON,), body=body) == required
        assert await ask(port, f"{TOKENS}/{id_of(other)}", method="DELETE", bearer=admin, headers=(JSON,)) == required
        for headers in (
            ("Idempotency-Key:",), ("Idempotency-Key: a", "Idempotency-Key: b"), ("Idempotency-Key: \xff",),
        ):
            sent = await ask(port, TOKENS, method="POST", bearer=admin, headers=(JSON, *headers), body=body)
            assert sent == refusal("bad_request", 400), headers
        # the arguments are judged before the request id
        assert await ask(port, TOKENS, method="POST", bearer=admin, headers=(JSON,), body=b"{}") == refusal(
            "bad_request", 400
        )
    assert held(world) == before
    assert [(action, reason) for action, _, outcome, reason in audit(world) if outcome == "refused"] == [
        ("token_create", "request_id_required"), ("token_revoke", "request_id_required"),
        *[("token_create", "bad_request")] * 4,
    ]


async def test_the_arguments_of_a_write_are_typed(world) -> None:  # noqa: F811
    admin = token(world)
    before = held(world)
    async with listening(world) as port:
        bad = refusal("bad_request", 400)
        assert await create(port, admin, role="root") == bad
        assert await create(port, admin, more=1) == bad
        assert await create(port, admin, expires_days=0) == bad
        assert await create(port, admin, expires_days=10_000) == bad
        assert await revoke(port, admin, id_of(admin), body=b'{"id":"x"}') == bad
    assert held(world) == before


async def test_a_retry_has_no_secret_and_any_other_use_of_the_id_is_refused(world) -> None:  # noqa: F811
    admin, second = token(world), token(world)
    async with listening(world) as port:
        status, made = await create(port, admin, "once")
        assert status == 200 and made["token"]
        count = len(held(world))
        assert await create(port, admin, "once") == (200, {k: made[k] for k in ("id", "name", "expires_at")})
        reused = refusal("command_id_reused", 409)
        assert await create(port, second, "once") == reused  # another principal
        assert await create(port, admin, "once", role="operator") == reused  # other content
        assert await create(port, admin, "once", name="other") == reused
        assert await revoke(port, admin, id_of(second), "once") == reused  # another action
        assert len(held(world)) == count and dict(held(world))[id_of(second)] is None
        first = await revoke(port, admin, made["id"], "gone")
        world.controller.clock.advance(60)
        assert await revoke(port, admin, made["id"], "gone") == first
        assert await revoke(port, admin, id_of(second), "gone") == reused  # another target
        assert await create(port, admin, "once", name="name-once") == (
            200, {k: made[k] for k in ("id", "name", "expires_at")}
        )
    assert [outcome for _, _, outcome, _ in audit(world)].count("replayed") == 3


# -- (3) the stop, the unknown and the revoked ---------------------------------------------------------


def test_creation_and_revocation_commit_under_the_stop(world, short) -> None:  # noqa: F811
    admin = token(world)
    world.controller.auth = "none"  # the socket's lines of the setup carry no token
    world.register()
    world.assign()
    world.stop()
    world.controller.auth = "token"

    async def scenario() -> None:
        async with listening(world) as port:
            status, made = await create(port, admin)
            assert status == 200
            assert (await revoke(port, admin, made["id"]))[0] == 200

    asyncio.run(scenario())
    assert world.rows("SELECT COUNT(*) FROM api_tokens WHERE revoked_at IS NOT NULL") == [(1,)]
    assert_starts_again(world.path, short)


async def test_an_unknown_token_is_404_and_a_revoked_token_s_next_request_401(world) -> None:  # noqa: F811
    admin = token(world)
    async with listening(world) as port:
        assert await revoke(port, admin, "0" * 32) == refusal("token_not_found", 404)
        _, made = await create(port, admin, role="admin")
        assert (await ask(port, bearer=made["token"]))[0] == 200
        assert (await revoke(port, admin, made["id"]))[0] == 200
        gone = refusal("revoked", 401)
        assert await ask(port, bearer=made["token"]) == gone
        assert await create(port, made["token"]) == gone
        # the last admin token can be revoked, by itself
        assert (await revoke(port, admin, id_of(admin)))[0] == 200
        assert await ask(port, TOKENS, bearer=admin) == gone
    assert audit(world)[1] == ("token_revoke", "0" * 32, "refused", "token_not_found")


# -- (4) the secret ------------------------------------------------------------------------------------


async def test_the_secret_is_in_the_creation_s_answer_and_nowhere_else(world, caplog, capfd) -> None:  # noqa: F811
    caplog.set_level(logging.DEBUG)
    admin = token(world)
    answers: list[Any] = []
    async with listening(world) as port:
        status, made = await create(port, admin, "kept", role="admin")
        assert status == 200
        secret = made["token"].rsplit("_", 1)[1]
        assert len(secret) == 64
        answers.append(await create(port, admin, "kept", role="admin"))
        answers.append(await create(port, admin, "kept", role="viewer"))
        answers.append(await create(port, admin, "again", name="name-kept"))
        answers.append(await ask(port, TOKENS, bearer=admin))
        answers.append(await ask(port, bearer=made["token"]))
        answers.append(await ask(port, f"{TOKENS}?cursor={made['token']}", bearer=admin))
        # the whole token where an id or a name belongs
        answers.append(await revoke(port, admin, made["token"]))
        answers.append(await create(port, admin, name=made["token"]))
        answers.append(await revoke(port, made["token"], made["id"], "bye"))
        answers.append(await ask(port, bearer=made["token"]))
    assert answers[-1] == refusal("revoked", 401)
    world.controller.refusals.write_counts(world.ledger)
    said = capfd.readouterr()
    everything = [
        codec.canonical_dumps([list(answer) for answer in answers]).decode(),
        said.out, said.err, caplog.text,
        repr(world.rows("SELECT * FROM audit_log")),
        repr(world.rows("SELECT * FROM request_bindings")),
    ]
    assert [secret in text for text in everything] == [False] * len(everything)
