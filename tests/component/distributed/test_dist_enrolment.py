"""Enrolment tokens and the `enrol` transition at the controller (C.4, C.5): what an issue stores and
closes, the order of `enrol`'s refusals and each row of its table, and what a changed key does to the
node's link."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import itertools

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist import admin
from ralphd.dist.controller import audit, enrolment, links, tokens
from ralphd.dist.controller.controller import NodeLink
from ralphd.dist.protocol import codec, frames, transport
from ralphd.dist.worker import keys
from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake import opening as played
from tests.component.distributed.test_dist_admin import Served, refused, short  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_opening import heard, listening, said, stage1
from tests.component.distributed.test_dist_register_keys import Cut
from tests.component.distributed.test_dist_under_the_stop import assert_starts_again
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

FIRST, SECOND, THIRD = keys.generate(), keys.generate(), keys.generate()
_ids = itertools.count(1)


@pytest.fixture
def served(short):  # noqa: F811
    served = Served(short)
    yield served
    served.conn.close()


def asked_for(node: str, request_id: str | None = None, **more) -> audit.Request:
    """The request of an enrolment token, as an interface makes it."""
    given = enrolment.shape({"node": node, **more})
    return audit.Request(
        audit.LOCAL, "api", "enrolment_token", node, codec.canonical_dumps(given),
        request_id or f"t-{next(_ids)}", given=given,
    )


def issue(served, node: str = "node-a", request_id: str | None = None, **more) -> dict:
    return enrolment.issue(served.controller, served.ledger, asked_for(node, request_id, **more))


def register(served, node: str = "node-a", identity: str = "inst-a", key=None) -> None:
    more = {} if key is None else {"public_key": key.public_key}
    assert served.ask("register", node=node, identity=identity, **more) == {"ok": True, "node": node}


def revoked(served, node: str = "node-a") -> None:
    """What a revocation leaves (task 021 brings the live one)."""
    served.write(
        ("UPDATE node_keys SET current = 0 WHERE node = ?", (node,)),
        ("UPDATE nodes SET revoked_generation = 1 WHERE name = ?", (node,)),
    )


def stopped(served) -> None:
    served.write(("INSERT INTO stop (id, cause, evidence, generation) VALUES (1, 'gen_ahead', '{}', 1)", ()))


def tokens_of(served) -> list[tuple]:
    return served.rows("SELECT node, state, key_id FROM enrolment_tokens ORDER BY rowid")


def nodes_of(served) -> list[tuple]:
    return served.rows("SELECT name, installation, revoked_generation FROM nodes ORDER BY name")


def keys_of(served, node: str = "node-a") -> list[tuple]:
    return served.rows(f"SELECT key_id, current FROM node_keys WHERE node = '{node}' ORDER BY rowid")


def audit_after(served, mark: int) -> list[tuple]:
    return served.rows(
        "SELECT principal, interface, action, target, outcome, reason FROM audit_log"
        f" WHERE number > {mark} ORDER BY number"
    )


def last_number(served) -> int:
    return served.rows("SELECT COALESCE(MAX(number), 0) FROM audit_log")[0][0]


async def enrolled(url: str, name: str, identity: str, key, token: str) -> str:
    async with transport.dial(url) as worker:
        return await played.enrol(worker, name, identity, key=key, token=token)


def enrol(served, key, token: str, name: str = "node-a", identity: str = "inst-a") -> str:
    """One enrolment through the worker listener: ``enrolled`` or the close reason."""

    async def over() -> str:
        async with listening(served) as url:
            return await enrolled(url, name, identity, key, token)

    return asyncio.run(over())


def token_id(token: str) -> str:
    return tokens.named(token, enrolment.PREFIX)[1]


# ---- the issue ----------------------------------------------------------------------------------


def test_a_token_has_its_shape_and_is_stored_as_its_digest_alone(served) -> None:
    made = issue(served)
    found = tokens.named(made["token"], "rdc_n_")
    assert found == (served.id, made["id"]) and len(made["token"].rsplit("_", 1)[1]) == 64
    [row] = served.rows(
        "SELECT token_id, node, token_sha256, creator, state, key_id, expires_at - created_at FROM enrolment_tokens"
    )
    digest = hashlib.sha256(made["token"].encode()).hexdigest()
    assert row == (made["id"], "node-a", digest, "local", "open", None, 24 * 3600)
    assert made["expires_at"].endswith("+00:00")
    secret = made["token"].rsplit("_", 1)[1]
    for table in ("enrolment_tokens", "request_bindings", "audit_log"):
        assert secret not in str(served.rows(f"SELECT * FROM {table}")), table
    assert audit_after(served, 0) == [("local", "api", "enrolment_token", "node-a", "accepted", None)]


def test_a_life_is_from_an_hour_to_30_days(served) -> None:
    for hours in (1, 30 * 24):
        made = issue(served, expires_hours=hours)
        assert served.rows(
            f"SELECT expires_at - created_at FROM enrolment_tokens WHERE token_id = '{made['id']}'"
        ) == [(hours * 3600,)]
    before = tokens_of(served)
    with pytest.raises(admin.Refused) as caught:
        issue(served, expires_hours=30 * 24 + 1)
    assert (caught.value.reason, tokens_of(served)) == ("bad_request", before)


@pytest.mark.parametrize(
    "arguments",
    [
        {}, {"node": ""}, {"node": 7}, {"node": "n" * 256}, {"node": "é" * 128}, {"node": "rdc_t_x"},
        {"node": "node-a", "expires_hours": 0}, {"node": "node-a", "expires_hours": True},
        {"node": "node-a", "expires_hours": 1.5}, {"node": "node-a", "expires_days": 1},
    ],
    ids=[
        "no-node", "empty", "no-string", "256-bytes", "256-bytes-utf8", "token-shaped", "no-life", "a-bool",
        "a-fraction", "another-argument",
    ],
)
def test_the_shape_of_an_issue(arguments: dict) -> None:
    with pytest.raises(admin.Refused) as caught:
        enrolment.shape(arguments)
    assert caught.value.reason == "bad_request"


def test_a_retry_of_an_issue_has_no_secret_and_issues_nothing(served) -> None:
    made = issue(served, request_id="r-1")
    again = issue(served, request_id="r-1")
    assert again == {name: made[name] for name in ("id", "node", "expires_at")}
    assert tokens_of(served) == [("node-a", "open", None)]
    with pytest.raises(admin.Refused) as caught:
        issue(served, "node-b", request_id="r-1")
    assert (caught.value.reason, tokens_of(served)) == ("command_id_reused", [("node-a", "open", None)])


def test_an_issue_closes_the_name_s_open_token_and_no_other(served) -> None:
    register(served)
    used = issue(served)
    assert enrol(served, FIRST, used["token"]) == "enrolled"
    other = issue(served, "node-b")
    first, second = issue(served), issue(served)
    assert tokens_of(served) == [
        ("node-a", "used", FIRST.key_id), ("node-b", "open", None), ("node-a", "closed", None),
        ("node-a", "open", None),
    ]
    assert enrol(served, SECOND, first["token"]) == "enrolment_token_revoked"
    assert enrol(served, SECOND, second["token"]) == "enrolled"
    assert enrol(served, THIRD, other["token"], "node-b", "inst-b") == "enrolled"


def test_under_the_stop_no_token_is_issued(served) -> None:
    stopped(served)
    with pytest.raises(admin.Refused) as caught:
        issue(served)
    assert (caught.value.reason, tokens_of(served)) == ("stopped", [])
    assert audit_after(served, 0) == [("local", "api", "enrolment_token", "node-a", "refused", "stopped")]


# ---- every change of a key closes the open token --------------------------------------------------


def test_a_first_key_by_register_closes_the_open_token(served) -> None:
    register(served)  # keyless
    token = issue(served)["token"]
    other = issue(served, "node-b")["token"]
    register(served, key=FIRST)
    assert tokens_of(served) == [("node-a", "closed", None), ("node-b", "open", None)]
    assert enrol(served, SECOND, token) == "enrolment_token_revoked"
    assert keys_of(served) == [(FIRST.key_id, 1)]
    assert other  # another name's stays


def test_a_new_name_registered_with_a_key_closes_its_token_and_without_one_does_not(served) -> None:
    issue(served)
    register(served)
    assert tokens_of(served) == [("node-a", "open", None)]
    issue(served, "node-b")
    register(served, "node-b", "inst-b", key=FIRST)
    assert tokens_of(served) == [("node-a", "open", None), ("node-b", "closed", None)]


def test_a_new_key_by_enrol_leaves_the_name_no_open_token(served) -> None:
    register(served, key=FIRST)
    token = issue(served)["token"]
    assert enrol(served, SECOND, token) == "enrolled"
    assert tokens_of(served) == [("node-a", "used", SECOND.key_id)]
    assert enrol(served, THIRD, token) == "enrolment_token_used"


# ---- the table of `enrol` -------------------------------------------------------------------------


def _used(served) -> str:
    """A token that enrolled SECOND over FIRST."""
    register(served, key=FIRST)
    token = issue(served)["token"]
    assert enrol(served, SECOND, token) == "enrolled"
    return token


def _replaced_since(served) -> str:
    token = _used(served)
    assert enrol(served, THIRD, issue(served)["token"]) == "enrolled"
    return token


def _closed(served) -> str:
    register(served, key=FIRST)
    token = issue(served)["token"]
    issue(served)
    return token


def _expired(served) -> str:
    register(served, key=FIRST)
    token = issue(served, expires_hours=1)["token"]
    served.controller.clock.advance(3600)
    return token


def _first_is_dead(served) -> str:
    register(served, key=FIRST)
    assert enrol(served, SECOND, issue(served)["token"]) == "enrolled"
    return issue(served)["token"]


def _first_is_node_b_s(served) -> str:
    register(served, "node-b", "inst-b", key=FIRST)
    register(served)
    return issue(served)["token"]


def _keyed(served) -> str:
    register(served, key=FIRST)
    return issue(served)["token"]


# row of C.4's table: what leads there, the key offered, the answer
REFUSED_ROWS = {
    "used_and_another_key": (_used, THIRD, "enrolment_token_used"),
    "used_and_the_key_replaced_since": (_replaced_since, SECOND, "enrolment_token_used"),
    "closed": (_closed, SECOND, "enrolment_token_revoked"),
    "open_and_expired": (_expired, SECOND, "enrolment_token_expired"),
    "open_and_a_dead_key": (_first_is_dead, FIRST, "key_not_acceptable"),
    "open_and_another_node_s_key": (_first_is_node_b_s, FIRST, "key_not_acceptable"),
}


@pytest.mark.parametrize("row", REFUSED_ROWS)
def test_a_refused_row_of_the_table_writes_its_count_alone(served, row: str) -> None:
    make, key, answer = REFUSED_ROWS[row]
    token = make(served)
    before = (tokens_of(served), nodes_of(served), served.rows("SELECT * FROM node_keys ORDER BY key_id"))
    mark = last_number(served)
    assert enrol(served, key, token) == answer
    assert (tokens_of(served), nodes_of(served), served.rows("SELECT * FROM node_keys ORDER BY key_id")) == before
    assert audit_after(served, mark) == [(None, "worker", "enrol", "node-a", "refused", answer)]


@pytest.mark.parametrize(
    "late, answer, state", [(0.5, "enrolment_token_expired", "open"), (0.25, "enrolled", "used")],
    ids=["at_the_expiry", "just_before_it"],
)
def test_the_expiry_is_judged_by_the_clock_within_the_transition(
    served, monkeypatch, late: float, answer: str, state: str
) -> None:
    """The offer comes half a second before the token's expiry, and `late` passes before the judgement."""
    register(served, key=FIRST)
    token = issue(served, expires_hours=1)["token"]
    clock, transition, waited = served.controller.clock, served.ledger.transition, []
    clock.advance(served.rows("SELECT expires_at FROM enrolment_tokens")[0][0] - 0.5 - clock.time())

    def held_up(decide):
        def judged(view):
            if decide.__qualname__.startswith("enrol.") and not waited:
                waited.append(late)
                clock.advance(late)
            return decide(view)

        return transition(judged)

    monkeypatch.setattr(served.ledger, "transition", held_up)
    before, mark = (nodes_of(served), keys_of(served)), last_number(served)
    assert enrol(served, SECOND, token) == answer
    assert waited == [late]
    assert [row[1] for row in tokens_of(served)] == [state]
    if answer == "enrolled":
        assert keys_of(served) == [(FIRST.key_id, 0), (SECOND.key_id, 1)]
        row = ("node:node-a", "worker", "enrol", token_id(token), "accepted", None)
    else:
        assert (nodes_of(served), keys_of(served)) == before
        row = (None, "worker", "enrol", "node-a", "refused", answer)
    assert audit_after(served, mark) == [row]


def test_a_lost_answer_is_repeated_and_changes_nothing(served) -> None:
    token = _used(served)
    before = (tokens_of(served), nodes_of(served), served.rows("SELECT * FROM node_keys ORDER BY key_id"))
    mark = last_number(served)
    served.controller.links["inst-a"] = NodeLink(100, eligible=True, attempt=1, connection=Cut(), installation="inst-a", node="node-a")
    assert enrol(served, SECOND, token) == "enrolled"
    assert (tokens_of(served), nodes_of(served), served.rows("SELECT * FROM node_keys ORDER BY key_id")) == before
    assert audit_after(served, mark) == [("node:node-a", "worker", "enrol", token_id(token), "replayed", None)]
    assert list(served.controller.links) == ["inst-a"]


def test_the_current_key_uses_the_token_and_keeps_the_link(served) -> None:
    token = _keyed(served)
    mark, link = last_number(served), Cut()
    served.controller.links["inst-a"] = NodeLink(100, eligible=True, attempt=1, connection=link, installation="inst-a", node="node-a")
    assert enrol(served, FIRST, token) == "enrolled"
    assert (tokens_of(served), keys_of(served)) == ([("node-a", "used", FIRST.key_id)], [(FIRST.key_id, 1)])
    assert audit_after(served, mark) == [("node:node-a", "worker", "enrol", token_id(token), "accepted", None)]
    assert (list(served.controller.links), link.aborted) == (["inst-a"], 0)


def _unknown(served) -> None:
    pass


def _keyless(served) -> None:
    register(served)


def _keyed_node(served) -> None:
    register(served, key=FIRST)


def _revoked_node(served) -> None:
    register(served, key=FIRST)
    revoked(served)


# the state of the node -> the keys it has afterwards beside the new one
NEW_KEY = {
    "unknown": (_unknown, []),
    "keyless": (_keyless, []),
    "keyed": (_keyed_node, [(FIRST.key_id, 0)]),
    "revoked": (_revoked_node, [(FIRST.key_id, 0)]),
}


@pytest.mark.parametrize("state", NEW_KEY)
def test_a_new_key_becomes_the_current_one(served, state: str) -> None:
    make, dead = NEW_KEY[state]
    make(served)
    token = issue(served)["token"]
    mark = last_number(served)
    assert enrol(served, SECOND, token) == "enrolled"
    assert tokens_of(served) == [("node-a", "used", SECOND.key_id)]
    assert nodes_of(served) == [("node-a", "inst-a", None)]
    assert keys_of(served) == [*dead, (SECOND.key_id, 1)]
    assert audit_after(served, mark) == [("node:node-a", "worker", "enrol", token_id(token), "accepted", None)]
    assert served.consistent() == []


# ---- the order of the refusals --------------------------------------------------------------------


class _AsClaimed:
    """A key that claims one key and signs as another."""

    def __init__(self, claimed, signer) -> None:
        self.key_id, self.public_key, self.sign_enrol = claimed.key_id, claimed.public_key, signer.sign_enrol


class _Offered:
    """A key whose `join` names another than it offers."""

    def __init__(self, named, offered) -> None:
        self.key_id, self.public_key, self.sign_enrol = named.key_id, offered.public_key, offered.sign_enrol


@pytest.mark.parametrize(
    "key",
    [_AsClaimed(SECOND, THIRD), _Offered(THIRD, SECOND), _AsClaimed(type("K", (), {
        "key_id": SECOND.key_id, "public_key": "ff" * 32,
    }), SECOND)],
    ids=["another_s_signature", "not_the_key_the_join_named", "no_key"],
)
def test_the_signature_is_judged_first(served, key) -> None:
    token = _closed(served)
    assert enrol(served, key, token) == "bad_proof"
    assert enrol(served, key, "no token") == "bad_proof"


def _wrong_secret(token: str) -> str:
    return token[:-1] + ("0" if token[-1] != "0" else "1")


@pytest.mark.parametrize(
    "change",
    [
        lambda served, token: "",
        lambda served, token: _wrong_secret(token),
        lambda served, token: token.replace("rdc_n_", "rdc_t_"),
        lambda served, token: token.replace(token_id(token), "0" * 32),
        lambda served, token: issue(served, "node-b")["token"],
    ],
    ids=["empty", "wrong_secret", "an_api_token_s_shape", "an_unknown_id", "another_node_s"],
)
def test_a_token_that_is_not_the_name_s_is_invalid_whatever_else_holds(served, change) -> None:
    token = _keyed(served)
    presented = change(served, token)
    stopped(served)
    # another identity and a dead key would each be refused too, later
    assert enrol(served, SECOND, presented, identity="inst-z") == "enrolment_token_invalid"


def test_under_the_stop_enrol_is_refused_and_the_token_stays_open(served) -> None:
    token = _keyed(served)
    register(served, "node-b", "inst-b")
    other = issue(served, "node-b")["token"]
    stopped(served)
    before = (tokens_of(served), nodes_of(served), served.rows("SELECT * FROM node_keys"))
    assert enrol(served, SECOND, token) == "stopped"
    assert enrol(served, SECOND, token, identity="inst-z") == "stopped"  # before the registration is judged
    assert served.ask("register", node="node-b", identity="inst-b", public_key=THIRD.public_key) == refused(
        "stopped", 503
    )
    assert (tokens_of(served), nodes_of(served), served.rows("SELECT * FROM node_keys")) == before
    assert other and [state for _, state, _ in tokens_of(served)] == ["open", "open"]


@pytest.mark.parametrize("make", [_keyed, _used, _closed], ids=["open", "used", "closed"])
def test_the_registration_is_judged_before_the_token_s_state(served, make) -> None:
    token = make(served)
    register(served, "node-b", "inst-b")
    assert enrol(served, SECOND, token, identity="inst-z") == "node_registered"
    for_a_new_name = issue(served, "node-c")["token"]
    issue(served, "node-c")  # closes it
    assert enrol(served, THIRD, for_a_new_name, "node-c", "inst-b") == "identity_registered"
    assert [name for name, _, _ in nodes_of(served)] == ["node-a", "node-b"]


@pytest.mark.parametrize(
    "make, answer", [(_closed, "enrolment_token_revoked"), (_expired, "enrolment_token_expired")],
    ids=["closed", "expired"],
)
def test_the_token_s_state_is_judged_before_the_key(served, make, answer: str) -> None:
    register(served, "node-b", "inst-b", key=SECOND)
    assert enrol(served, SECOND, make(served)) == answer


# ---- a dead key, and the link of a changed key ----------------------------------------------------


@pytest.mark.parametrize("mode", ["none", "key"])
def test_a_dead_key_opens_no_link(served, mode: str) -> None:
    served.controller.node_auth = "none"
    token = _keyed(served)
    served.controller.node_auth = mode
    assert enrol(served, SECOND, token) == "enrolled"

    async def dial() -> None:
        async with listening(served) as url, transport.dial(url) as worker:
            await said(worker, stage1(key=FIRST))
            assert await heard(worker) == ("closed", "node_key_not_current")

    asyncio.run(dial())


async def _proceeded(worker, key=None, name: str = "node-a", identity: str = "inst-a") -> None:
    message = stage1(name, identity, key)
    await said(worker, message)
    answer = await heard(worker)
    if answer.type == "challenge":
        asked = codec.canonical_dumps({"type": "challenge", **answer.fields}).decode()
        await said(worker, played.proof(asked, message, key))
        answer = await heard(worker)
    assert answer.type == "proceed", answer


def _hello() -> str:
    return manifests.hello(name="node-a", identity="inst-a", catalogue=None, generation=None)


async def test_a_replacement_cuts_the_node_s_live_link(served) -> None:
    register_line = {"verb": "register", "node": "node-a", "identity": "inst-a", "public_key": FIRST.public_key}
    assert (await served.admin.handle(socket_line.line(register_line)))["ok"]
    token = issue(served)["token"]
    async with listening(served) as url, transport.dial(url) as old:
        await _proceeded(old, FIRST)
        await said(old, _hello())
        assert (await heard(old)).type == "welcome"
        await wait_for_event_async(lambda: "inst-a" in served.controller.links or None, what="the link")
        assert await enrolled(url, "node-a", "inst-a", SECOND, token) == "enrolled"
        assert served.controller.links == {}
        while not isinstance(ended := await heard(old), tuple):
            pass  # what was queued on the link before it was cut
        assert ended == ("closed", "")
    assert served.rows("SELECT node, cause FROM node_disconnects") == [("node-a", "closed")]


@pytest.mark.parametrize("before", [FIRST, None], ids=["a_replaced_key", "a_first_key"])
async def test_an_admission_waiting_for_the_ledger_fails(served, before) -> None:
    more = {} if before is None else {"public_key": before.public_key}
    line = {"verb": "register", "node": "node-a", "identity": "inst-a", **more}
    assert (await served.admin.handle(socket_line.line(line)))["ok"]
    token = issue(served)["token"]
    async with listening(served) as url, transport.dial(url) as old:
        await _proceeded(old, before)
        assert await enrolled(url, "node-a", "inst-a", SECOND, token) == "enrolled"
        await said(old, _hello())
        assert await heard(old) == ("closed", "node_key_not_current")
    assert served.controller.links == {} and served.rows("SELECT * FROM connection_attempts") == []


def stale_frame_after_a_replacement(served) -> tuple[str, int]:
    """node-a's link is up with a sent assignment, its key is replaced by `enrol`, and then the
    `accepted` of that link is taken: the assignment's delivery and how often the link was cut."""
    register(served, key=FIRST)
    assignment = served.assign(delivery="sent")
    connection = Cut()
    served.controller.links["inst-a"] = NodeLink(100, eligible=True, attempt=1, connection=connection, installation="inst-a", node="node-a")
    assert enrol(served, SECOND, issue(served)["token"]) == "enrolled"
    frame = frames.encode_frame(
        "accepted", link=100, attempt=1, number=1, run="run-1", epoch=1, assignment=assignment
    ).decode()
    links.receive(served.controller, served.ledger, "node-a", "inst-a", frame)
    return served.rows("SELECT delivery FROM assignments")[0][0], connection.aborted


def test_frames_of_the_ended_link_are_stale(served) -> None:
    assert stale_frame_after_a_replacement(served) == ("sent", 1)


# ---- one transition -------------------------------------------------------------------------------


async def test_two_enrols_with_one_token_give_one_new_key(served) -> None:
    token = issue(served)["token"]
    async with listening(served) as url:
        answers = await asyncio.gather(
            enrolled(url, "node-a", "inst-a", FIRST, token), enrolled(url, "node-a", "inst-a", SECOND, token)
        )
    assert sorted(answers) == ["enrolled", "enrolment_token_used"]
    won = FIRST if answers[0] == "enrolled" else SECOND
    assert served.rows("SELECT key_id, current FROM node_keys") == [(won.key_id, 1)]
    assert tokens_of(served) == [("node-a", "used", won.key_id)]


def test_the_controller_starts_again_after_each_kind_of_write(served, short) -> None:  # noqa: F811
    token = _used(served)
    assert enrol(served, SECOND, token) == "enrolled"  # replayed
    issue(served, "node-c")
    issue(served, "node-c")
    with contextlib.closing(served.conn):
        assert served.consistent() == []
    assert_starts_again(served.path, short)
