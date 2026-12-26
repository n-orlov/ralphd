"""One judgement of a presented credential (PRD B.3), and authority that holds at the commit (B.4).

The admin interface runs in this process on a real catalogue and ledger with `auth` `token`; tokens are
made and revoked by the ledger's own writes, and time is the fake clock. A revocation or an expiry is
put between a line's authentication and its transition by wrapping the authentication.
"""

from __future__ import annotations

import itertools

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist import admin
from ralphd.dist.controller import (
    admin_server,
    audit,
    commands,
    credentials,
    first_admin,
    start,
    tokens,
)
from ralphd.dist.controller.controller import NodeLink
from ralphd.dist.controller.ledger import Decision
from ralphd.dist.protocol import codec
from ralphd.dist.protocol import line as wire
from tests.component.distributed.test_dist_admin import Served, refused, short  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_commands_controller import commanding  # noqa: F401 - fixtures

pytestmark = pytest.mark.component

TWO_DAYS = 2 * 24 * 60 * 60
SECRET = "1" * 64
_serial = itertools.count(1)


@pytest.fixture
def served(short):
    served = Served(short)
    served.controller.auth = "token"
    yield served
    served.conn.close()


def register_as_local(world) -> None:
    """The node `node-a`, registered before the interface asks for credentials."""
    world.controller.auth = "none"
    world.register()
    world.controller.auth = "token"


def token(world, role: str = "admin") -> str:
    """A new token of `role` that lives one day, made by the ledger's own write."""
    ident = f"mint-{next(_serial)}"
    given = tokens.shape({"name": ident, "role": role, "expires_days": 1})
    request = audit.Request(
        audit.LOCAL, "api", "token_create", ident, codec.canonical_dumps(given), ident, given=given
    )
    return tokens.create(world.controller, world.ledger, request)["token"]


def id_of(presented: str) -> str:
    return presented.split("_")[3]


def revoke(world, presented: str) -> None:
    ident = f"revoke-{next(_serial)}"
    request = audit.Request(audit.LOCAL, "api", "token_revoke", id_of(presented), request_id=ident)
    tokens.revoke(world.controller, world.ledger, request)


def end(world, presented: str, how: str) -> None:
    """Revoke the token, or move the clock past its expiry."""
    if how == "revoked":
        revoke(world, presented)
    else:
        world.controller.clock.advance(TWO_DAYS)


def ask(world, presented: str | None, verb: str, ident: str | None = None, **args) -> dict:
    if ident is None and verb in wire.WRITE_VERBS:
        ident = f"line-{next(_serial)}"
    return world.raw(wire.encode_line(verb, args, token=presented, request_id=ident))


def judge(world, presented: credentials.Presented, auth: str = "token") -> audit.Principal:
    return world.ledger.read(
        lambda view: credentials.judge(view, presented, auth=auth, now=world.controller.clock.time())
    )


def judged(world, presented: credentials.Presented, auth: str = "token") -> tuple[str, int]:
    with pytest.raises(admin.Refused) as found:
        judge(world, presented, auth)
    return found.value.reason, admin.STATUS[found.value.reason]


def wrong_secret(presented: str) -> str:
    head = presented.rsplit("_", 1)[0]
    return f"{head}_{SECRET}"


def foreign(world) -> str:
    """A token that names another controller and whose digest this catalogue holds."""
    made = tokens.mint("f" * 32)
    now = int(world.controller.clock.time())
    world.ledger.transition(lambda view: Decision([tokens.row_of(
        view, made, name="elsewhere", role="admin", actions=None, creator="local",
        created_at=now, expires_at=now + TWO_DAYS * 10,
    )]))
    return made.token


# -- (1) one judgement ---------------------------------------------------------------------------------


@pytest.mark.parametrize("headers", [
    ["Bearer a", "Bearer a"], ["Basic dXNlcjpw"], ["Bearer "], ["Bearer"], ["token"], [""],
], ids=["two", "another_scheme", "no_token", "scheme_alone", "no_scheme", "empty"])
def test_headers_that_are_not_one_bearer_token_are_a_bad_shape(served, headers) -> None:
    for auth in ("token", "none"):
        assert judged(served, credentials.from_headers(headers), auth) == ("bad_credential_shape", 400)


def test_no_credential_is_required_or_is_local_s(served) -> None:
    for presented in (credentials.from_line(None), credentials.from_headers([])):
        assert judged(served, presented) == ("credential_required", 401)
        assert judge(served, presented, "none") == audit.LOCAL


def test_a_token_is_its_principal_on_both_interfaces(served) -> None:
    made = token(served, "operator")
    for presented in (credentials.from_line(made), credentials.from_headers([f"Bearer {made}"]),
                      credentials.from_headers([f"bearer {made}"])):
        found = judge(served, presented)
        assert (found.id, found.role, found.by_token) == (id_of(made), "operator", True)
        assert judged(served, presented, "none") == ("bad_credential_shape", 400)


def test_what_is_not_valid_is_told_apart_only_once_its_secret_matched(served) -> None:
    good, gone, old = token(served), token(served), token(served)
    other = foreign(served)
    revoke(served, gone)
    unknown = f"rdc_t_{served.id}_{'0' * 32}_{SECRET}"
    for presented in ("", "no token at all", unknown, wrong_secret(good), wrong_secret(gone), wrong_secret(other)):
        assert judged(served, credentials.from_line(presented)) == ("invalid", 401), presented
    assert judged(served, credentials.from_line(gone)) == ("revoked", 401)
    assert judged(served, credentials.from_line(other)) == ("wrong_controller", 401)
    served.controller.clock.advance(TWO_DAYS)
    assert judged(served, credentials.from_line(old)) == ("expired", 401)
    assert judged(served, credentials.from_line(wrong_secret(old))) == ("invalid", 401)


@pytest.mark.parametrize("what", ["none", "malformed", "invalid", "expired", "revoked", "wrong_controller"])
def test_the_socket_answers_each_failure_and_counts_it_for_nobody(served, what: str) -> None:
    made = token(served)
    reason, status = {
        "none": ("credential_required", 401), "malformed": ("invalid", 401), "invalid": ("invalid", 401),
        "expired": ("expired", 401), "revoked": ("revoked", 401), "wrong_controller": ("wrong_controller", 401),
    }[what]
    presented = {
        "none": None, "malformed": "Bearer " + made, "invalid": wrong_secret(made), "expired": made,
        "revoked": made, "wrong_controller": foreign(served),
    }[what]
    if what in ("expired", "revoked"):
        end(served, made, what)
    before = served.rows("SELECT number FROM audit_log")

    assert ask(served, presented, "submit", run="run-1", payload={}) == refused(reason, status)
    assert ask(served, presented, "runs") == refused(reason, status)

    assert served.rows("SELECT job_id FROM jobs") == []
    assert served.rows(
        f"SELECT principal, action, outcome, reason FROM audit_log WHERE number > {len(before)} ORDER BY number"
    ) == [(None, "submit", "refused", reason), (None, "runs", "refused", reason)]


def test_a_line_the_codec_refuses_is_not_local_s_under_auth_token(served) -> None:
    assert served.raw(b'{"verb":"submit","run":"run-1"}') == refused("bad_request", 400)
    assert served.raw(b'{"verb":"runs","run":"run-1"}') == refused("bad_request", 400)
    assert served.rows("SELECT principal, action, outcome, reason FROM audit_log ORDER BY number") == [
        (None, "submit", "refused", "bad_request"), (None, "runs", "refused", "bad_request"),
    ]


def test_a_start_gives_the_interface_the_configured_mode(short) -> None:
    start.init_catalogue(str(short / "catalogue.db"))
    secrets = short / "secrets"
    secrets.mkdir(mode=0o700)
    config = short / "controller.json"
    config.write_bytes(codec.canonical_dumps({
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": str(short / "catalogue.db"),
        "admin_socket": str(short / "admin.sock"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
        "auth": "token", "node_auth": "none", first_admin.KEY: str(secrets / "first-admin"),
    }))
    replies: list[dict] = []

    async def serve(controller, configured, ledger) -> None:
        interface = admin_server.Admin(controller, ledger, catalogue=configured["catalogue"])
        first = (secrets / "first-admin").read_text().strip()
        replies.append(await interface.handle(wire.encode_line("runs", {})))
        replies.append(await interface.handle(wire.encode_line("runs", {}, token=first)))

    assert start.main([str(config)], serve=serve) == 0
    assert replies == [refused("credential_required", 401), {"ok": True, "items": [], "cursor": None}]


# -- (2) authority at the commit ------------------------------------------------------------------------

WRITES = {
    "register": {"node": "node-b", "identity": "inst-b"},
    "submit": {"run": "run-9", "payload": {}},
    "resume": {"run": "run-1"},
    "command": {"run": "run-1", "kind": "note", "arguments": {}},
    "abort": {"run": "run-1"},
    "backup": {},
}
READS = {
    "runs": {}, "jobs": {}, "assignments": {}, "events": {"run": "run-1"}, "nodes": {}, "catalogue": {},
}
KEPT = ("audit_log", "catalogue_meta")  # the refusal's row, and the generation its commit raises


def contents(world) -> dict[str, list]:
    tables = [name for (name,) in world.rows("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return {name: world.rows(f"SELECT * FROM {name}") for name in tables if name not in KEPT}


def between(world, monkeypatch, presented: str, how: str) -> list:
    """From now on the token ends right after each line's authentication: returns, once it has, the
    catalogue's contents and the number of audit rows as they then stood."""
    stood: list = []
    real = admin_server.Admin._authenticate

    def authenticate(interface, asked):
        principal = real(interface, asked)
        end(world, presented, how)
        stood.extend([contents(world), len(world.rows("SELECT number FROM audit_log"))])
        return principal

    monkeypatch.setattr(admin_server.Admin, "_authenticate", authenticate)
    return stood


def assert_refused_with_its_row_alone(world, stood: list, presented: str, action: str, how: str) -> None:
    before, rows = stood
    assert contents(world) == before
    assert world.rows(
        f"SELECT principal, action, outcome, reason FROM audit_log WHERE number > {rows}"
    ) == [(id_of(presented), action, "refused", how)]


def arguments_of(world, verb: str, table: dict) -> dict:
    return {"path": str(world.directory / "copy.db")} if verb == "backup" else table[verb]


@pytest.mark.parametrize("how", ["revoked", "expired"])
@pytest.mark.parametrize("verb", list(WRITES))
def test_a_new_write_whose_token_ended_commits_its_refusal_alone(served, monkeypatch, verb: str, how: str) -> None:
    register_as_local(served)
    served.controller.links["node-a"] = link = NodeLink(1, True)
    made = token(served)
    stood = between(served, monkeypatch, made, how)

    reply = ask(served, made, verb, **arguments_of(served, verb, WRITES))

    if verb in ("command", "abort"):  # offered to nobody under `auth` `token`: refused right after the policy
        assert reply == refused("command_unavailable", 503)
        before, rows = stood
        assert contents(served) == before
        assert served.rows(
            f"SELECT principal, outcome, reason FROM audit_log WHERE number > {rows}"
        ) == [(id_of(made), "refused", "command_unavailable")]
    else:
        assert reply == refused(how, 401)
        assert_refused_with_its_row_alone(served, stood, made, verb, how)
    assert link.outbox.empty() and not (served.directory / "copy.db").exists()


@pytest.mark.parametrize("how", ["revoked", "expired"])
@pytest.mark.parametrize("verb", ["register", "submit", "backup"])
def test_a_replay_whose_token_ended_is_not_told_the_outcome(served, monkeypatch, verb: str, how: str) -> None:
    made = token(served)
    args = arguments_of(served, verb, WRITES)
    assert ask(served, made, verb, "again", **args)["ok"]
    stood = between(served, monkeypatch, made, how)

    assert ask(served, made, verb, "again", **args) == refused(how, 401)

    assert_refused_with_its_row_alone(served, stood, made, verb, how)


@pytest.mark.parametrize("how", ["revoked", "expired"])
@pytest.mark.parametrize("verb", list(READS))
def test_a_read_whose_token_ended_before_its_snapshot_contacts_no_worker(
    served, monkeypatch, verb: str, how: str
) -> None:
    register_as_local(served)
    served.controller.links["node-a"] = link = NodeLink(1, True)
    made = token(served, "viewer")
    assert ask(served, made, verb, **READS[verb])["ok"]
    stood = between(served, monkeypatch, made, how)

    assert ask(served, made, verb, **READS[verb]) == refused(how, 401)

    assert_refused_with_its_row_alone(served, stood, made, verb, how)
    assert link.outbox.empty()


@pytest.mark.parametrize("how", ["revoked", "expired"])
def test_the_expiry_and_revocation_leave_local_alone(served, how: str) -> None:
    served.controller.auth = "none"
    end(served, token(served), how)
    assert ask(served, None, "submit", run="run-1", payload={})["ok"]


# the order of judgement (B.2) for a token's principal, one node per pair of neighbouring refusals


def test_the_credential_is_judged_before_the_policy_and_the_shape(served) -> None:
    bad = wrong_secret(token(served))
    assert ask(served, bad, "no-such-verb") == refused("invalid", 401)
    assert ask(served, bad, "command", run="run-1", kind="shout", arguments={}) == refused("invalid", 401)
    viewer = token(served, "viewer")
    assert ask(served, viewer, "submit", run="run-1", payload={}) == refused("not_allowed", 403)
    assert ask(served, viewer, "submit", run="not a run id", payload=1) == refused("not_allowed", 403)


@pytest.mark.parametrize("verb, args, reason", [
    ("submit", {"run": "no/run", "payload": {}}, "bad_run"),
    ("runs", {"run": "run-1"}, "bad_request"),
], ids=["write", "read"])
def test_the_shape_is_judged_before_the_credential_again(served, monkeypatch, verb, args, reason) -> None:
    made = token(served)
    between(served, monkeypatch, made, "revoked")
    assert ask(served, made, verb, **args) == refused(reason, 400)


def test_the_credential_again_is_judged_before_the_request_id(served, monkeypatch) -> None:
    assert ask(served, token(served), "submit", "taken", run="run-1", payload={})["ok"]
    made = token(served)
    between(served, monkeypatch, made, "revoked")
    assert ask(served, made, "submit", "taken", run="run-2", payload={}) == refused("revoked", 401)


def test_the_credential_again_is_judged_before_a_read_s_own_rules(served, monkeypatch) -> None:
    made = token(served)
    assert ask(served, made, "events") == refused("run_required", 400)
    between(served, monkeypatch, made, "revoked")
    assert ask(served, made, "events") == refused("revoked", 401)


# -- (3) what was bound is still delivered ----------------------------------------------------------------


@pytest.mark.parametrize("how", ["revoked", "expired"])
async def test_a_command_bound_before_its_token_ended_is_delivered_once(commanding, monkeypatch, how: str) -> None:
    made = token(commanding)
    # this world's catalogue id has no token's shape, so the principal is made here, as `judge` would
    by = audit.Principal(id_of(made), "ops", "admin", by_token=True)
    await commanding.connect()
    send = commands.hand_out

    def ended_first(controller, ledger, command) -> None:
        commanding.disconnect()  # nothing was sent for it yet
        end(commanding, made, how)

    monkeypatch.setattr(commands, "hand_out", ended_first)
    commands.request(commanding.controller, commanding.ledger, "c-1", "run-1", "note", "{}", principal=by)
    monkeypatch.setattr(commands, "hand_out", send)

    assert [kind for kind in await commanding.connect() if kind[0] == "command"] == [("command", "c-1")]
    assert commanding.sent() == []
    # a retry is another request, which the token no longer makes
    with pytest.raises(admin.Refused, match=how):
        commands.request(commanding.controller, commanding.ledger, "c-1", "run-1", "note", "{}", principal=by)
    assert commanding.audited()[-1] == ("note", "refused", how)
    assert commanding.result()
    commanding.disconnect()
    assert [kind for kind in await commanding.connect() if kind[0] == "command"] == []
