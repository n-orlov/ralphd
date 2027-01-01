"""C.8, C.2: a version 1 catalogue that is not drained, or whose id has not the form, is refused a migration.

Each catalogue is made by migration 1 alone and is consistent: a1 starts from every one of them. The
refusal is of a private copy, so the files stay byte for byte as they were.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from ralphd.dist.protocol import codec
from ralphd.dist.protocol.names import MAX_NAME_BYTES
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import consistency, schema2, upgrading

pytestmark = pytest.mark.component

CATALOGUE_ID = "0123456789abcdef0123456789abcdef"
PAYLOAD = b"{}"
SHA = hashlib.sha256(PAYLOAD).hexdigest()
TUPLE = codec.canonical_dumps(
    {"assignment": "a-1", "epoch": 1, "outcome": "succeeded", "evidence": "child", "final": 0}
).decode()


def _job(number: int) -> str:
    return f"INSERT INTO jobs VALUES ('job-{number}', x'7b7d', '{SHA}', NULL, 'run-{number}', 2)"


# one settled run: its verdict, the pending row a1 leaves beside it, and an answered command
SETTLED: tuple[str, ...] = (
    "INSERT INTO nodes VALUES ('node-a', 'inst-a', 1)",
    _job(1),
    "INSERT INTO runs VALUES ('run-1', 'job-1', 'node-a', 'inst-a', 2)",
    f"INSERT INTO assignments VALUES ('a-1', 'run-1', 'job-1', 1, 'node-a', 'inst-a', '{{cid}}', 3, x'7b7d', '{SHA}', 'accepted')",
    "INSERT INTO command_bindings VALUES ('c-1', 'run-1', 1, 'a-1', 'note', '{}', 4, '{\"ok\":true}')",
    f"INSERT INTO verdicts VALUES ('run-1', 1, 'a-1', 'succeeded', '{TUPLE}', 0, 5)",
    f"INSERT INTO completion_pending VALUES ('a-1', 'run-1', 1, 'succeeded', 'child', 0, '{TUPLE}')",
    "UPDATE catalogue_meta SET generation = 20",
)
LONG_NAME = "n" * (MAX_NAME_BYTES + 1)
LONG_IDENTITY = "é" * ((MAX_NAME_BYTES + 1) // 2)  # bytes are what is bounded
STATES: dict[str, tuple[tuple[str, ...], str]] = {
    "stop": (("INSERT INTO stop VALUES (1, 'gen_ahead', '{}', 9)",), "the catalogue is stopped (gen_ahead)"),
    "hold": (
        ("INSERT INTO holds VALUES ('run-1', 'history_conflict', 'inst-a', '{}', 9)",),
        "run run-1 is held (history_conflict)",
    ),
    "queued_run": (
        (_job(2), "INSERT INTO queue (job_id, node) VALUES ('job-2', NULL)"),
        "run run-2 is queued",
    ),
    "missing_verdict": (
        (
            _job(2),
            "INSERT INTO runs VALUES ('run-2', 'job-2', 'node-a', 'inst-a', 2)",
            f"INSERT INTO assignments VALUES ('a-2', 'run-2', 'job-2', 1, 'node-a', 'inst-a', '{{cid}}', 3, x'7b7d', '{SHA}', 'sent')",
        ),
        "assignment a-2 of run run-2 has no verdict",
    ),
    "unanswered_command": (
        ("INSERT INTO command_bindings VALUES ('c-2', 'run-1', 1, 'a-1', 'note', '{}', 6, NULL)",),
        "command 'c-2' of run run-1 is unanswered",
    ),
    "long_name": (
        (f"INSERT INTO nodes VALUES ('{LONG_NAME}', 'inst-b', 1)",),
        f"node name '{'n' * 64}...' is 256 bytes, over 255",
    ),
    "long_identity": (
        (f"INSERT INTO nodes VALUES ('node-b', '{LONG_IDENTITY}', 1)",),
        "the identity of node 'node-b' is 256 bytes, over 255",
    ),
}
PERMANENT = ("stop", "hold", "long_name", "long_identity")


def _catalogue(directory: Path, *statements: str, cid: str = CATALOGUE_ID) -> Path:
    path = directory / "catalogue.db"
    path.touch()
    store.create_catalogue(path, cid, store.MIGRATIONS[:1]).close()
    conn = sqlite3.connect(path, isolation_level=None)
    for statement in (*SETTLED, *statements):
        conn.execute(statement.replace("{cid}", cid))
    conn.close()
    return path


def _files(path: Path) -> dict[str, object]:
    out: dict[str, object] = {"listing": sorted(p.name for p in path.parent.iterdir())}
    for member in sorted(path.parent.iterdir()):
        out[member.name] = (member.read_bytes(), member.stat().st_mtime_ns)
    return out


def test_a_drained_catalogue_may_be_migrated(tmp_path):
    path = _catalogue(tmp_path, f"INSERT INTO nodes VALUES ('{'m' * MAX_NAME_BYTES}', 'inst-b', 1)")
    result = upgrading.inspect_upgrade(path)
    assert result.ok, result.detail
    assert (result.catalogue_id, result.schema_version) == (CATALOGUE_ID, 1)


@pytest.mark.parametrize("state", STATES)
def test_an_undrained_state_is_refused_and_changes_nothing(tmp_path, state):
    statements, cause = STATES[state]
    path = _catalogue(tmp_path, *statements)
    assert consistency.classify_with_consistency(path).ok, "a1 itself starts from this file"
    before = _files(path)
    result = upgrading.inspect_upgrade(path)
    assert result.reason == "upgrade_needs_drain"
    assert f"this catalogue is a1's and is not drained: {cause}." in result.detail
    assert ("can never be drained" in result.detail) is (state in PERMANENT)
    assert ("Start the old version again, let each run finish or abort it" in result.detail) is (state not in PERMANENT)
    assert _files(path) == before


def test_every_cause_is_named_with_its_run(tmp_path):
    statements = [s for name in ("unanswered_command", "queued_run", "long_name") for s in STATES[name][0]]
    detail = upgrading.inspect_upgrade(_catalogue(tmp_path, *statements)).detail
    for name in ("unanswered_command", "queued_run", "long_name"):
        assert STATES[name][1] in detail
    assert "can never be drained" in detail and "Start the old version again" in detail


@pytest.mark.parametrize("cid", ["cat-0001", "0" * 31, "0" * 33, "g" * 32, "0" * 32 + "\n"])
def test_an_id_of_another_form_is_refused_and_changes_nothing(tmp_path, cid):
    path = _catalogue(tmp_path, *STATES["queued_run"][0], cid=cid)
    assert consistency.classify_with_consistency(path).ok
    before = _files(path)
    result = upgrading.inspect_upgrade(path)
    assert result.reason == "catalogue_unsupported"
    assert "is not 32 hexadecimal characters" in result.detail
    assert _files(path) == before


def test_an_inconsistent_catalogue_keeps_its_own_refusal(tmp_path):
    path = _catalogue(tmp_path, *STATES["queued_run"][0], "DELETE FROM verdicts", "DELETE FROM completion_pending",
                      "INSERT INTO event_cursors VALUES ('run-1', 1, 3)")
    assert upgrading.inspect_upgrade(path).reason == "catalogue_inconsistent"


def test_a_version_2_catalogue_is_not_judged_again(tmp_path):
    path = _catalogue(tmp_path, *STATES["queued_run"][0])
    conn = store.open_connection(path)
    store.migrate(conn, store.MIGRATIONS[:2])
    conn.close()
    result = upgrading.inspect_upgrade(path, migrations=store.MIGRATIONS[:2])
    assert result.ok, result.detail
    assert result.schema_version == 2
