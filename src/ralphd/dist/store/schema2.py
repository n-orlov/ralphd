"""Migration 2 (PRD A.4): API tokens, enrolment tokens, node keys, request bindings and the audit log.

:data:`STATEMENTS` are migration 2 of ``catalogue.MIGRATIONS``, which every start and ``--init`` apply.

Command bindings gain ``principal``, ``principal_name`` and ``legacy``, which the migration sets on
every row it finds; a row has a principal exactly when it is not legacy. The catalogue's one row gains
``first_admin_generation`` (B.6's mark) and ``upgraded_generation``, the generation a catalogue with
any history was migrated at: a run created no later is a1's (C.8). A node gains
``revoked_generation``. An audit row is never updated or deleted: triggers abort both, and a
``REPLACE`` of a number that is there. The disconnect history is indexed by name.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping

from ralphd.dist.protocol.command_records import COMMAND_KINDS
from ralphd.dist.protocol.frames import ABORT_KIND

TABLES: tuple[str, ...] = ("api_tokens", "enrolment_tokens", "node_keys", "request_bindings", "audit_log")

ROLES: tuple[str, ...] = ("viewer", "operator", "admin")
ENROLMENT_STATES: tuple[str, ...] = ("open", "used", "closed")
BINDING_STATES: tuple[str, ...] = ("pending", "final")
INTERFACES: tuple[str, ...] = ("api", "socket", "worker", "offline")
# what an audit row records. `ACCEPTANCES` are the rows of an accepted write: `started` is backup's,
# whose other rows say what became of it
OUTCOMES: tuple[str, ...] = ("accepted", "replayed", "refused", "started", "succeeded", "failed", "indeterminate")
ACCEPTANCES: tuple[str, ...] = ("accepted", "started")
BACKUP_OUTCOMES: tuple[str, ...] = ("succeeded", "failed", "indeterminate")

# the actions whose request binding is matched by a command binding
COMMAND_ACTIONS: tuple[str, ...] = (*COMMAND_KINDS, ABORT_KIND)
BACKUP_ACTION = "backup"
# the writes that have no request id (D.3): an enrolment by a worker and B.6's two paths
NO_REQUEST_ID_ACTIONS: tuple[str, ...] = ("enrol", "first_admin", "new_admin_token")
# B.7's fixed principals; beside them `node:<name>`, and a token's id
FIXED_PRINCIPALS: tuple[str, ...] = ("local", "bootstrap", "offline")
NODE_PRINCIPAL = "node:"

MAX_FIELD_BYTES = 255
_DIGEST = "sha256:"
# how an API token and an enrolment token begin (B.5, C.4)
TOKEN_PREFIXES: tuple[str, ...] = ("rdc_t_", "rdc_n_")


def token_shaped(text: str) -> bool:
    """Whether `text` holds what could be one of our tokens, which no audit row or log holds (B.7)."""
    return any(prefix in text for prefix in TOKEN_PREFIXES)


def capped(text: str | None) -> str | None:
    """A caller's id or name as an audit row holds it: itself up to `MAX_FIELD_BYTES`, else its digest.

    A token-shaped text is held as its digest too, and so is one that looks like a digest, so no two ids
    are held alike.
    """
    if text is None:
        return None
    data = text.encode("utf-8")
    if len(data) <= MAX_FIELD_BYTES and not text.startswith(_DIGEST) and not token_shaped(text):
        return text
    return f"{_DIGEST}{hashlib.sha256(data).hexdigest()}"


def _words(words: tuple[str, ...]) -> str:
    return ", ".join(f"'{word}'" for word in words)


_BINDING_COLUMNS = "command_id, run_id, epoch, assignment_id, kind, arguments, bound_generation, answer"

STATEMENTS: tuple[str, ...] = (
    # rebuilt, as `command_bindings` below, so that the copy sets the mark of an upgraded catalogue
    """CREATE TABLE catalogue_meta_2 (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        catalogue_id TEXT NOT NULL,
        schema_version INTEGER NOT NULL CHECK (schema_version >= 0),
        generation INTEGER NOT NULL CHECK (generation >= 0),
        first_admin_generation INTEGER,
        upgraded_generation INTEGER
    ) STRICT""",
    (
        "INSERT INTO catalogue_meta_2 (id, catalogue_id, schema_version, generation, upgraded_generation)"
        " SELECT id, catalogue_id, schema_version, generation, NULLIF(generation, 0) FROM catalogue_meta"
    ),
    "DROP TABLE catalogue_meta",
    "ALTER TABLE catalogue_meta_2 RENAME TO catalogue_meta",
    "ALTER TABLE nodes ADD COLUMN revoked_generation INTEGER",
    # of the node's last manifest (C.3): its size and the limit, and the generation that refused it as
    # too large
    "ALTER TABLE nodes ADD COLUMN manifest_bytes INTEGER",
    "ALTER TABLE nodes ADD COLUMN manifest_limit INTEGER",
    "ALTER TABLE nodes ADD COLUMN manifest_refused INTEGER",
    # when the controller last had contact with the node (E.5): the second of the last hello of its
    # own or of the last frame of its link, but for the run service's, written while the link lasts
    "ALTER TABLE nodes ADD COLUMN contact_at TEXT",
    # rebuilt, not altered: the two checks are across columns. The rowids, which order deliveries, stay
    """CREATE TABLE command_bindings_2 (
        command_id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs (run_id),
        epoch INTEGER NOT NULL CHECK (epoch >= 1),
        assignment_id TEXT NOT NULL REFERENCES assignments (assignment_id),
        kind TEXT NOT NULL,
        arguments TEXT NOT NULL,
        bound_generation INTEGER NOT NULL CHECK (bound_generation >= 1),
        answer TEXT,
        principal TEXT,
        principal_name TEXT,
        legacy INTEGER NOT NULL CHECK (legacy IN (0, 1)),
        CHECK ((principal IS NULL) = (legacy = 1)),
        CHECK ((principal_name IS NULL) = (legacy = 1))
    ) STRICT""",
    (
        f"INSERT INTO command_bindings_2 (rowid, {_BINDING_COLUMNS}, legacy)"
        f" SELECT rowid, {_BINDING_COLUMNS}, 1 FROM command_bindings"
    ),
    "DROP TABLE command_bindings",
    "ALTER TABLE command_bindings_2 RENAME TO command_bindings",
    f"""CREATE TABLE api_tokens (
        token_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        role TEXT NOT NULL CHECK (role IN ({_words(ROLES)})),
        actions TEXT,
        token_sha256 TEXT NOT NULL,
        creator TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL,
        revoked_at INTEGER,
        created_generation INTEGER NOT NULL CHECK (created_generation >= 1)
    ) STRICT""",
    f"""CREATE TABLE enrolment_tokens (
        token_id TEXT PRIMARY KEY,
        node TEXT NOT NULL,
        token_sha256 TEXT NOT NULL,
        creator TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL,
        state TEXT NOT NULL CHECK (state IN ({_words(ENROLMENT_STATES)})),
        key_id TEXT,
        created_generation INTEGER NOT NULL CHECK (created_generation >= 1)
    ) STRICT""",
    # no key of `nodes`: a key of a node that is not there is the consistency check's to name
    """CREATE TABLE node_keys (
        key_id TEXT PRIMARY KEY,
        node TEXT NOT NULL,
        public_key TEXT NOT NULL,
        current INTEGER NOT NULL CHECK (current IN (0, 1)),
        created_generation INTEGER NOT NULL CHECK (created_generation >= 1)
    ) STRICT""",
    f"""CREATE TABLE request_bindings (
        request_id TEXT PRIMARY KEY,
        principal TEXT NOT NULL,
        action TEXT NOT NULL,
        target TEXT,
        digest TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ({_words(BINDING_STATES)})),
        outcome TEXT,
        bound_generation INTEGER NOT NULL CHECK (bound_generation >= 1)
    ) STRICT""",
    f"""CREATE TABLE audit_log (
        number INTEGER PRIMARY KEY CHECK (number >= 1),
        at TEXT NOT NULL,
        principal TEXT,
        name TEXT,
        role TEXT,
        interface TEXT NOT NULL CHECK (interface IN ({_words(INTERFACES)})),
        peer TEXT,
        action TEXT,
        target TEXT,
        request_id TEXT,
        outcome TEXT NOT NULL CHECK (outcome IN ({_words(OUTCOMES)})),
        reason TEXT,
        state TEXT CHECK (state IN ({_words(BINDING_STATES)})),
        kind TEXT,
        arguments_sha256 TEXT,
        arguments_length INTEGER,
        count INTEGER NOT NULL CHECK (count >= 1)
    ) STRICT""",
    """CREATE TRIGGER audit_log_no_update BEFORE UPDATE ON audit_log
    BEGIN SELECT RAISE(ABORT, 'audit rows are never updated'); END""",
    """CREATE TRIGGER audit_log_no_delete BEFORE DELETE ON audit_log
    BEGIN SELECT RAISE(ABORT, 'audit rows are never deleted'); END""",
    # REPLACE deletes without the delete trigger
    """CREATE TRIGGER audit_log_no_replace BEFORE INSERT ON audit_log
    WHEN EXISTS (SELECT 1 FROM audit_log WHERE number = NEW.number)
    BEGIN SELECT RAISE(ABORT, 'audit rows are never replaced'); END""",
    # a refused dial reads a name's rows and counts the names (B.7)
    "CREATE INDEX node_disconnects_by_node ON node_disconnects (node, at)",
)

# for the consistency check: column -> (python type, nullable, minimum for an integer)
_S, _I = str, int
_TEXT, _MAYBE_TEXT = (_S, False, 0), (_S, True, 0)
_GENERATION, _MAYBE_GENERATION = (_I, False, 1), (_I, True, 1)
_TIME, _MAYBE_TIME = (_I, False, 0), (_I, True, 0)

# the columns the migration adds to version 1's tables
ADDED_TYPES: Mapping[str, Mapping[str, tuple[type, bool, int]]] = {
    "catalogue_meta": {
        "first_admin_generation": _MAYBE_GENERATION, "upgraded_generation": _MAYBE_GENERATION,
    },
    "nodes": {
        "revoked_generation": _MAYBE_GENERATION, "manifest_bytes": _MAYBE_GENERATION,
        "manifest_limit": _MAYBE_GENERATION, "manifest_refused": _MAYBE_GENERATION,
        "contact_at": _MAYBE_TEXT,
    },
    "command_bindings": {"principal": _MAYBE_TEXT, "principal_name": _MAYBE_TEXT, "legacy": (_I, False, 0)},
}
TYPES: Mapping[str, Mapping[str, tuple[type, bool, int]]] = {
    "api_tokens": {
        "token_id": _TEXT, "name": _TEXT, "role": _TEXT, "actions": _MAYBE_TEXT, "token_sha256": _TEXT,
        "creator": _TEXT, "created_at": _TIME, "expires_at": _TIME, "revoked_at": _MAYBE_TIME,
        "created_generation": _GENERATION,
    },
    "enrolment_tokens": {
        "token_id": _TEXT, "node": _TEXT, "token_sha256": _TEXT, "creator": _TEXT, "created_at": _TIME,
        "expires_at": _TIME, "state": _TEXT, "key_id": _MAYBE_TEXT, "created_generation": _GENERATION,
    },
    "node_keys": {
        "key_id": _TEXT, "node": _TEXT, "public_key": _TEXT, "current": (_I, False, 0),
        "created_generation": _GENERATION,
    },
    "request_bindings": {
        "request_id": _TEXT, "principal": _TEXT, "action": _TEXT, "target": _MAYBE_TEXT, "digest": _TEXT,
        "state": _TEXT, "outcome": _MAYBE_TEXT, "bound_generation": _GENERATION,
    },
    "audit_log": {
        "number": _GENERATION, "at": _TEXT, "principal": _MAYBE_TEXT, "name": _MAYBE_TEXT, "role": _MAYBE_TEXT,
        "interface": _TEXT, "peer": _MAYBE_TEXT, "action": _MAYBE_TEXT, "target": _MAYBE_TEXT,
        "request_id": _MAYBE_TEXT, "outcome": _TEXT, "reason": _MAYBE_TEXT, "state": _MAYBE_TEXT,
        "kind": _MAYBE_TEXT, "arguments_sha256": _MAYBE_TEXT, "arguments_length": _MAYBE_TIME,
        "count": _GENERATION,
    },
}
# the new tables whose rows carry a generation; none of them is frozen by the stop or a hold (B.7)
GENERATIONS: Mapping[str, str] = {
    "api_tokens": "created_generation",
    "enrolment_tokens": "created_generation",
    "node_keys": "created_generation",
    "request_bindings": "bound_generation",
}
# the generations a row may have beside its own
MARKS: Mapping[str, tuple[str, ...]] = {
    "catalogue_meta": ("first_admin_generation", "upgraded_generation"),
    "nodes": ("revoked_generation", "manifest_refused"),
}
