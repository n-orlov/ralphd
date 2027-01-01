"""Migration 3 (PRD B.3): the installation as the machine a row means, and the tables of P.

:data:`STATEMENTS` are migration 3 of ``catalogue.JOURNALLED``. No start and no ``--init`` of the
product runs it: ``catalogue.MIGRATIONS``, the default of every constructor, ends at migration 2.

A rebuilt table keeps its rows' rowids. The migration rebuilds tables that others refer to, so it runs
with foreign keys off and checks them before it commits (``Migration.rebuilds``).

``nodes`` is keyed by the installation: a name may have had several over time, at most one of them
current (not removed). ``assignments``, ``node_keys`` and the other rows that mean a machine refer to
the installation. A name stays where a person or a pin gave it: ``jobs``, ``queue``, the pin of
``runs``, and the name an enrolment token was issued for.
"""

from __future__ import annotations

from collections.abc import Mapping

from ralphd.dist.protocol.causes import HOLD_CAUSES
from ralphd.dist.protocol.codec import canonical_dumps
from ralphd.dist.protocol.frames import ABORT_KIND
from ralphd.dist.store import schema2

TABLES: tuple[str, ...] = ("outages", "outage_epochs", "intents", "restrictions", "orphans", "hold_resolutions")

# the causes of a verdict that the controller reaches without the holder's outcome (P.10 rules 1, 2 and
# 4): it has no completion tuple, and its outcome is `failed`
UNTUPLED_CAUSES: tuple[str, ...] = ("node_lost", "duplicate_copy", *HOLD_CAUSES)
# every cause; `indeterminate` is the holder's `uncertain` form, and a holder's outcome may have none
VERDICT_CAUSES: tuple[str, ...] = (*UNTUPLED_CAUSES, "indeterminate")
# how a restriction's occurrence was accounted for (P.11.4)
CLEARED_BY: tuple[str, ...] = ("finished", "inventory", "confirmed")
DISPOSITIONS: tuple[str, ...] = ("honoured", "superseded")
# the evidence of the form that does not wait for the history (P.10), and the cause of its verdict
UNCERTAIN = "uncertain"
INDETERMINATE = "indeterminate"
# the one command answer of a run that was aborted while queued (P.8.8)
ABORTED_ANSWER = canonical_dumps({"answer": "aborted", "result": None}).decode()

_BINDING_COLUMNS = (
    "command_id, run_id, epoch, assignment_id, kind, arguments, bound_generation, answer, principal,"
    " principal_name, legacy"
)
_NODE_COLUMNS = (
    "name, installation, registered_generation, revoked_generation, manifest_bytes, manifest_limit,"
    " manifest_refused, contact_at"
)
_ASSIGNMENT_COLUMNS = (
    "assignment_id, run_id, job_id, epoch, node, installation, catalogue_id, issue_generation, payload,"
    " payload_sha256, delivery"
)
_VERDICT_COLUMNS = "run_id, epoch, assignment_id, outcome, tuple_json, final_position, committed_generation"
_HOLD_COLUMNS = "run_id, cause, installation, evidence, generation"
_API_TOKEN_COLUMNS = (
    "token_id, name, role, actions, token_sha256, creator, created_at, expires_at, revoked_at,"
    " created_generation"
)
_ENROLMENT_COLUMNS = (
    "token_id, node, token_sha256, creator, created_at, expires_at, state, key_id, created_generation"
)
_KEY_COLUMNS = "key_id, node, public_key, current, created_generation"


def _words(words: tuple[str, ...]) -> str:
    return ", ".join(f"'{word}'" for word in words)


def _rebuild(table: str, create: str, copy: str) -> tuple[str, ...]:
    """The statements that put `create` (of `table`_3), filled by `copy`, in `table`'s place."""
    return (create, copy, f"DROP TABLE {table}", f"ALTER TABLE {table}_3 RENAME TO {table}")


STATEMENTS: tuple[str, ...] = (
    # the last journal entry the catalogue holds (P.1.4), and the journal an upgrade made it part of (B.5)
    "ALTER TABLE catalogue_meta ADD COLUMN position INTEGER CHECK (position >= 1)",
    "ALTER TABLE catalogue_meta ADD COLUMN digest TEXT",
    "ALTER TABLE catalogue_meta ADD COLUMN journal_id TEXT",
    *_rebuild(
        "nodes",
        """CREATE TABLE nodes_3 (
            name TEXT NOT NULL,
            installation TEXT NOT NULL UNIQUE,
            registered_generation INTEGER NOT NULL CHECK (registered_generation >= 1),
            revoked_generation INTEGER,
            manifest_bytes INTEGER,
            manifest_limit INTEGER,
            manifest_refused INTEGER,
            contact_at TEXT,
            removed_generation INTEGER CHECK (removed_generation >= 1)
        ) STRICT""",
        f"INSERT INTO nodes_3 (rowid, {_NODE_COLUMNS}) SELECT rowid, {_NODE_COLUMNS} FROM nodes",
    ),
    "CREATE UNIQUE INDEX nodes_current ON nodes (name) WHERE removed_generation IS NULL",
    "CREATE INDEX nodes_by_name ON nodes (name)",
    *_rebuild(
        "assignments",
        """CREATE TABLE assignments_3 (
            assignment_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES runs (run_id),
            job_id TEXT NOT NULL REFERENCES jobs (job_id),
            epoch INTEGER NOT NULL CHECK (epoch >= 1),
            node TEXT NOT NULL,
            installation TEXT NOT NULL REFERENCES nodes (installation),
            catalogue_id TEXT NOT NULL,
            issue_generation INTEGER NOT NULL CHECK (issue_generation >= 1),
            payload BLOB NOT NULL,
            payload_sha256 TEXT NOT NULL,
            delivery TEXT NOT NULL CHECK (delivery IN ('sent', 'accepted')),
            UNIQUE (run_id, epoch)
        ) STRICT""",
        f"INSERT INTO assignments_3 (rowid, {_ASSIGNMENT_COLUMNS}) SELECT rowid, {_ASSIGNMENT_COLUMNS} FROM assignments",
    ),
    # without an assignment and epoch in P.8.8's form alone
    *_rebuild(
        "command_bindings",
        f"""CREATE TABLE command_bindings_3 (
            command_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES runs (run_id),
            epoch INTEGER CHECK (epoch >= 1),
            assignment_id TEXT REFERENCES assignments (assignment_id),
            kind TEXT NOT NULL,
            arguments TEXT NOT NULL,
            bound_generation INTEGER NOT NULL CHECK (bound_generation >= 1),
            answer TEXT,
            principal TEXT,
            principal_name TEXT,
            legacy INTEGER NOT NULL CHECK (legacy IN (0, 1)),
            CHECK ((principal IS NULL) = (legacy = 1)),
            CHECK ((principal_name IS NULL) = (legacy = 1)),
            CHECK ((assignment_id IS NULL) = (epoch IS NULL)),
            CHECK (assignment_id IS NOT NULL
                OR (kind = '{ABORT_KIND}' AND legacy = 0 AND answer IS '{ABORTED_ANSWER}'))
        ) STRICT""",
        f"INSERT INTO command_bindings_3 (rowid, {_BINDING_COLUMNS}) SELECT rowid, {_BINDING_COLUMNS} FROM command_bindings",
    ),
    # a tuple exactly for a holder's own outcome; without one the final position may still be unknown
    *_rebuild(
        "verdicts",
        f"""CREATE TABLE verdicts_3 (
            run_id TEXT NOT NULL REFERENCES runs (run_id),
            epoch INTEGER NOT NULL CHECK (epoch >= 1),
            assignment_id TEXT NOT NULL REFERENCES assignments (assignment_id),
            outcome TEXT NOT NULL CHECK (outcome IN ('succeeded', 'failed', 'aborted')),
            tuple_json TEXT,
            final_position INTEGER CHECK (final_position >= 0),
            committed_generation INTEGER NOT NULL CHECK (committed_generation >= 1),
            cause TEXT CHECK (cause IN ({_words(VERDICT_CAUSES)})),
            clock INTEGER CHECK (clock >= 0),
            PRIMARY KEY (run_id, epoch),
            CHECK ((tuple_json IS NULL) = (cause IS NOT NULL AND cause IN ({_words(UNTUPLED_CAUSES)}))),
            CHECK (tuple_json IS NULL OR final_position IS NOT NULL),
            CHECK (cause IS NULL OR outcome = 'failed')
        ) STRICT""",
        f"INSERT INTO verdicts_3 (rowid, {_VERDICT_COLUMNS}) SELECT rowid, {_VERDICT_COLUMNS} FROM verdicts",
    ),
    # a primary key admits no null, and a hold may name no installation: the key is an index
    *_rebuild(
        "holds",
        """CREATE TABLE holds_3 (
            run_id TEXT NOT NULL REFERENCES runs (run_id),
            cause TEXT NOT NULL,
            installation TEXT REFERENCES nodes (installation),
            evidence TEXT NOT NULL,
            generation INTEGER NOT NULL CHECK (generation >= 1)
        ) STRICT""",
        f"INSERT INTO holds_3 (rowid, {_HOLD_COLUMNS}) SELECT rowid, {_HOLD_COLUMNS} FROM holds",
    ),
    "CREATE UNIQUE INDEX holds_key ON holds (run_id, cause, IFNULL(installation, ''), evidence)",
    # a void token has no hash and never authenticates (P.2.5)
    *_rebuild(
        "api_tokens",
        f"""CREATE TABLE api_tokens_3 (
            token_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            role TEXT NOT NULL CHECK (role IN ({_words(schema2.ROLES)})),
            actions TEXT,
            token_sha256 TEXT,
            creator TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            revoked_at INTEGER,
            created_generation INTEGER NOT NULL CHECK (created_generation >= 1),
            void INTEGER NOT NULL DEFAULT 0 CHECK (void IN (0, 1)),
            CHECK ((token_sha256 IS NULL) = (void = 1))
        ) STRICT""",
        f"INSERT INTO api_tokens_3 (rowid, {_API_TOKEN_COLUMNS}) SELECT rowid, {_API_TOKEN_COLUMNS} FROM api_tokens",
    ),
    # an open token occupies its name, which a void one doesn't
    *_rebuild(
        "enrolment_tokens",
        f"""CREATE TABLE enrolment_tokens_3 (
            token_id TEXT PRIMARY KEY,
            node TEXT NOT NULL,
            token_sha256 TEXT,
            creator TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            state TEXT NOT NULL CHECK (state IN ({_words(schema2.ENROLMENT_STATES)})),
            key_id TEXT,
            created_generation INTEGER NOT NULL CHECK (created_generation >= 1),
            void INTEGER NOT NULL DEFAULT 0 CHECK (void IN (0, 1)),
            CHECK ((token_sha256 IS NULL) = (void = 1)),
            CHECK (void = 0 OR state <> 'open')
        ) STRICT""",
        f"INSERT INTO enrolment_tokens_3 (rowid, {_ENROLMENT_COLUMNS}) SELECT rowid, {_ENROLMENT_COLUMNS} FROM enrolment_tokens",
    ),
    # a key of an unregistered name fails the copy: the installation is not null
    *_rebuild(
        "node_keys",
        """CREATE TABLE node_keys_3 (
            key_id TEXT PRIMARY KEY,
            node TEXT NOT NULL,
            public_key TEXT NOT NULL,
            current INTEGER NOT NULL CHECK (current IN (0, 1)),
            created_generation INTEGER NOT NULL CHECK (created_generation >= 1),
            installation TEXT NOT NULL REFERENCES nodes (installation)
        ) STRICT""",
        f"INSERT INTO node_keys_3 (rowid, {_KEY_COLUMNS}, installation)"
        " SELECT k.rowid, k.key_id, k.node, k.public_key, k.current, k.created_generation, n.installation"
        " FROM node_keys k LEFT JOIN nodes n ON n.name = k.node",
    ),
    "CREATE INDEX node_keys_by_installation ON node_keys (installation)",
    # the submit that queued a job, which the journal says of its first reservation
    "CREATE INDEX request_bindings_submit ON request_bindings (target) WHERE action = 'submit'",
    # what the controller knew of the machine when it wrote the row, unknown in the rows of before
    "ALTER TABLE node_disconnects ADD COLUMN installation TEXT REFERENCES nodes (installation)",
    "ALTER TABLE request_bindings ADD COLUMN installation TEXT REFERENCES nodes (installation)",
    "ALTER TABLE audit_log ADD COLUMN installation TEXT REFERENCES nodes (installation)",
    # a run's end without an epoch: one that was aborted while queued (P.8.8)
    """ALTER TABLE runs ADD COLUMN ended TEXT CHECK (ended IS NULL OR
        (ended = 'aborted' AND owner_job IS NOT NULL AND node IS NULL AND installation IS NULL))""",
    """ALTER TABLE runs ADD COLUMN ended_generation INTEGER CHECK
        ((ended_generation IS NULL) = (ended IS NULL) AND (ended_generation IS NULL OR ended_generation >= 1))""",
    # P.9: an installation has at most one open outage; each epoch it covers has its own expiry,
    # and is covered until its verdict
    """CREATE TABLE outages (
        outage_id INTEGER PRIMARY KEY CHECK (outage_id >= 1),
        installation TEXT NOT NULL REFERENCES nodes (installation),
        started INTEGER NOT NULL CHECK (started >= 0),
        expiry INTEGER NOT NULL CHECK (expiry >= started),
        ended INTEGER CHECK (ended >= started)
    ) STRICT""",
    "CREATE UNIQUE INDEX outages_open ON outages (installation) WHERE ended IS NULL",
    """CREATE TABLE outage_epochs (
        outage_id INTEGER NOT NULL REFERENCES outages (outage_id),
        run_id TEXT NOT NULL REFERENCES runs (run_id),
        epoch INTEGER NOT NULL CHECK (epoch >= 1),
        expiry INTEGER NOT NULL CHECK (expiry >= 0),
        PRIMARY KEY (outage_id, run_id, epoch)
    ) STRICT, WITHOUT ROWID""",
    "CREATE INDEX outage_epochs_by_run ON outage_epochs (run_id, epoch)",
    # P.8: the durable intent of an abort and how the verdict settled it; a queued run's has no epoch
    f"""CREATE TABLE intents (
        command_id TEXT PRIMARY KEY REFERENCES command_bindings (command_id),
        run_id TEXT NOT NULL REFERENCES runs (run_id),
        assignment_id TEXT REFERENCES assignments (assignment_id),
        epoch INTEGER CHECK (epoch >= 1),
        disposition TEXT CHECK (disposition IN ({_words(DISPOSITIONS)})),
        outcome TEXT CHECK (outcome IN ('succeeded', 'failed')),
        CHECK ((assignment_id IS NULL) = (epoch IS NULL)),
        CHECK (assignment_id IS NOT NULL OR disposition IS 'honoured'),
        CHECK ((disposition IS 'superseded') = (outcome IS NOT NULL))
    ) STRICT, WITHOUT ROWID""",
    "CREATE INDEX intents_by_assignment ON intents (assignment_id)",
    "CREATE INDEX intents_by_run ON intents (run_id)",
    # P.11: one row per copy and occurrence, with the journal positions that opened it, that saw it
    # live last and that accounted for it
    f"""CREATE TABLE restrictions (
        run_id TEXT NOT NULL REFERENCES runs (run_id),
        epoch INTEGER NOT NULL CHECK (epoch >= 1),
        installation TEXT NOT NULL REFERENCES nodes (installation),
        opened INTEGER NOT NULL CHECK (opened >= 1),
        seen INTEGER NOT NULL CHECK (seen >= opened),
        cleared INTEGER CHECK (cleared >= seen),
        cleared_by TEXT CHECK (cleared_by IN ({_words(CLEARED_BY)})),
        PRIMARY KEY (run_id, epoch, installation, opened),
        CHECK ((cleared IS NULL) = (cleared_by IS NULL))
    ) STRICT, WITHOUT ROWID""",
    "CREATE UNIQUE INDEX restrictions_open ON restrictions (run_id, epoch, installation) WHERE cleared IS NULL",
    "CREATE INDEX restrictions_open_of_installation ON restrictions (installation) WHERE cleared IS NULL",
    # H.4: the journal may know neither the run nor the assignment
    """CREATE TABLE orphans (
        installation TEXT NOT NULL REFERENCES nodes (installation),
        assignment_id TEXT NOT NULL,
        run_id TEXT NOT NULL,
        epoch INTEGER NOT NULL CHECK (epoch >= 1),
        found INTEGER NOT NULL CHECK (found >= 0),
        stop_reason TEXT,
        gone INTEGER CHECK (gone >= 1),
        PRIMARY KEY (installation, assignment_id)
    ) STRICT, WITHOUT ROWID""",
    "CREATE INDEX orphans_open_by_run ON orphans (run_id) WHERE gone IS NULL",
    # H.3: the evidence that was resolved, and never raises its hold again
    """CREATE TABLE hold_resolutions (
        run_id TEXT NOT NULL REFERENCES runs (run_id),
        cause TEXT NOT NULL,
        installation TEXT REFERENCES nodes (installation),
        evidence TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK (generation >= 1)
    ) STRICT""",
    "CREATE UNIQUE INDEX hold_resolutions_key ON hold_resolutions (run_id, cause, IFNULL(installation, ''), evidence)",
)

# for the consistency check: column -> (python type, nullable, minimum for an integer)
_S, _I = str, int
_TEXT, _MAYBE_TEXT = (_S, False, 0), (_S, True, 0)
_COUNT, _MAYBE_COUNT = (_I, False, 1), (_I, True, 1)  # a generation, an epoch or a journal position
_TIME, _MAYBE_TIME = (_I, False, 0), (_I, True, 0)

# the columns that migration 3 adds to the tables of schema 2, or gives another form
CHANGED_TYPES: Mapping[str, Mapping[str, tuple[type, bool, int]]] = {
    "catalogue_meta": {"position": _MAYBE_COUNT, "digest": _MAYBE_TEXT, "journal_id": _MAYBE_TEXT},
    "nodes": {"removed_generation": _MAYBE_COUNT},
    "runs": {"ended": _MAYBE_TEXT, "ended_generation": _MAYBE_COUNT},
    "command_bindings": {"epoch": _MAYBE_COUNT, "assignment_id": _MAYBE_TEXT},
    "verdicts": {"tuple_json": _MAYBE_TEXT, "final_position": _MAYBE_TIME, "cause": _MAYBE_TEXT, "clock": _MAYBE_TIME},
    "api_tokens": {"token_sha256": _MAYBE_TEXT, "void": _TIME},
    "enrolment_tokens": {"token_sha256": _MAYBE_TEXT, "void": _TIME},
    "node_keys": {"installation": _TEXT},
    "node_disconnects": {"installation": _MAYBE_TEXT},
    "request_bindings": {"installation": _MAYBE_TEXT},
    "audit_log": {"installation": _MAYBE_TEXT},
}
TYPES: Mapping[str, Mapping[str, tuple[type, bool, int]]] = {
    "outages": {
        "outage_id": _COUNT, "installation": _TEXT, "started": _TIME, "expiry": _TIME, "ended": _MAYBE_TIME,
    },
    "outage_epochs": {"outage_id": _COUNT, "run_id": _TEXT, "epoch": _COUNT, "expiry": _TIME},
    "intents": {
        "command_id": _TEXT, "run_id": _TEXT, "assignment_id": _MAYBE_TEXT, "epoch": _MAYBE_COUNT,
        "disposition": _MAYBE_TEXT, "outcome": _MAYBE_TEXT,
    },
    "restrictions": {
        "run_id": _TEXT, "epoch": _COUNT, "installation": _TEXT, "opened": _COUNT, "seen": _COUNT,
        "cleared": _MAYBE_COUNT, "cleared_by": _MAYBE_TEXT,
    },
    "orphans": {
        "installation": _TEXT, "assignment_id": _TEXT, "run_id": _TEXT, "epoch": _COUNT, "found": _TIME,
        "stop_reason": _MAYBE_TEXT, "gone": _MAYBE_COUNT,
    },
    "hold_resolutions": {
        "run_id": _TEXT, "cause": _TEXT, "installation": _MAYBE_TEXT, "evidence": _TEXT, "generation": _COUNT,
    },
}
