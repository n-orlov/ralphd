"""The one policy table and the one decision (PRD B.1).

An action is one semantic operation: each command kind is its own action, as is each kind of read.
`ACTIONS` maps every action to the lowest role that has it, ``None`` where none is needed, and
`allowed` is the one function that decides. A verb, kind or API route without an action stops the
start (`unlisted`).

`RESERVED` actions have no route, verb or frame. `UNOFFERED` actions have a role and no interface
yet: the interface that offers one takes it out of the set, so that the live tables and this one can
be compared in both directions.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping

from ralphd.dist.controller import audit
from ralphd.dist.protocol import line as wire
from ralphd.dist.protocol.command_records import A1_KINDS, FURTHER_KINDS
from ralphd.dist.protocol.frames import ABORT_KIND
from ralphd.dist.store import schema2

_NONE: tuple[str, ...] = ("healthz", "meta")
_VIEWER: tuple[str, ...] = (
    "runs", "jobs", "assignments", "events", "commands", "history", "logs", "nodes", "catalogue", "whoami",
)
_OPERATOR: tuple[str, ...] = ("submit", "resume", ABORT_KIND, *A1_KINDS, *FURTHER_KINDS)
_ADMIN: tuple[str, ...] = (
    "token_create", "token_list", "token_revoke", "enrolment_token", "register", "node_revoke", "audit", "backup",
    "delete",
)

ACTIONS: Mapping[str, str | None] = {
    **dict.fromkeys(_NONE, None),
    **dict.fromkeys(_VIEWER, "viewer"),
    **dict.fromkeys(_OPERATOR, "operator"),
    **dict.fromkeys(_ADMIN, "admin"),
}
RESERVED: frozenset[str] = frozenset({"delete"})
UNOFFERED: frozenset[str] = frozenset({
    "commands", "history", "logs", *FURTHER_KINDS,
    "token_create", "token_list", "token_revoke", "enrolment_token", "node_revoke", "audit",
})

# the command kinds a client may send
KINDS: tuple[str, ...] = A1_KINDS
# each verb's action; `command`'s is its kind
VERB_ACTIONS: dict[str, str] = {
    "register": "register",
    "submit": "submit",
    "resume": "resume",
    "abort": ABORT_KIND,
    "runs": "runs",
    "jobs": "jobs",
    "assignments": "assignments",
    "events": "events",
    "nodes": "nodes",
    "catalogue": "catalogue",
    "backup": "backup",
}


def action_of(asked: wire.Line) -> str | None:
    """The action a line of a listed verb asks; ``None`` for a `command` whose kind is no string, which
    is refused for its shape. A kind outside `KINDS` has no action (`wire.check_kind`)."""
    if asked.verb != "command":
        return VERB_ACTIONS[asked.verb]
    kind = asked.args.get("kind")
    if not isinstance(kind, str):
        return None
    wire.check_kind(kind, KINDS)
    return kind


def allowed(principal: audit.Principal, action: str, run: str | None = None) -> bool:
    """Whether `principal` may do `action`, on `run` or on none. No rule looks at the run yet.

    A narrowed principal has of its role's actions those it names alone; what needs no role, everyone
    may do."""
    if action not in ACTIONS or action in RESERVED:
        return False
    needed = ACTIONS[action]
    if needed is None:
        return True
    if principal.actions is not None and action not in principal.actions:
        return False
    return principal.role in schema2.ROLES and schema2.ROLES.index(principal.role) >= schema2.ROLES.index(needed)


def unavailable(action: str, *, auth: str) -> bool:
    """Whether no principal may ask `action` yet, on any interface: under ``auth: token`` an `abort` and
    a command of any kind, a retry included. An interface refuses it ``command_unavailable`` right after
    the policy."""
    return auth == "token" and action in schema2.COMMAND_ACTIONS


def grants(role: str | None, actions: Collection[str] | None = None) -> frozenset[str]:
    """The actions a principal of `role` narrowed to `actions` has, those that need no role apart."""
    holder = audit.Principal("", "", role, None if actions is None else frozenset(actions))
    return frozenset(name for name, needed in ACTIONS.items() if needed is not None and allowed(holder, name))


def unlisted(
    verbs: Iterable[str], kinds: Iterable[str], routes: Mapping[str, str | None] | None = None
) -> list[str]:
    """The verbs, kinds and API routes that name no action that can be done."""

    def done(action: str | None) -> bool:
        return action in ACTIONS and action not in RESERVED

    found = [verb for verb in verbs if verb != "command" and not done(VERB_ACTIONS.get(verb))]
    found += [kind for kind in kinds if kind == ABORT_KIND or not done(kind)]
    return found + [route for route, action in (routes or {}).items() if not done(action)]
