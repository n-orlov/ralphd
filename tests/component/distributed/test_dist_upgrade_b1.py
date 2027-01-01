"""The upgrade of b1's catalogue (B.5), `store/from_b1.py`, on real files: what it leaves, and what it refuses
with nothing changed. A kill everywhere in it is in `test_dist_upgrade_b1_kills.py`, the table of failed
steps in `test_dist_upgrade_b1_faults.py` and row 0 over it in `test_startup_table.py`.

The command that upgrades is the product's. The catalogue of version 2 is `b1_stores.b1_catalogue`, and once the one
that this build's own processes write.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import os
import re
import sqlite3
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start as command
from ralphd.dist.lock import try_lock_directory
from ralphd.dist.protocol.durable import Filesystem
from ralphd.dist.store import catalogue as store, schema2
from ralphd.dist.store import classify as cls
from ralphd.dist.store import from_b1, initialise, journal, mark
from tests.component.distributed.b1_stores import (
    SECRETS,
    STATEMENTS,
    STEPS,
    Installation,
    killed,
    token_hash,
)
from tests.component.distributed.test_dist_init import MIGRATIONS, committed
from tests.component.distributed.test_dist_loopback import NODE, RUN, loopback
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

# the step that makes the upgrading mark durable
MARKED = STEPS.index(("fsync_dir", "marks")) + 1


def b1_rows(path: str) -> dict[str, list[tuple]]:
    """Every row of every table of the catalogue at `path`, by b1's columns, with its rowid where it has one."""
    conn = sqlite3.connect(path)
    try:
        out = {}
        for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name").fetchall():
            if table.startswith("sqlite_") or table == "catalogue_meta":
                continue
            [(without_rowid,)] = conn.execute("SELECT wr FROM pragma_table_list(?) WHERE schema = 'main'", (table,))
            order, columns = ("1, 2", "*") if without_rowid else ("rowid", "rowid, *")
            out[table] = conn.execute(f"SELECT {columns} FROM {table} ORDER BY {order}").fetchall()
        return out
    finally:
        conn.close()


# --- a finished upgrade --------------------------------------------------------------------------------


def test_an_ordinary_start_upgrades_b1s_drained_catalogue(tmp_path, capsys):
    one = Installation(tmp_path / "one")
    before = b1_rows(one.paths.catalogue)
    meta = "SELECT catalogue_id, generation, first_admin_generation, upgraded_generation FROM catalogue_meta"
    held = one.rows(meta)

    one.started(capsys)

    one.stores()
    assert (os.stat(one.disk / "marks").st_mode & 0o777, os.stat(one.disk / "journal").st_mode & 0o777) == (
        0o700, 0o700)
    assert one.rows(meta) == held
    after = b1_rows(one.paths.catalogue)
    for table, rows in before.items():  # migration 3 adds columns: b1's stay as they were, rowids included
        assert [row[:len(rows[0])] for row in after[table]] == rows if rows else True, table
        assert len(after[table]) == len(rows), table
    init, everything = one.entries()
    assert init.facts == (journal.init_fact(one.mark().journal, held[0][0]),)
    assert all(statement.counted for statement in everything.statements)
    # b1 refuses what this leaves: its newest migration is an earlier one
    assert cls.classify(one.paths.catalogue, migrations=store.MIGRATIONS[:2]).reason == cls.TOO_NEW
    # a second start is an ordinary one
    left = one.stores()
    one.started(capsys)
    assert one.stores() == left


def test_what_b1_never_recorded_is_unknown_and_nothing_else_is(tmp_path, capsys):
    one = Installation(tmp_path / "one")
    one.started(capsys)
    facts: dict[str, list] = {}
    for fact in one.entries()[1].facts:
        facts.setdefault(fact["fact"], []).append(fact)

    assert [(f["request"], f["principal"]) for f in facts["reserve"]] == [(None, None)] * 3
    assert [(f["cause"], f["clock"]) for f in facts["verdict"]] == [(None, None)] * 3
    assert [f["tuple"]["outcome"] for f in facts["verdict"]] == ["failed", "succeeded", "aborted"]
    # a1's command has no principal; b1 recorded its own commands'
    assert {f["command"]: f["principal"] for f in facts["command"]} == {
        "legacy-1": None, "cmd-2": "local", "cmd-3": "tok-1"}
    assert [(f["command"], f["answer"]) for f in facts["command_answer"]] == [
        ("legacy-1", {"ok": True}), ("cmd-2", {"ok": True}), ("cmd-3", {"ok": True})]
    assert [(f["assignment"], f["epoch"]) for f in facts["accept"]] == [("as-1", 1), ("as-2", 2)]
    assert [(f["name"], f["public_key"] and f["public_key"][:2], f["state"]) for f in facts["node"]] == [
        ("node-a", "a1", "dead"), ("node-a", "a2", "registered"),
        ("node-b", "b1", "dead"), ("node-b", "b2", "revoked"),
        ("node-c", None, "registered"),
        ("node-d", None, "revoked"),
    ]
    assert set(facts) == {"node", "reserve", "accept", "verdict", "command", "command_answer"}


def test_no_token_and_no_digest_of_one_is_in_the_journal_or_the_mark(tmp_path, capsys):
    one = Installation(tmp_path / "one")
    hashes = "SELECT token_id, token_sha256 FROM api_tokens UNION ALL SELECT token_id, token_sha256"
    hashes += " FROM enrolment_tokens ORDER BY 1"
    held = one.rows(hashes)

    one.started(capsys)

    assert one.rows(hashes) == held  # the catalogue keeps them: the tokens go on working
    written = b"".join(path.read_bytes() for path in one.disk.rglob("*") if path.is_file())
    for secret in (*SECRETS, *(digest for _, digest in held), token_hash("gone")):
        assert secret.encode() not in written
    everything = one.entries()[1]
    tokens = {
        table: [
            dict(zip(re.search(r"\((.*?)\) VALUES", one.sql).group(1).split(", "), one.params, strict=True))
            for one in everything.statements if one.sql.startswith(f"INSERT INTO {table} ")
        ]
        for table in ("api_tokens", "enrolment_tokens")
    }
    assert [(row["token_sha256"], row["void"]) for rows in tokens.values() for row in rows] == [(None, 1)] * 5
    assert [row["state"] for row in tokens["enrolment_tokens"]] == ["closed", "used", "closed"]


def test_the_entry_has_every_counted_table_and_says_a_hold(tmp_path):
    """b1's drain check refuses a held run, so the upgrade meets none; the entry is made from what the
    catalogue has all the same."""
    one = Installation(tmp_path / "one")
    committed(one.paths.catalogue, "INSERT INTO holds VALUES ('run-1', 'history_conflict', 'inst-a', '{}', 9)")
    conn = store.open_connection(one.paths.catalogue)
    try:
        store.migrate(conn, MIGRATIONS)
        statements, facts = from_b1.entry_of(conn)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        conn.close()
    assert [fact for fact in facts if fact["fact"] == "hold"] == [{
        "fact": "hold", "run": "run-1", "cause": "history_conflict", "installation": "inst-a", "evidence": "{}",
        "epochs": [1, 2],
    }]
    assert set(from_b1.TABLES) == {
        name for name in tables
        if not name.startswith("sqlite_") and name != "catalogue_meta" and name not in from_b1.EXCEPTIONS.tables}
    assert any(statement.sql.startswith("INSERT INTO holds ") for statement in statements)


def as_b1s(written: Path) -> None:
    """The catalogue at `written` as b1 keeps it: the same rows of b1's tables, by b1's columns."""
    with contextlib.closing(sqlite3.connect(written)) as conn:
        [(cid,)] = conn.execute("SELECT catalogue_id FROM catalogue_meta").fetchall()
    newer = written.rename(written.with_name("newer"))
    written.touch(mode=0o600)
    store.create_catalogue(written, cid, store.MIGRATIONS[:2]).close()
    with contextlib.closing(sqlite3.connect(written, isolation_level=None)) as conn:
        conn.execute("ATTACH ? AS newer", (str(newer),))
        for table in (*store.V1_TABLES, *schema2.TABLES):
            columns = ", ".join(row[1] for row in conn.execute(f"PRAGMA main.table_info({table})"))
            conn.execute(f"DELETE FROM main.{table}")
            conn.execute(f"INSERT INTO main.{table} ({columns}) SELECT {columns} FROM newer.{table}")
        conn.execute("UPDATE main.catalogue_meta SET schema_version = 2")
    newer.unlink()


def test_the_upgrade_takes_the_catalogue_that_b1s_own_processes_write(tmp_path, capsys):
    """A history that a controller, worker and launcher write, put back into b1's tables: a registration with
    its key, a run with two commands that fails, its resumption."""

    async def history() -> bytes:
        async with loopback(node_auth="key") as one:
            await one.join()
            await one.linked()
            fails = {"events": 2, "hold_at": 1, "hold_timeout": 600, "outcome": "failed"}
            # on the socket from this process: a client's process for each request is most of the test's time
            async def ask(verb: str, **arguments):
                return await asyncio.to_thread(one.look, verb, **arguments)  # the relay goes on meanwhile

            await ask("submit", id="s-1", run=RUN, payload=fails, node=NODE)
            await one.committed(1)
            for name, kind in (("note-1", "note"), ("release-1", "release")):
                async def answered(name=name, kind=kind) -> None:
                    while (await ask("command", id=name, run=RUN, kind=kind, arguments={}))["state"] == "pending":
                        pass

                await asyncio.wait_for(answered(), wait_bound())

            def settled() -> bool | None:
                return bool(one.look("catalogue")["completion_pending"]) or None

            await wait_for_event_async(settled, what="the verdict")
            for role in ("worker", "launcher", "controller"):
                one.kill(role)
            conn = sqlite3.connect(one.directory / "catalogue.db")
            copy = sqlite3.connect(tmp_path / "written.db")
            with copy:
                conn.backup(copy)
            copy.close()
            conn.close()
        as_b1s(tmp_path / "written.db")
        return (tmp_path / "written.db").read_bytes()

    written = asyncio.run(history())
    (tmp_path / "written.db").unlink()
    one = Installation(tmp_path / "one")
    one.config = {"auth": "none", "node_auth": "key"}
    Path(one.paths.catalogue).write_bytes(written)
    before = b1_rows(one.paths.catalogue)
    written_to = ("jobs", "runs", "nodes", "assignments", "verdicts", "command_bindings", "node_keys", "audit_log")
    assert [table for table in written_to if not before[table]] == []

    one.started(capsys)

    one.stores()
    facts = [fact["fact"] for fact in one.entries()[1].facts]
    assert facts == ["node", "reserve", "accept", "verdict", "command", "command", "command_answer",
                     "command_answer"]


# --- what is refused, with nothing changed -------------------------------------------------------------

UNDRAINED = {
    "a-stop": (["INSERT INTO stop VALUES (1, 'gen_ahead', '{}', 29)"], [], ["the catalogue is stopped (gen_ahead)"]),
    "a-hold": (
        ["INSERT INTO holds VALUES ('run-1', 'history_conflict', 'inst-a', '{}', 29)"], [],
        ["run run-1 is held (history_conflict)"]),
    "a-queued-run": (
        ["INSERT INTO queue (position, job_id, node) VALUES (9, 'job-2', NULL)"], ["run run-2 is queued"], []),
    "a-run-without-its-verdict": (
        ["DELETE FROM verdicts WHERE run_id = 'run-2'"], ["assignment as-3 of run run-2 has no verdict"], []),
}
UNDRAINED["a-stop-beside-an-unfinished-run"] = tuple(  # type: ignore[assignment]
    a + b for a, b in zip(UNDRAINED["a-stop"], UNDRAINED["a-run-without-its-verdict"], strict=True))
UNDRAINED["a-hold-beside-an-unfinished-run"] = tuple(  # type: ignore[assignment]
    a + b for a, b in zip(UNDRAINED["a-hold"], UNDRAINED["a-queued-run"], strict=True))


@pytest.mark.parametrize("directories", [False, True], ids=["as-b1-leaves-it", "the-directories-made"])
@pytest.mark.parametrize("state", UNDRAINED)
def test_an_undrained_catalogue_of_b1_is_refused_by_name_and_stays(tmp_path, capsys, state, directories):
    statements, drainable, permanent = UNDRAINED[state]
    one = Installation(tmp_path / "one", directories=directories)
    committed(one.paths.catalogue, *statements)
    held = one.files()

    reason, said = one.refused(capsys)

    assert reason == "upgrade_needs_drain", said
    assert "this catalogue is b1's and is not drained." in said and "nothing was changed" in said
    still = f" Still to drain, with b1 running: {'; '.join(drainable)}."
    never = f" Can't be drained, on b1 either, so this catalogue stays on b1: {'; '.join(permanent)}."
    assert (still in said) is bool(drainable), said
    assert (never in said) is bool(permanent), said
    assert ("Still to drain" in said, "stays on b1" in said) == (bool(drainable), bool(permanent))
    assert "upgrade the controller first, with every worker and launcher still stopped" in said
    assert one.files() == held  # no mark, no journal and no directory made
    assert one.served == 0
    # the other forms say what a start would say, and change nothing either
    assert "a start refuses upgrade_needs_drain" in one.refused(capsys, "init")[1]
    assert one.refused(capsys, "recover")[0] == "upgrade_needs_drain"
    assert one.files() == held


def test_b1_that_still_runs_keeps_the_upgrade_out(tmp_path, capsys):
    one = Installation(tmp_path / "one")
    lock = command.take_lock(one.paths.catalogue)  # b1 holds it for its life
    try:
        held = one.files()
        assert one.refused(capsys)[0] == "controller_locked"
        assert one.files() == held
    finally:
        lock.release()
    one.started(capsys)


class Between(Filesystem):
    """Another controller comes, by `comes`, just before the journal's directory gets its name; `locked` says
    whether its lock was held once it had it."""

    def __init__(self, comes=lambda: None) -> None:
        self.comes, self.locked = comes, None

    def rename_new(self, source: str, target: str) -> None:
        if os.path.basename(target) == "journal":
            self.comes()
        super().rename_new(source, target)
        if os.path.basename(target) == "journal":
            self.locked = try_lock_directory(target) is None


def test_the_journals_directory_has_its_name_only_with_its_lock_held(tmp_path, capsys):
    one = Installation(tmp_path / "one")
    one.fs = Between()
    one.started(capsys)
    assert one.fs.locked is True
    one.stores()


def test_another_controller_that_makes_the_journals_directory_first_keeps_it(tmp_path, capsys, agreeing_stores):
    """One that runs there has the lock; of one that is gone again the stores are read, and not taken."""
    one = Installation(tmp_path / "one")
    held = one.files()
    lock = []

    def runs() -> None:
        initialise.make_directories(os.path.dirname(one.paths.journal))
        lock.append(try_lock_directory(os.path.dirname(one.paths.journal)))

    one.fs = Between(runs)
    assert one.refused(capsys)[0] == "controller_locked"
    lock[0].release()
    assert {name: data for name, data in one.files().items() if not name.startswith("disk/")} == {
        name: data for name, data in held.items() if not name.startswith("disk/")}
    assert os.listdir(one.disk) == ["journal"] and one.mark() is None

    two = Installation(tmp_path / "two")
    others = two.root / "state" / "others.db"
    agreeing_stores.damaged(two.paths.catalogue)  # it ends beside the journal of the other
    left = []

    def ran() -> None:
        initialise.make_directories(*(os.path.dirname(path) for path in (two.paths.journal, two.paths.mark)))
        initialise.init(
            dataclasses.replace(two.paths, catalogue=str(others)), migrations=MIGRATIONS, now=lambda: 7)
        left.append(two.files())

    two.fs = Between(ran)
    reason, said = two.refused(capsys)
    assert reason == "catalogue_foreign" and "nothing was changed" in said, said
    # the directory this start was making under a temporary name is gone too
    assert left[0].pop("disk/.journal.tmp", "not there") is None
    assert two.files() == left[0]
    assert two.served == one.served == 0


def test_a_catalogue_of_version_1_is_refused_as_b1s_to_upgrade(tmp_path, capsys):
    one = Installation(tmp_path / "one")
    cid = one.rows("SELECT catalogue_id FROM catalogue_meta")[0][0]
    os.unlink(one.paths.catalogue)
    Path(one.paths.catalogue).touch(mode=0o600)
    store.create_catalogue(one.paths.catalogue, cid, store.MIGRATIONS[:1]).close()
    held = one.files()

    reason, said = one.refused(capsys)

    assert reason == "mark_missing" and "b1's version upgrades it first" in said, said
    assert one.files() == held


@pytest.mark.parametrize("directories", [False, True], ids=["as-b1-leaves-it", "the-directories-made"])
def test_a_first_admin_file_that_b1_would_refuse_is_refused_before_anything_is_written(
    tmp_path, capsys, directories
):
    one = Installation(tmp_path / "one", directories=directories)
    committed(one.paths.catalogue, "UPDATE catalogue_meta SET first_admin_generation = NULL",
              "DELETE FROM api_tokens WHERE token_id = 'tok-1'",
              "UPDATE command_bindings SET principal = 'local' WHERE principal = 'tok-1'",
              "UPDATE request_bindings SET principal = 'local' WHERE principal = 'tok-1'",
              "UPDATE api_tokens SET creator = 'local' WHERE creator = 'tok-1'")
    committed(one.paths.catalogue, "DROP TRIGGER audit_log_no_update",
              "UPDATE audit_log SET principal = 'local' WHERE principal = 'tok-1'",
              "CREATE TRIGGER audit_log_no_update BEFORE UPDATE ON audit_log BEGIN SELECT RAISE(ABORT, 'no'); END")
    first = one.root / "first-admin"
    first.write_text("not a token\n")
    first.chmod(0o600)
    one.config = {"auth": "token", "node_auth": "none", "first_admin_file": str(first)}
    held = one.files()

    reason, said = one.refused(capsys)

    assert reason == "first_admin_file_unsafe", said
    assert one.files() == held


@pytest.mark.parametrize("where", ["ahead-of-the-position", "once-the-mark-is-upgrading", "in-the-migration"])
def test_a_catalogue_lost_in_between_is_refused_and_not_initialised(tmp_path, capsys, agreeing_stores, where):
    one = Installation(tmp_path / "one")
    killed(one, where if where in STATEMENTS else f"after-{MARKED}")
    assert one.mark().state == mark.UPGRADING
    for path in (one.paths.catalogue, f"{one.paths.catalogue}-wal", f"{one.paths.catalogue}-shm"):
        Path(path).unlink(missing_ok=True)
    held = one.files()

    for form in ("start", "init", "recover"):
        reason, said = one.refused(capsys, form)
        assert reason in ("upgrade_unfinished", "already_initialised"), (form, said)
        assert "upgrade_unfinished" in said and one.paths.catalogue in said
        assert one.files() == held, form
    assert not Path(one.paths.catalogue).exists()
    if where == "ahead-of-the-position":  # the journal is there, and no catalogue to compare it with
        agreeing_stores.damaged(one.paths.catalogue)


def test_b1s_catalogue_put_back_is_taken_only_if_the_journal_repeats_it(tmp_path, capsys, agreeing_stores):
    one = Installation(tmp_path / "one")
    kept = Path(one.paths.catalogue).read_bytes()
    killed(one, "ahead-of-the-position")
    other = Installation(tmp_path / "other")
    committed(other.paths.catalogue, "UPDATE catalogue_meta SET generation = 31")

    def put(data: bytes) -> None:
        for path in (f"{one.paths.catalogue}-wal", f"{one.paths.catalogue}-shm"):
            Path(path).unlink(missing_ok=True)
        Path(one.paths.catalogue).write_bytes(data)

    put(Path(other.paths.catalogue).read_bytes())
    held = one.files()
    reason, said = one.refused(capsys)
    assert reason == "upgrade_unfinished" and "was made from another catalogue" in said, said
    assert one.files() == held

    put(kept)  # the one that the journal was made from: migrated again, to the same rows
    one.started(capsys)
    one.stores()


def test_b1_that_ran_again_during_an_unfinished_upgrade_has_to_drain_again(tmp_path, capsys, agreeing_stores):
    one = Installation(tmp_path / "one")
    killed(one, f"after-{MARKED}")
    committed(one.paths.catalogue, "INSERT INTO queue (position, job_id, node) VALUES (9, 'job-2', NULL)")
    held = one.files()
    reason, said = one.refused(capsys)
    assert reason == "upgrade_needs_drain" and "run run-2 is queued" in said, said
    assert one.files() == held

    committed(one.paths.catalogue, "DELETE FROM queue")
    one.started(capsys)
    one.stores()


def test_the_offline_tool_makes_no_directory_over_b1s_drained_catalogue(tmp_path, capsys):
    one = Installation(tmp_path / "one")
    held = one.files()
    assert "a recovery migrates nothing" in one.refused(capsys, "recover")[1]
    assert one.files() == held and not (one.root / "token").exists()
    one.started(capsys)


def test_the_offline_tool_writes_nothing_over_an_unfinished_upgrade(tmp_path, capsys, agreeing_stores):
    one = Installation(tmp_path / "one")
    killed(one, "ahead-of-the-position")
    held = one.files()
    reason, said = one.refused(capsys, "recover")
    assert reason == "upgrade_unfinished" and "an ordinary start continues it" in said, said
    assert one.files() == held
    one.started(capsys)
    one.stores()
