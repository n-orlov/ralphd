"""API tokens (PRD B.5): their shape, their storage, what a creator may grant and their revocation.

A token is ``rdc_t_<controller id>_<token id>_<secret>``: the catalogue's id, a random id of its own and
256 random bits, all in hexadecimal. The catalogue holds the SHA-256 of the whole token and never the
token or its secret. `match` finds a presented token by its id and compares the digest in constant time;
whether it may still be used is its caller's to judge. The principal of a token is its id.

`create` and `revoke` are the two writes, each one ledger transition (``ralphd.dist.controller.writes``)
of the request an interface makes. A creator grants only actions it has itself
[``no_wider_delegation``]. A creation's recorded outcome is the id, the name and the expiry, so its
retry has no secret. Rows are never deleted: a revoked token keeps its id for good. Both writes commit
under the stop.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ralphd.dist import admin
from ralphd.dist.controller import audit, policy, writes
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Decision, Ledger, View, Write
from ralphd.dist.protocol import codec, seam, token_shape
from ralphd.dist.protocol.names import MAX_NAME_BYTES
from ralphd.dist.protocol.token_shape import ID_BYTES, SECRET_BYTES
from ralphd.dist.store import listing, schema2

PREFIX = schema2.TOKEN_PREFIXES[0]
_DAY = 24 * 60 * 60
CREATE, REVOKE = "token_create", "token_revoke"
_REQUIRED, _OPTIONAL = frozenset({"name", "role"}), frozenset({"actions", "expires_days"})


@dataclass(frozen=True)
class Minted:
    """A token just made: the one place it is held whole."""

    token_id: str
    token: str = field(repr=False)


@dataclass(frozen=True)
class Stored:
    """What the catalogue holds of a token that was presented, and the controller id the token names."""

    token_id: str
    name: str
    role: str
    actions: frozenset[str] | None
    expires_at: int
    revoked_at: int | None
    controller_id: str

    @property
    def principal(self) -> audit.Principal:
        return audit.Principal(self.token_id, self.name, self.role, self.actions, by_token=True)


def mint(catalogue_id: str, prefix: str = PREFIX) -> Minted:
    token_id = secrets.token_hex(ID_BYTES)
    return Minted(token_id, f"{prefix}{catalogue_id}_{token_id}_{secrets.token_hex(SECRET_BYTES)}")


def sha256(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def named(presented: str, prefix: str = PREFIX) -> tuple[str, str] | None:
    """The controller id and the token id that `presented` names; ``None`` when it has no token's shape."""
    return token_shape.named(presented, prefix)


def match(view: View, presented: str) -> Stored | None:
    """The token that `presented` is, by its id and its digest; ``None`` when it is none of ours. A void
    token has no digest and is none (P.2.5)."""
    found = named(presented)
    if found is None:
        return None
    controller_id, token_id = found
    row = view.one(
        "SELECT token_sha256, name, role, actions, expires_at, revoked_at FROM api_tokens WHERE token_id = ?",
        (token_id,),
    )
    if row is None or row[0] is None or not hmac.compare_digest(row[0], sha256(presented)):
        return None
    _, name, role, actions, expires_at, revoked_at = row
    narrowed = None if actions is None else frozenset(codec.decode(actions))
    return Stored(token_id, name, role, narrowed, expires_at, revoked_at, controller_id)


def row_of(
    view: View,
    minted: Minted,
    *,
    name: str,
    role: str,
    actions: Collection[str] | None,
    creator: str,
    created_at: int,
    expires_at: int,
) -> Write:
    """The row of a new token, which holds its digest alone; the journal holds it as a void one (P.2.5)."""
    narrowed = None if actions is None else codec.canonical_dumps(sorted(set(actions))).decode("utf-8")
    before = (minted.token_id, name, role, narrowed)
    after = (creator, created_at, expires_at, view.next_generation)
    void = Write(
        "INSERT INTO api_tokens (token_id, name, role, actions, token_sha256, creator, created_at, expires_at,"
        " created_generation, void) VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, 1)",
        (*before, *after),
    )
    return Write(
        "INSERT INTO api_tokens (token_id, name, role, actions, token_sha256, creator, created_at, expires_at,"
        " created_generation) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (*before, sha256(minted.token), *after),
        void=void,
    )


def shape(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """The arguments of a creation, typed (B.2 step 3), or ``bad_request``: `name` (at most 255 bytes,
    and nothing shaped like a token), `role`, and optionally `actions` (a list of action names) and
    `expires_days` (at least 1)."""
    if not _REQUIRED <= set(arguments) <= _REQUIRED | _OPTIONAL:
        raise admin.Refused("bad_request", "name and role, and optionally actions and expires_days")
    name, role = arguments["name"], arguments["role"]
    if (
        not isinstance(name, str)
        or not name
        or len(name.encode("utf-8", "surrogatepass")) > MAX_NAME_BYTES
        or schema2.token_shaped(name)
    ):
        raise admin.Refused("bad_request", f"name is 1 to {MAX_NAME_BYTES} bytes and no token")
    if role not in schema2.ROLES:
        raise admin.Refused("bad_request", "role is " + " or ".join(schema2.ROLES))
    actions = arguments.get("actions", [])
    if not isinstance(actions, list) or not all(isinstance(one, str) for one in actions):
        raise admin.Refused("bad_request", "actions is a list of action names")
    days = arguments.get("expires_days", 1)
    if isinstance(days, bool) or not isinstance(days, int) or days < 1:
        raise admin.Refused("bad_request", "expires_days is a whole number of at least 1")
    return dict(arguments)


def _iso(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat()


def page(view: View, *, limit: int | None, cursor: str | None) -> dict[str, Any]:
    """One page of the tokens, oldest first, with a1's cursors (``ralphd.dist.store.listing``): every
    token ever made, and of each neither a secret nor a digest."""
    found = listing.list_page(view, "tokens", limit=limit, cursor=cursor)
    items = [
        {
            "id": row["token_id"],
            "name": row["name"],
            "role": row["role"],
            "actions": None if row["actions"] is None else codec.decode(row["actions"]),
            "creator": row["creator"],
            "created_at": _iso(row["created_at"]),
            "expires_at": _iso(row["expires_at"]),
            "revoked_at": None if row["revoked_at"] is None else _iso(row["revoked_at"]),
        }
        for row in found.items
    ]
    return {"items": items, "cursor": found.next_cursor}


def create(controller: Controller, ledger: Ledger, request: audit.Request) -> dict[str, Any]:
    """Create the token `request` asks, whose `given` `shape` typed and whose target is its name.

    The answer is its ``id``, ``name`` and ``expires_at``, and the first time its ``token``; a retry has
    no token. Refused: a name that an unrevoked token has which is not void (``token_name_taken``), an action the role lacks
    and a life over the longest allowed (``bad_request``), and an action the creator lacks
    (``not_allowed``).
    """
    creator = request.principal
    assert creator is not None
    name, role = request.given["name"], request.given["role"]
    actions = request.given.get("actions")
    days = request.given.get("expires_days", controller.token_default_days)

    def judge(view: View, at: str) -> Decision:
        found = writes.earlier(view, request)
        if found is not None:
            replay = audit.replay_rows(view, request, at=at, state=found.state)
            return Decision(replay, [writes.Done(found.outcome, replayed=True)])
        # a void token occupies no name (P.2.5)
        if view.one("SELECT 1 FROM api_tokens WHERE name = ? AND revoked_at IS NULL AND void = 0", (name,)):
            raise admin.Refused("token_name_taken")
        if actions is not None and not set(actions) <= policy.grants(role):
            raise admin.Refused("bad_request", "actions holds one the role lacks")
        wider = not policy.grants(role, actions) <= policy.grants(creator.role, creator.actions)
        if wider and seam.enabled("no_wider_delegation"):
            raise admin.Refused("not_allowed")
        if days > controller.token_max_days:
            raise admin.Refused("bad_request", f"a token lives at most {controller.token_max_days} days")
        minted = mint(view.catalogue_id)
        now = int(controller.clock.time())
        outcome = {"id": minted.token_id, "name": name, "expires_at": _iso(now + days * _DAY)}
        row = row_of(
            view, minted, name=name, role=role, actions=actions, creator=creator.id,
            created_at=now, expires_at=now + days * _DAY,
        )
        made = [row, *audit.acceptance_rows(view, request, at=at, outcome=outcome)]
        return Decision(made, [writes.Done({**outcome, "token": minted.token})])

    return writes.commit(controller, ledger, request, judge=judge).answer


def revoke(controller: Controller, ledger: Ledger, request: audit.Request) -> dict[str, Any]:
    """Revoke the token whose id is `request`'s target, at once and for good; the answer is its ``id``
    and ``revoked_at``, the first revocation's. An unknown id is refused ``token_not_found``."""
    token_id = request.target

    def judge(view: View, at: str) -> Decision:
        found = writes.earlier(view, request)
        if found is not None:
            replay = audit.replay_rows(view, request, at=at, state=found.state)
            return Decision(replay, [writes.Done(found.outcome, replayed=True)])
        row = view.one("SELECT revoked_at FROM api_tokens WHERE token_id = ?", (token_id,))
        if row is None:
            raise admin.Refused("token_not_found")
        revoked_at = int(controller.clock.time()) if row[0] is None else row[0]
        ended = Write(
            "UPDATE api_tokens SET revoked_at = ? WHERE token_id = ? AND revoked_at IS NULL", (revoked_at, token_id)
        )
        outcome = {"id": token_id, "revoked_at": _iso(revoked_at)}
        made = [ended, *audit.acceptance_rows(view, request, at=at, outcome=outcome)]
        return Decision(made, [writes.Done(outcome)])

    return writes.commit(controller, ledger, request, judge=judge).answer
