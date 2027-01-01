"""C.8, B.5: what a1 left is b1's version's to upgrade first.

The controller's own start refuses an a1 catalogue, drained or not, and a1's worker and launcher directories
are refused as unmarked. The drained case runs real processes over an installation made as a1 writes one
(`as_a1`). a1 wrote the same files in an older
shape: a catalogue of version 1, no format marks, no principal in any record of a command, no history field
in an assignment's record and nothing of a run's history but what its engine's source holds.
"""

from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.protocol import codec, frames, upgrade
from ralphd.dist.protocol.durable import read_record, write_record
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import consistency
from ralphd.testing.distfake.proxy import of_type
from tests.component.distributed import journalled, stores_agree
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixture
from tests.component.distributed.test_dist_loopback import NODE, RUN, Loopback, loopback
from tests.component.distributed.test_dist_upgrade_check import STATES, _catalogue
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

DONE, AFTER = "run-ok", "run-after"
# the failed run, held after its first event so that it takes a command
FAILS = {"events": 2, "hold_at": 1, "hold_timeout": 600, "outcome": "failed"}


def _a1_config(directory: Path, path: Path) -> Path:
    """A controller's configuration with a1's keys and no others."""
    config = directory / "controller.json"
    config.write_bytes(codec.canonical_dumps({
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": str(path), **journalled.directories(str(path)),
        "admin_socket": str(directory / "admin.sock"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
    }))
    return config


@pytest.mark.parametrize("state", STATES)
def test_the_controller_does_not_start_over_an_a1_catalogue(state, short, capsys) -> None:  # noqa: F811
    statements, cause = STATES[state]
    path = _catalogue(short, *statements)
    before = path.read_bytes()
    served: list[str] = []

    async def serve(controller, config, ledger) -> None:
        served.append("controller")

    assert start.main([str(_a1_config(short, path))], serve=serve) == start.EXIT_REFUSED

    refused = capsys.readouterr().err
    # a catalogue of a1's, drained or not, is b1's version's to upgrade first (P.3 row 3)
    assert refused.startswith("controller: mark_missing: "), (cause, refused)
    assert "which is of version 1: b1's version upgrades it first" in refused
    assert served == []
    assert path.read_bytes() == before
    assert sorted(p.name for p in short.glob("catalogue.db*") if p.stat().st_size) == ["catalogue.db"]
    assert consistency.classify_with_consistency(path).ok, "a1 itself starts from this file"


def _version_1(path: Path) -> None:
    """The catalogue at `path` as one of version 1 with the rows its version 1 tables hold."""
    with closing(sqlite3.connect(path)) as conn:  # a killed controller's log goes into the file
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        [(cid,)] = conn.execute("SELECT catalogue_id FROM catalogue_meta").fetchall()
    newer = path.rename(path.with_name("newer.db"))
    path.touch(mode=0o600)
    store.create_catalogue(path, cid, store.MIGRATIONS[:1]).close()
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        conn.execute("ATTACH ? AS newer", (str(newer),))
        for table in store.V1_TABLES:
            columns = ", ".join(row[1] for row in conn.execute(f"PRAGMA main.table_info({table})"))
            conn.execute(f"DELETE FROM main.{table}")
            conn.execute(f"INSERT INTO main.{table} ({columns}) SELECT {columns} FROM newer.{table}")
        conn.execute("UPDATE main.catalogue_meta SET schema_version = 1")
    newer.unlink()


def _drop(path: Path, *members: str) -> None:
    """Rewrite the record at `path` without the member `members` leads to, if it has it."""
    record = read_record(path, None)
    holder = record
    for name in members[:-1]:
        holder = holder[name]
    if holder.pop(members[-1], None) is not None:
        write_record(path, record)


def as_a1(catalogue: Path, state_dir: Path, run_root: Path) -> None:
    """Turn the stopped installation of `catalogue`, `state_dir` and `run_root` into a1's."""
    _version_1(catalogue)

    (state_dir / upgrade.STATE_MARK).unlink()
    for record in (state_dir / "assignments").glob("*.json"):
        _drop(record, "history")
    for log in (state_dir / "commands").glob("*.json"):
        _drop(log, "binding", "principal")

    (run_root / upgrade.RUN_ROOT_MARK).unlink()
    for run_dir in run_root.iterdir():
        if run_dir.name.startswith("."):
            continue
        for entry in run_dir.glob("inbox/*/*.json"):
            _drop(entry, "principal")
        for name in ("iterations", "artifacts"):
            shutil.rmtree(run_dir / name, ignore_errors=True)
        for name in ("status.json", "tasks.json", "notes.md"):
            (run_dir / name).unlink(missing_ok=True)


def _stored(one: Loopback) -> dict[str, bytes]:
    """Every file of the three processes' stores, by its bytes."""
    found = [one.directory / "catalogue.db", *(one.directory / "state").rglob("*.json"), *one.root.rglob("*.json")]
    return {str(path): path.read_bytes() for path in sorted(found) if path.is_file()}


async def _a1_history(one: Loopback) -> None:
    """Under this build with no token and no node key: a run that succeeds, then one that takes two
    commands and fails, whose events and completion the worker never sees acknowledged."""
    losing = []
    acks = of_type("event_ack", "link_ack")
    one.relay.proxy.set_mode("drop", sender=frames.CONTROLLER, match=lambda data: bool(losing) and acks(data))
    await one.join()
    await one.linked()

    async def settled(run: str) -> None:
        def found() -> bool | None:
            return any(e["run"] == run for e in one.look("catalogue")["completion_pending"]) or None

        await wait_for_event_async(found, what=f"the verdict of {run}")

    await one.ask("submit", id="s-ok", run=DONE, payload={"events": 1}, node=NODE)
    await settled(DONE)
    losing.append(True)
    await one.ask("submit", id="s-1", run=RUN, payload=FAILS, node=NODE)
    await one.committed(1)
    for command, kind in (("a1-note", "note"), ("a1-release", "release")):
        await one.command(command, kind)
    await settled(RUN)
    for role in ("worker", "launcher", "controller"):
        one.kill(role)
    losing.clear()


async def test_a_drained_a1_installation_is_left_to_b1s_version_to_upgrade_first() -> None:
    """Every process of this version refuses what a1 left, drained as it is, and changes nothing: b1's
    version upgrades it first (P.3 row 3, B.5)."""
    async with loopback() as one:
        await _a1_history(one)
        state = one.directory / "state"
        stores_agree.CURRENT.leaving(one.directory)  # what follows makes another version's stores of these
        as_a1(one.directory / "catalogue.db", state, one.root)
        stores = journalled.directories(str(one.directory / "catalogue.db"))
        shutil.rmtree(Path(stores["journal_dir"]).parent)  # a1 kept neither a journal nor a mark
        before = _stored(one)

        for role, refusal in (
            ("controller", "controller: mark_missing: "), ("launcher", "launcher: format_mark_missing: "),
            ("worker", "worker: format_mark_missing: "),
        ):
            status, output = await one.run(*one.command_line(role))
            assert status != 0 and refusal in output, output
            assert "b1's version upgrades it first" in output, output
        assert _stored(one) == before
