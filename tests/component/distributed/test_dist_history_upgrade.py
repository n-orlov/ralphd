"""C.8, E.4: a failed a1 run, its installation upgraded, records history from the epoch it is resumed
into on, and none for the epoch it ran under a1.

`as_a1` turns a stopped installation of this build into what a1 would have left. a1 wrote the same
files in an older shape: a catalogue of version 1, no format marks, no principal in any record of a
command, no history field in an assignment's record and nothing of a run's history but what its
engine's source holds.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import upgrade
from ralphd.dist.protocol.durable import read_record, write_record
from ralphd.dist.store import catalogue as store
from tests.component.distributed.test_dist_loopback import NODE, RUN, Loopback, loopback
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

FAILS = {"events": 2, "outcome": "failed"}


def _catalogue(path: Path) -> None:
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
    _catalogue(catalogue)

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


def _records(one: Loopback) -> dict[int, dict]:
    """The worker's assignment records as they are on disk, by epoch."""
    found = [read_record(path, None) for path in (one.directory / "state" / "assignments").glob("*.json")]
    return {record["epoch"]: record for record in found}


async def _failed(one: Loopback, epoch: int) -> None:
    """Wait for the failed verdict of `epoch`, in the catalogue and in the worker's record."""

    def settled() -> bool | None:
        pending = one.look("catalogue")["completion_pending"]
        done = [entry for entry in pending if entry["tuple"]["epoch"] == epoch]
        return (done and _records(one)[epoch]["state"] == "finished") or None

    await wait_for_event_async(settled, what=f"the verdict of epoch {epoch}")


def _logs(one: Loopback) -> dict[str, tuple[int, bytes]]:
    """Each iteration's epoch and log, by its number."""
    return {
        path.name: (json.loads((path / "meta.json").read_bytes())["epoch"], (path / "output.jsonl").read_bytes())
        for path in sorted((one.run_dir / "iterations").iterdir())
    }


async def test_a_failed_a1_run_upgraded_and_resumed_records_history_from_that_epoch_on() -> None:
    async with loopback() as one:
        await one.join()
        await one.linked()
        await one.ask("submit", id="s-1", run=RUN, payload=FAILS, node=NODE)
        await _failed(one, 1)
        for role in ("worker", "launcher", "controller"):
            one.kill(role)
        as_a1(one.directory / "catalogue.db", one.directory / "state", one.root)
        [old] = (one.directory / "state" / "assignments").glob("*.json")
        a1_record = old.read_bytes()

        await one.start_controller()
        one.spawn("launcher")
        one.spawn("worker")
        await one.linked()
        assert not (one.run_dir / "iterations").exists()

        for epoch in (2, 3):
            assert (await one.ask("resume", run=RUN))["epoch"] == epoch
            await _failed(one, epoch)
            if epoch == 2:
                first = _logs(one)
                assert [(number, found) for number, (found, _) in first.items()] == [("0001", 2)]

        records = _records(one)
        assert [records[epoch].get("history") for epoch in (1, 2, 3)] == [None, True, True]
        assert old.read_bytes() == a1_record
        both = _logs(one)
        assert [(number, epoch) for number, (epoch, _) in both.items()] == [("0001", 2), ("0002", 3)]
        assert both["0001"] == first["0001"]
