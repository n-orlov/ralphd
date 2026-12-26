"""B.6: the offline recovery of an admin token, ``--new-admin-token``."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import first_admin, start, tokens
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.protocol.clock import SystemClock
from ralphd.dist.store import catalogue as store
from tests.component.distributed.test_dist_admin import Served, served, short  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_first_admin import (
    DAY,
    MOMENTS,
    STEPS,
    UNSAFE,
    UNSAFE_FILES,
    Catalogue,
    Due,
    Dying,
    Killed,
    _config,
    _tree,
)
from tests.component.distributed.test_dist_under_the_stop import assert_starts_again

pytestmark = pytest.mark.component


@pytest.fixture
def catalogue(short):  # noqa: F811
    return Catalogue(short)


@pytest.fixture
def token_mode(monkeypatch):
    """The start as it will be once it takes `auth` `token`; the recovery itself needs no such thing."""
    monkeypatch.setattr(start, "check_modes_available", lambda config: None)


def _command(directory: Path, database: str, token_file: Path | str) -> list[str]:
    """The recovery's arguments, over a configuration with `auth` `token` and no `first_admin_file`."""
    return ["--new-admin-token", str(_config(directory, database, None)), "--token-file", str(token_file)]


def _recover(directory: Path, database: str, token_file: Path | str) -> int:
    return start.main(_command(directory, database, token_file))


def _files(database: str) -> dict[str, bytes]:
    """The bytes of the catalogue, its -wal and its -shm, of those that are there."""
    names = (database, f"{database}-wal", f"{database}-shm")
    return {name: Path(name).read_bytes() for name in names if os.path.exists(name)}


def _held(catalogue: Catalogue) -> list[list[tuple]]:
    queries = ("SELECT * FROM api_tokens ORDER BY token_id", "SELECT * FROM audit_log", "SELECT * FROM catalogue_meta")
    return [catalogue.read(query) for query in queries]


def _assert_usable(catalogue: Catalogue, file: Path) -> str:
    """The token in `file` is a live admin token of the catalogue, of seven days; returns its id."""
    data = file.read_bytes()
    assert data.endswith(b"\n") and data.count(b"\n") == 1
    token = data[:-1].decode("ascii")
    assert stat.S_IMODE(file.lstat().st_mode) == 0o600 and file.lstat().st_nlink == 1
    controller_id, token_id = tokens.named(token)
    assert controller_id == catalogue.id
    [(digest, role, actions, revoked, created, expires)] = catalogue.read(
        "SELECT token_sha256, role, actions, revoked_at, created_at, expires_at FROM api_tokens"
        f" WHERE token_id = '{token_id}'"
    )
    assert (digest, role, actions, revoked) == (hashlib.sha256(token.encode()).hexdigest(), "admin", None, None)
    assert expires - created == 7 * DAY and expires > SystemClock().time()
    assert token.encode() not in Path(catalogue.path).read_bytes()
    return token_id


def _assert_each_audited(catalogue: Catalogue) -> None:
    """Every token of the catalogue has its one accepted audit row, and the mark is set."""
    made = catalogue.read("SELECT token_id, creator FROM api_tokens ORDER BY token_id")
    rows = catalogue.read("SELECT target, principal, action, interface, outcome FROM audit_log ORDER BY target")
    action = {"offline": "new_admin_token", "bootstrap": "first_admin"}
    assert rows == [(token_id, creator, action[creator], "offline", "accepted") for token_id, creator in made]
    assert catalogue.mark() is not None


# -- (1) the recovery ----------------------------------------------------------------------------------


def test_the_command_publishes_commits_and_is_audited_as_offline(catalogue, token_mode):
    assert catalogue.start() == (0, True)
    mark, first = catalogue.mark(), catalogue.file.read_bytes()
    file = catalogue.files / "recovered"

    ran = subprocess.run(
        [sys.executable, "-m", "ralphd.dist.controller", *_command(catalogue.directory, catalogue.path, file)],
        capture_output=True, text=True,
    )

    assert (ran.returncode, ran.stderr) == (0, "")
    token_id = _assert_usable(catalogue, file)
    assert ran.stdout == f"{token_id}\n"
    assert catalogue.read(f"SELECT name, creator FROM api_tokens WHERE token_id = '{token_id}'") == [
        (f"offline-admin-{token_id}", "offline")
    ]
    assert catalogue.read(
        "SELECT principal, name, role, interface, action, request_id, outcome, state FROM audit_log"
        f" WHERE target = '{token_id}'"
    ) == [("offline", "offline", "admin", "offline", "new_admin_token", None, "accepted", "final")]
    assert catalogue.mark() == mark and catalogue.file.read_bytes() == first, "the first admin's were touched"
    _assert_each_audited(catalogue)
    assert_starts_again(catalogue.path, catalogue.directory)


def test_every_recovery_makes_a_token_of_its_own(catalogue):
    files = [catalogue.files / f"recovered-{n}" for n in range(3)]

    assert [_recover(catalogue.directory, catalogue.path, file) for file in files] == [0, 0, 0]

    assert len({_assert_usable(catalogue, file) for file in files}) == 3
    _assert_each_audited(catalogue)


def test_a_relative_path_is_of_the_working_directory(catalogue, monkeypatch):
    monkeypatch.chdir(catalogue.files)

    assert _recover(catalogue.directory, catalogue.path, "recovered") == 0

    _assert_usable(catalogue, catalogue.files / "recovered")


@pytest.mark.parametrize("barred_by", ["hold", "stop", "hold_and_stop"])
def test_it_works_under_a_hold_and_under_the_stop(served: Served, short, barred_by):  # noqa: F811
    served.register()
    served.assign()
    if "hold" in barred_by:
        served.hold("run-1")
    if "stop" in barred_by:
        served.stop()
    governed = ("jobs", "runs", "assignments", "holds", "stop", "nodes", "queue")
    before = {table: served.rows(f"SELECT * FROM {table}") for table in governed}
    file = short / "recovered"

    assert _recover(short, served.path, file) == 0

    token_id = tokens.named(file.read_text().strip())[1]
    assert served.rows("SELECT token_id, creator FROM api_tokens") == [(token_id, "offline")]
    assert served.rows("SELECT principal, action, target FROM audit_log ORDER BY number DESC LIMIT 1") == [
        ("offline", "new_admin_token", token_id)
    ]
    assert served.rows("SELECT first_admin_generation FROM catalogue_meta") == [(served.generation(),)]
    assert {table: served.rows(f"SELECT * FROM {table}") for table in governed} == before
    assert served.consistent() == []
    assert_starts_again(served.path, short)


# -- (2) what refuses it -------------------------------------------------------------------------------


def test_while_a_controller_runs_it_is_refused_controller_locked(catalogue, token_mode, capsys):
    file = catalogue.files / "recovered"
    seen: list[tuple] = []

    async def serve(controller, configured, ledger) -> None:
        before = ledger.read(lambda view: view.generation)
        capsys.readouterr()
        code = _recover(catalogue.directory, catalogue.path, file)
        seen.append((code, capsys.readouterr().err, ledger.read(lambda view: view.generation) - before))

    config = _config(catalogue.directory, catalogue.path, catalogue.file)
    assert start.main([str(config)], serve=serve) == 0

    [(code, err, commits)] = seen
    assert (code, commits) == (1, 0) and err.startswith("controller: controller_locked: ")
    assert not file.exists()


def _assert_unchanged(directory: Path, database: str, file: Path, reason: str, capsys) -> None:
    """The recovery is refused `reason` and changes no file of the catalogue, nor the token's directory."""
    tokens_there, held = _tree(file.parent), _files(database)

    assert _recover(directory, database, file) == 1

    assert capsys.readouterr().err.startswith(f"controller: {reason}: ")
    assert _tree(file.parent) == tokens_there and _files(database) == held


def test_a_catalogue_of_version_1_is_refused_and_not_migrated(short, capsys):  # noqa: F811
    due = Due(short)

    _assert_unchanged(due.directory, due.path, due.file, "catalogue_unsupported", capsys)

    assert due.version() == 1


def test_a_catalogue_of_a_newer_version_is_refused(catalogue, capsys):
    with closing(sqlite3.connect(catalogue.path, isolation_level=None)) as conn:
        conn.execute("UPDATE catalogue_meta SET schema_version = ?", (store.latest_version() + 1,))

    _assert_unchanged(catalogue.directory, catalogue.path, catalogue.files / "recovered", "catalogue_too_new", capsys)


@pytest.mark.parametrize("kind", UNSAFE_FILES)
def test_an_unsafe_file_is_refused_with_nothing_changed(catalogue, kind, capsys):
    UNSAFE_FILES[kind](catalogue.file, catalogue.id)

    _assert_unchanged(catalogue.directory, catalogue.path, catalogue.file, UNSAFE, capsys)


def test_a_token_the_catalogue_knows_is_refused(catalogue, capsys):
    assert _recover(catalogue.directory, catalogue.path, catalogue.file) == 0
    capsys.readouterr()

    _assert_unchanged(catalogue.directory, catalogue.path, catalogue.file, UNSAFE, capsys)


def test_a_catalogue_in_an_open_directory_is_refused(catalogue, capsys):
    file = catalogue.files / "recovered"
    catalogue.directory.chmod(0o755)
    try:
        assert _recover(catalogue.directory, catalogue.path, file) == 1
    finally:
        catalogue.directory.chmod(0o700)

    assert capsys.readouterr().err.startswith("controller: directory_not_private: ")
    assert not file.exists() and catalogue.read("SELECT * FROM api_tokens") == []


@pytest.mark.parametrize(
    "arguments",
    [
        ["--new-admin-token"],
        ["--new-admin-token", "config"],
        ["--new-admin-token", "config", "--token-file"],
        ["--new-admin-token", "config", "--token-file", ""],
        ["--new-admin-token", "config", "file"],
        ["--init", "--new-admin-token", "config", "--token-file", "file"],
    ],
)
def test_an_incomplete_command_is_refused_with_the_usage(arguments, capsys):
    assert start.main(arguments) == start.EXIT_BAD_CONFIG

    assert "--new-admin-token <config> --token-file <new path>" in capsys.readouterr().err


# -- (3) before the first start ------------------------------------------------------------------------


def test_without_the_mark_it_sets_the_mark_and_the_start_step_mints_nothing(catalogue):
    file = catalogue.files / "recovered"
    assert catalogue.mark() is None

    assert _recover(catalogue.directory, catalogue.path, file) == 0

    token_id = _assert_usable(catalogue, file)
    assert catalogue.read("SELECT created_generation FROM api_tokens") == [(catalogue.mark(),)]
    held = _held(catalogue)

    conn = start.open_catalogue(catalogue.path)
    try:
        first_admin.start_step(Controller(clock=SystemClock()), Ledger(conn), str(catalogue.file))
    finally:
        conn.close()

    assert _held(catalogue) == held and not catalogue.file.exists()
    assert catalogue.read("SELECT token_id FROM api_tokens") == [(token_id,)]


# -- (4) kills -----------------------------------------------------------------------------------------


def _killed_recovery(catalogue: Catalogue, file: Path, step: str, moment: str) -> None:
    """A recovery that dies before or after `step`, `commit` being the ledger's."""
    conn = start.open_catalogue(catalogue.path)
    fs = Dying(step, moment)
    ledger = Ledger(conn)
    commit = ledger.transition
    ledger.transition = lambda decide: fs.around("commit", lambda: commit(decide))
    try:
        with pytest.raises(Killed):
            first_admin.recover(Controller(clock=SystemClock()), ledger, str(file), fs)
    finally:
        conn.close()
    assert fs.died


def _assert_a_second_call_ends_well(catalogue: Catalogue, file: Path, capsys) -> None:
    """A second call with the same path: it adopts what was not committed, or, the commit having
    happened, refuses a path that is not new, the file's token being usable already."""
    published = file.read_bytes() if file.exists() else None
    committed = catalogue.read("SELECT token_id FROM api_tokens")

    code = _recover(catalogue.directory, catalogue.path, file)

    if committed:
        assert code == 1 and UNSAFE in capsys.readouterr().err
        assert catalogue.read("SELECT token_id FROM api_tokens") == committed
    else:
        assert code == 0
    if published is not None:  # what reached the final name is the token
        assert file.read_bytes() == published
    _assert_usable(catalogue, file)
    _assert_each_audited(catalogue)
    assert sorted(p.name for p in catalogue.files.iterdir()) == [file.name], "a temporary file stayed"


@pytest.mark.parametrize("moment", MOMENTS)
@pytest.mark.parametrize("step", STEPS)
def test_after_a_kill_at_any_step_a_second_call_ends_with_a_usable_token(catalogue, step, moment, capsys):
    file = catalogue.files / "recovered"
    _killed_recovery(catalogue, file, step, moment)

    _assert_a_second_call_ends_well(catalogue, file, capsys)


@pytest.mark.parametrize("moment", MOMENTS)
@pytest.mark.parametrize("step", ["fsync_dir", "commit"])
def test_a_kill_while_a_token_is_adopted_loses_nothing(catalogue, step, moment, capsys):
    file = catalogue.files / "recovered"
    _killed_recovery(catalogue, file, "rename_new", "after")
    _killed_recovery(catalogue, file, step, moment)

    _assert_a_second_call_ends_well(catalogue, file, capsys)


@pytest.mark.parametrize("moment", MOMENTS)
def test_a_kill_while_a_leftover_is_removed_loses_nothing(catalogue, moment, capsys):
    file = catalogue.files / "recovered"
    _killed_recovery(catalogue, file, "fsync", "after")
    _killed_recovery(catalogue, file, "unlink", moment)

    _assert_a_second_call_ends_well(catalogue, file, capsys)


@pytest.mark.parametrize("moment", MOMENTS)
def test_after_a_kill_around_the_commit_a_new_path_gets_a_second_token(catalogue, moment):
    lost, file = catalogue.files / "recovered", catalogue.files / "again"
    _killed_recovery(catalogue, lost, "commit", moment)

    assert _recover(catalogue.directory, catalogue.path, file) == 0

    _assert_usable(catalogue, file)
    _assert_each_audited(catalogue)
    [(made,)] = catalogue.read("SELECT COUNT(*) FROM api_tokens")
    assert made == (2 if moment == "after" else 1)
