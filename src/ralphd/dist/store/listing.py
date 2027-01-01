"""Bounded, cursor-paged read listings of the catalogue (Decision 9, D.4).

The admin verbs ``runs``, ``jobs``, ``assignments``, ``events`` and ``commands`` return one page at a time,
and the API's listings of API tokens and of the audit log are paged the same way. A page holds at most
:data:`MAX_PAGE` rows. Each listing
is ordered by a unique key that only grows as the ledger inserts: runs by creation generation then id,
jobs by submission generation then id, assignments by issue generation then id, tokens by creation
generation then id, commands by the generation that bound them then id, the audit log by its number, and
the events of one run by epoch and seq. The cursor is the last key returned, so a row inserted after it
never moves a row already listed or skips one, and the same cursor always names the same position, across
a restart too. A listing walked newest first goes down from its cursor, so what is added meanwhile is not
in it. ``events`` is always the history of one run and ``commands`` the bindings of one (``run_id`` is
required): across runs no key of events only grows, since an earlier run gains events after a later one.

A cursor is an opaque token (urlsafe base64 of canonical JSON, decoded by the codec). One made for
another listing, another filter or the other order, or one that does not decode, is refused
``bad_cursor``. A limit that is not an integer from 1 to :data:`MAX_PAGE` is refused ``bad_limit``, and
``events`` or ``commands`` without a run is refused ``run_required``. Listing only reads: it never mutates a row (the ledger is the only
writer).
"""

from __future__ import annotations

import base64
import binascii
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ralphd.dist.protocol import codec

BAD_CURSOR = "bad_cursor"
BAD_LIMIT = "bad_limit"
RUN_REQUIRED = "run_required"

# The refusals this module raises (the docs check names each one).
REFUSAL_REASONS: tuple[str, ...] = (BAD_CURSOR, BAD_LIMIT, RUN_REQUIRED)

MAX_PAGE = 100
DEFAULT_PAGE = 100
CURSOR_VERSION = 1


class ListingRefused(Exception):
    """The request names no page: ``reason`` is one of :data:`REFUSAL_REASONS`."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class Listing:
    """One listing: its table, the columns it shows, its unique ordering key, its run filter and the
    others it can be narrowed by, each with the condition it means."""

    table: str
    columns: tuple[str, ...]
    key: tuple[tuple[str, codec.Field], ...]  # column and type of each key part, most significant first
    filter_column: str | None
    run_required: bool = False
    filters: Mapping[str, str] = field(default_factory=dict)


def _columns(*names: str) -> dict[str, str]:
    return {name: f"{name} = ?" for name in names}


# a person's filter by a node's name means the current registration, not each machine that had the name (B.3)
_OF_THE_NODE = "installation = (SELECT installation FROM nodes WHERE name = ? AND removed_generation IS NULL)"

LISTINGS: dict[str, Listing] = {
    "runs": Listing(
        "runs", ("run_id", "owner_job", "node", "installation", "created_generation"),
        (("created_generation", codec.POS), ("run_id", codec.STR)), None,
        filters={"node": _OF_THE_NODE},
    ),
    "jobs": Listing(
        "jobs", ("job_id", "run_id", "node", "payload_sha256", "submitted_generation"),
        (("submitted_generation", codec.POS), ("job_id", codec.STR)), "run_id",
    ),
    "assignments": Listing(
        "assignments",
        ("assignment_id", "run_id", "job_id", "epoch", "node", "installation", "catalogue_id",
         "issue_generation", "payload_sha256", "delivery"),
        (("issue_generation", codec.POS), ("assignment_id", codec.STR)), "run_id",
    ),
    "events": Listing(
        "events", ("run_id", "epoch", "seq", "content"),
        (("epoch", codec.POS), ("seq", codec.POS)), "run_id", run_required=True,
    ),
    "commands": Listing(
        "command_bindings",
        ("command_id", "run_id", "epoch", "assignment_id", "kind", "principal", "principal_name", "legacy",
         "answer", "bound_generation"),
        (("bound_generation", codec.POS), ("command_id", codec.STR)), "run_id", run_required=True,
    ),
    "audit": Listing(
        "audit_log",
        ("number", "at", "principal", "name", "role", "interface", "peer", "action", "target", "request_id",
         "outcome", "reason", "state", "kind", "arguments_sha256", "arguments_length", "count"),
        (("number", codec.POS),), None, filters=_columns("principal", "action", "target"),
    ),
    # never a token's digest
    "tokens": Listing(
        "api_tokens",
        ("token_id", "name", "role", "actions", "creator", "created_at", "expires_at", "revoked_at",
         "created_generation"),
        (("created_generation", codec.POS), ("token_id", codec.STR)), None,
    ),
}


@dataclass(frozen=True)
class Page:
    """At most :data:`MAX_PAGE` rows (dicts keyed by column) and the cursor of the next page, if any."""

    items: tuple[dict[str, Any], ...]
    next_cursor: str | None


def encode_cursor(kind: str, after: list[Any], run_id: str | None) -> str:
    raw = codec.canonical_dumps({"kind": kind, "after": after, "run": run_id, "v": CURSOR_VERSION})
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


_CURSOR_FIELDS = {"v": codec.POS, "kind": codec.STR, "after": codec.ANY, "run": codec.nullable(codec.STR)}


def decode_cursor(token: object, kind: str, run_id: str | None) -> list[Any]:
    """The key a cursor stands after, or ``bad_cursor`` for anything but this listing's own token."""
    key = LISTINGS[kind].key
    if not isinstance(token, str) or not token or not token.isascii():
        raise ListingRefused(BAD_CURSOR, "the cursor is not a token")
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        body = codec.decode_object(raw, _CURSOR_FIELDS)
        if body["v"] != CURSOR_VERSION or body["kind"] != kind or body["run"] != run_id:
            raise ListingRefused(BAD_CURSOR, "the cursor belongs to another listing")
        after = body["after"]
        if not isinstance(after, list) or len(after) != len(key):
            raise ListingRefused(BAD_CURSOR, "the cursor key has the wrong length")
        return [field.check(part) for (_, field), part in zip(key, after)]
    except (binascii.Error, codec.CodecError) as exc:
        raise ListingRefused(BAD_CURSOR, f"the cursor does not decode: {exc}") from None


def _check_limit(limit: object) -> int:
    if limit is None:
        return DEFAULT_PAGE
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PAGE:
        raise ListingRefused(BAD_LIMIT, f"the limit must be an integer from 1 to {MAX_PAGE}")
    return limit


def list_page(
    conn: sqlite3.Connection,
    kind: str,
    *,
    limit: int | None = None,
    cursor: str | None = None,
    run_id: str | None = None,
    where: Mapping[str, str] | None = None,
    newest: bool = False,
) -> Page:
    """One page of listing ``kind`` after ``cursor`` (the first page when ``None``).

    ``run_id`` narrows ``jobs`` and ``assignments`` to one run and names the run ``events`` and
    ``commands`` list; ``where`` narrows a listing to the rows that each of its filters says of its value;
    ``newest`` walks the key downwards. The cursor is bound to all three. The page is one SELECT, so it
    is one read snapshot.
    """
    listing = LISTINGS[kind]
    if run_id is not None and listing.filter_column is None:
        raise ValueError(f"{kind} cannot be filtered by run")
    narrowed = dict(where or {})
    if not set(narrowed) <= set(listing.filters):
        raise ValueError(f"{kind} cannot be narrowed by {sorted(narrowed)}")
    if run_id is None and listing.run_required:
        raise ListingRefused(RUN_REQUIRED, f"{kind} lists one run")
    size = _check_limit(limit)
    # a cursor names its filters and its order; with none but a run it is a1's, the run alone
    bound = run_id
    if narrowed or newest:
        bound = codec.canonical_dumps({"run": run_id, "where": narrowed, "newest": newest}).decode("utf-8")
    after = decode_cursor(cursor, kind, bound) if cursor is not None else None
    key = tuple(name for name, _ in listing.key)
    terms: list[str] = []
    params: list[Any] = []
    if run_id is not None:
        terms.append(f"{listing.filter_column} = ?")
        params.append(run_id)
    for name, value in narrowed.items():
        terms.append(listing.filters[name])
        params.append(value)
    if after is not None:
        marks = ", ".join("?" for _ in key)
        terms.append(f"({', '.join(key)}) {'<' if newest else '>'} ({marks})")
        params.extend(after)
    sql = f"SELECT {', '.join(listing.columns)} FROM {listing.table}"
    if terms:
        sql += " WHERE " + " AND ".join(terms)
    sql += f" ORDER BY {', '.join(f'{name} DESC' if newest else name for name in key)} LIMIT ?"
    params.append(size + 1)  # one extra row says whether a next page exists
    rows = conn.execute(sql, params).fetchall()
    items = tuple(dict(zip(listing.columns, row)) for row in rows[:size])
    next_cursor = None
    if len(rows) > size:
        next_cursor = encode_cursor(kind, [items[-1][name] for name in key], bound)
    return Page(items, next_cursor)
