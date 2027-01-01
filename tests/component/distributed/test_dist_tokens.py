"""B.5: API tokens, their storage, delegation and revocation, at the ledger's own transitions.

The requests are built as an interface builds them, by a principal that `match` found in the catalogue
or by `local`; no interface offers the token writes yet.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist import admin
from ralphd.dist.controller import audit, policy, start, tokens
from ralphd.dist.protocol import codec
from ralphd.dist.store import listing, schema2
from tests.component.distributed.test_dist_admin import Served, served, short  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_under_the_stop import assert_starts_again
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

SHAPE = re.compile(r"rdc_t_([0-9a-f]{32})_([0-9a-f]{32})_([0-9a-f]{64})\Z")
DAY = 24 * 60 * 60


class Tokens:
    """The token writes over one served catalogue, each with a new request id unless one is given."""

    def __init__(self, served: Served) -> None:  # noqa: F811
        self.served = served
        self.asked = 0

    def request(self, action, target, given, *, by=audit.LOCAL, ident=None) -> audit.Request:
        self.asked += 1
        return audit.Request(
            by, "api", action, target, codec.canonical_dumps(given), ident or f"t-{self.asked}", given=given
        )

    def create(self, name="ops", role="operator", *, by=audit.LOCAL, ident=None, **more) -> dict:
        given = tokens.shape({"name": name, "role": role, **more})
        request = self.request("token_create", name, given, by=by, ident=ident)
        return tokens.create(self.served.controller, self.served.ledger, request)

    def revoke(self, token_id, *, by=audit.LOCAL, ident=None) -> dict:
        request = self.request("token_revoke", token_id, {}, by=by, ident=ident)
        return tokens.revoke(self.served.controller, self.served.ledger, request)

    def match(self, token) -> tokens.Stored | None:
        return self.served.ledger.read(lambda view: tokens.match(view, token))

    def listed(self, **page) -> listing.Page:
        return self.served.ledger.read(lambda view: listing.list_page(view, "tokens", **page))


@pytest.fixture
def made(served):  # noqa: F811
    return Tokens(served)


def refusal(call) -> str:
    with pytest.raises(admin.Refused) as refused:
        call()
    return refused.value.reason


def starts_again(made: Tokens) -> None:
    assert made.served.consistent() == []
    assert_starts_again(made.served.path, made.served.directory)


def test_a_token_is_of_its_shape_and_the_catalogue_holds_its_digest_alone(made):
    token = made.create()["token"]
    catalogue, token_id, secret = SHAPE.match(token).groups()
    assert catalogue == made.served.id
    assert made.served.rows("SELECT token_id, token_sha256 FROM api_tokens") == [
        (token_id, hashlib.sha256(token.encode()).hexdigest())
    ]
    files = [p for p in Path(made.served.directory).iterdir() if p.name.startswith("catalogue.db")]
    held = b"".join(p.read_bytes() for p in files if p.is_file())
    assert token_id.encode() in held  # the search does see the row
    assert secret.encode() not in held and bytes.fromhex(secret) not in held
    second = made.create(name="other")["token"]
    assert SHAPE.match(second).group(3) != secret


def test_a_token_is_found_by_its_id_and_its_whole_digest(made, monkeypatch):
    token = made.create()["token"]
    compared = []
    real = tokens.hmac.compare_digest
    monkeypatch.setattr(tokens.hmac, "compare_digest", lambda a, b: compared.append((a, b)) or real(a, b))
    found = made.match(token)
    assert (found.name, found.role, found.actions, found.revoked_at) == ("ops", "operator", None, None)
    assert found.principal == audit.Principal(found.token_id, "ops", "operator")
    assert found.controller_id == made.served.id
    assert compared == [(tokens.sha256(token), tokens.sha256(token))]
    catalogue, token_id, secret = SHAPE.match(token).groups()
    other = secret[:-1] + ("0" if secret[-1] != "0" else "1")
    for presented in (
        f"rdc_t_{catalogue}_{token_id}_{other}",
        f"rdc_t_{'0' * 32}_{token_id}_{secret}",  # the digest is of the whole token
        f"rdc_t_{catalogue}_{'0' * 32}_{secret}",
        f"rdc_n_{catalogue}_{token_id}_{secret}",
        token + "0", token[:-1], token + "\n", "",
    ):
        assert made.match(presented) is None, presented


def test_creation_records_the_role_the_narrowing_the_expiry_and_the_creator(made):
    now = int(made.served.controller.clock.time())
    first = made.create(name="a", role="admin")
    second = made.create(name="b", role="viewer", actions=["whoami", "runs", "runs"], expires_days=7,
                         by=made.match(first["token"]).principal)
    assert made.served.rows(
        "SELECT name, role, actions, creator, created_at, expires_at - created_at, revoked_at FROM api_tokens"
        " ORDER BY created_generation"
    ) == [
        ("a", "admin", None, "local", now, 90 * DAY, None),
        ("b", "viewer", '["runs","whoami"]', first["id"], now, 7 * DAY, None),
    ]
    assert second["expires_at"].endswith("+00:00") and second["expires_at"] > "2"
    assert made.match(second["token"]).actions == {"runs", "whoami"}
    assert made.served.rows(
        "SELECT principal, interface, action, target, outcome, state FROM audit_log ORDER BY number"
    ) == [
        ("local", "api", "token_create", "a", "accepted", "final"),
        (first["id"], "api", "token_create", "b", "accepted", "final"),
    ]


def test_a_name_is_unique_among_unrevoked_tokens(made):
    first = made.create()
    assert refusal(lambda: made.create()) == "token_name_taken"
    assert refusal(lambda: made.create(role="viewer")) == "token_name_taken"
    made.served.controller.clock.advance(400 * DAY)  # an expired token keeps its name
    assert refusal(lambda: made.create()) == "token_name_taken"
    made.revoke(first["id"])
    assert made.create()["id"] != first["id"]


@pytest.mark.parametrize("arguments", [
    {"role": "viewer"}, {"name": "a"}, {"name": "a", "role": "viewer", "more": 1},
    {"name": "", "role": "viewer"}, {"name": 1, "role": "viewer"}, {"name": "n" * 256, "role": "viewer"},
    {"name": "é" * 128, "role": "viewer"}, {"name": "x rdc_t_abc", "role": "viewer"},
    {"name": "a", "role": "root"}, {"name": "a", "role": None},
    {"name": "a", "role": "viewer", "actions": "runs"}, {"name": "a", "role": "viewer", "actions": [1]},
    {"name": "a", "role": "viewer", "expires_days": 0}, {"name": "a", "role": "viewer", "expires_days": True},
    {"name": "a", "role": "viewer", "expires_days": "7"},
], ids=repr)
def test_arguments_of_another_shape_are_refused(arguments):
    assert refusal(lambda: tokens.shape(arguments)) == "bad_request"


def test_a_name_of_255_bytes_is_taken():
    arguments = {"name": "é" * 127 + "n", "role": "viewer", "actions": [], "expires_days": 1}
    assert tokens.shape(arguments) == arguments


@pytest.mark.parametrize("role, action", [
    ("viewer", "submit"), ("operator", "token_create"), ("admin", "delete"), ("admin", "healthz"),
    ("admin", "no-such-action"),
])
def test_a_narrowing_member_the_role_lacks_is_refused(made, role, action):
    assert refusal(lambda: made.create(role=role, actions=[action])) == "bad_request"
    assert made.served.rows("SELECT * FROM api_tokens") == []
    assert made.served.audited() == [("token_create", "refused", "bad_request")]


@pytest.mark.parametrize("default, longest", [(90, 365), (3, 5)])
def test_the_default_and_the_longest_life_are_the_controllers(made, default, longest):
    made.served.controller.token_default_days = default
    made.served.controller.token_max_days = longest
    made.create(name="default")
    made.create(name="longest", expires_days=longest)
    assert refusal(lambda: made.create(name="over", expires_days=longest + 1)) == "bad_request"
    assert made.served.rows("SELECT name, (expires_at - created_at) / 86400 FROM api_tokens ORDER BY name") == [
        ("default", default), ("longest", longest),
    ]


def test_a_retry_of_a_creation_has_no_secret_and_a_listing_neither_secret_nor_hash(made):
    first = made.create(ident="c-1")
    again = made.create(ident="c-1")
    assert again == {key: first[key] for key in ("id", "name", "expires_at")} and set(first) == {*again, "token"}
    assert refusal(lambda: made.create(ident="c-1", role="viewer")) == "command_id_reused"
    other = audit.Principal("bootstrap", "bootstrap", "admin")
    assert refusal(lambda: made.create(ident="c-1", by=other)) == "command_id_reused"
    assert len(made.served.rows("SELECT * FROM api_tokens")) == 1
    assert [row[1] for row in made.served.audited()] == ["accepted", "replayed", "refused", "refused"]

    made.create(name="second")
    page = made.listed(limit=1)
    rest = made.listed(limit=1, cursor=page.next_cursor)
    assert [one["name"] for one in (*page.items, *rest.items)] == ["ops", "second"] and rest.next_cursor is None
    secret = first["token"].rsplit("_", 1)[1]
    shown = repr((page, rest, again))
    assert secret not in shown and tokens.sha256(first["token"]) not in shown
    assert not {"token", "token_sha256"} & set(page.items[0])
    # nor does the binding or the log hold either
    held = repr(made.served.rows("SELECT * FROM request_bindings") + made.served.rows("SELECT * FROM audit_log"))
    assert secret not in held and tokens.sha256(first["token"]) not in held


# (the creator's role, its narrowing), (the role asked, its narrowing), whether it is granted
DELEGATIONS = [
    (("admin", None), ("admin", None), True),
    (("admin", None), ("viewer", None), True),
    (("operator", None), ("operator", None), True),
    (("operator", None), ("admin", None), False),
    (("operator", None), ("admin", ["submit"]), True),  # of the admin's role, one action the creator has
    (("operator", None), ("admin", ["backup"]), False),
    (("viewer", None), ("operator", None), False),
    (("admin", ["token_create"]), ("viewer", None), False),
    (("admin", ["token_create"]), ("admin", None), False),
    (("admin", ["token_create"]), ("admin", ["token_create"]), True),
    (("admin", ["token_create"]), ("admin", ["token_create", "token_revoke"]), False),
    (("admin", ["token_create", *sorted(policy.grants("viewer"))]), ("viewer", None), True),
    (("admin", ["token_create", *sorted(policy.grants("viewer") - {"logs"})]), ("viewer", None), False),
    (("admin", ["token_create"]), ("viewer", []), True),
]


@pytest.mark.parametrize("creator, asked, granted", DELEGATIONS, ids=repr)
def test_a_creator_grants_only_actions_it_has(made, creator, asked, granted):
    role, actions = creator
    more = {} if actions is None else {"actions": actions}
    by = made.match(made.create(name="creator", role=role, **more)["token"]).principal
    role, actions = asked
    more = {} if actions is None else {"actions": actions}
    if granted:
        assert made.create(name="granted", role=role, by=by, **more)["token"]
    else:
        assert refusal(lambda: made.create(name="granted", role=role, by=by, **more)) == "not_allowed"
    assert len(made.served.rows("SELECT * FROM api_tokens")) == 1 + granted


def test_a_narrowed_principal_may_do_what_it_names_and_what_needs_no_role():
    narrowed = audit.Principal("t", "t", "admin", frozenset({"runs"}))
    assert {action for action in policy.ACTIONS if policy.allowed(narrowed, action)} == {"runs", "healthz", "meta"}
    assert policy.grants("admin") == {
        action for action, role in policy.ACTIONS.items() if role is not None
    } - policy.RESERVED
    assert policy.grants("viewer", ["submit", "runs"]) == {"runs"}


def test_revoking_is_final_and_keeps_the_id(made):
    first = made.create(role="admin")
    by = made.match(first["token"]).principal
    at = int(made.served.controller.clock.time())
    ended = made.revoke(first["id"], by=by, ident="r-1")  # the last admin token, by itself
    assert set(ended) == {"id", "revoked_at"} and ended["id"] == first["id"]
    assert made.match(first["token"]).revoked_at == at
    made.served.controller.clock.advance(60)
    # the token that asked is gone, so its retry is not told the outcome (B.4)
    assert refusal(lambda: made.revoke(first["id"], by=by, ident="r-1")) == "revoked"
    assert made.revoke(first["id"], ident="r-2") == ended  # a second revocation moves nothing
    assert made.revoke(first["id"], ident="r-2") == ended  # and its retry answers the same
    assert made.served.rows("SELECT token_id, revoked_at FROM api_tokens") == [(first["id"], at)]
    assert made.create(role="admin")["id"] != first["id"]
    assert refusal(lambda: made.revoke("0" * 32)) == "token_not_found"
    assert made.served.audited()[-1] == ("token_revoke", "refused", "token_not_found")
    starts_again(made)


def test_the_writes_commit_under_the_stop_and_a_start_follows_each(made):
    before = made.create(name="before", role="admin")
    starts_again(made)
    made.create(name="replayed", ident="c-1")
    made.create(name="replayed", ident="c-1")
    starts_again(made)
    made.served.stop()
    under = made.create(name="under", ident="c-2")
    assert under["token"] and made.create(name="under", ident="c-2")["id"] == under["id"]
    starts_again(made)
    for token in (before, under):
        made.revoke(token["id"], ident=f"r-{token['name']}")
        assert made.match(token["token"]).revoked_at is not None
        starts_again(made)
    made.revoke(before["id"], ident="r-before")
    starts_again(made)
    assert {row[0] for row in made.served.rows("SELECT role FROM api_tokens")} <= set(schema2.ROLES)


def _configured(directory: Path, **keys) -> str:
    config = directory / "controller.json"
    config.write_bytes(codec.canonical_dumps({
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": str(directory / "catalogue.db"), **journalled.directories(str(directory / "catalogue.db")),
        "admin_socket": str(directory / "admin.sock"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
        "auth": "none", "node_auth": "none", **keys,
    }))
    return str(config)


@pytest.mark.parametrize("keys, expected", [
    ({}, (90, 365)),
    ({"token_default_days": 3, "token_max_days": 5}, (3, 5)),
    ({"token_max_days": 30}, (30, 30)),
    ({"token_max_days": 36500}, (90, 36500)),
], ids=repr)
def test_a_start_takes_the_lives_of_tokens_from_its_config(short, keys, expected):  # noqa: F811
    journalled.init_catalogue(str(short / "catalogue.db"))
    lives: list[tuple[int, int]] = []

    async def serve(controller, config, ledger) -> None:
        lives.append((controller.token_default_days, controller.token_max_days))

    assert start.main([_configured(short, **keys)], serve=serve) == 0
    assert lives == [expected]


@pytest.mark.parametrize("keys, key", [
    ({"token_default_days": 31, "token_max_days": 30}, "token_default_days"),
    ({"token_default_days": 366}, "token_default_days"),
    ({"token_max_days": 36501}, "token_max_days"),
], ids=repr)
def test_lives_of_tokens_that_cannot_be_kept_are_refused_naming_the_key(short, keys, key, capsys):  # noqa: F811
    assert start.main([_configured(short, **keys)]) == start.EXIT_BAD_CONFIG
    assert f"controller: bad config: {key} is at most" in capsys.readouterr().err
    assert [entry.name for entry in short.iterdir()] == ["controller.json"]
