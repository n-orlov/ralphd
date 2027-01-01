"""C.8, E.4, B.5: a failed run of b1, its installation upgraded, is resumed into the next epochs, whose
history goes on from what b1 recorded of it.

`as_b1` turns a stopped installation of this build into what b1 would have left. b1 wrote the same records:
its catalogue is of version 2, with neither journal nor mark, and the format marks of its two directories
hold its own value.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import upgrade
from ralphd.dist.protocol.durable import read_record
from ralphd.dist.store import journal, mark
from tests.component.distributed import journalled, stores_agree
from tests.component.distributed.test_dist_loopback import NODE, RUN, Loopback, loopback
from tests.component.distributed.test_dist_upgrade_b1 import as_b1s
from tests.component.distributed.test_dist_version2 import _launcher_started
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

FAILS = {"events": 2, "outcome": "failed"}


def as_b1(catalogue: Path, state_dir: Path, run_root: Path) -> None:
    """Turn the stopped installation of `catalogue`, `state_dir` and `run_root` into b1's."""
    stores_agree.CURRENT.leaving(catalogue.parent)  # what follows makes another version's stores of these
    as_b1s(catalogue)
    for directory in journalled.directories(catalogue).values():
        shutil.rmtree(directory)
    for path in (state_dir / upgrade.STATE_MARK, run_root / upgrade.RUN_ROOT_MARK):
        upgrade.write_mark(str(path), value=upgrade.B1_FORMAT)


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


def _events(one: Loopback) -> list[tuple[int, int]]:
    """The epoch and the number of each event that the controller holds of the run."""
    return [(event["epoch"], event["seq"]) for event in one.items("events", run=RUN)]


async def test_a_failed_b1_run_upgraded_and_resumed_goes_on_with_its_history() -> None:
    async with loopback() as one:
        await one.join()
        await one.linked()
        one.look("submit", id="s-1", run=RUN, payload=FAILS, node=NODE)
        await _failed(one, 1)
        b1s_events, b1s_logs = _events(one), _logs(one)
        assert {epoch for epoch, _ in b1s_events} == {1}
        assert [(number, epoch) for number, (epoch, _) in b1s_logs.items()] == [("0001", 1)]
        for role in ("worker", "launcher", "controller"):
            one.kill(role)
        catalogue = one.directory / "catalogue.db"
        as_b1(catalogue, one.directory / "state", one.root)
        [old] = (one.directory / "state" / "assignments").glob("*.json")
        b1_record = old.read_bytes()

        await one.start_controller()
        await _launcher_started(one)
        one.spawn("worker")
        await one.linked()
        where = journalled.directories(catalogue)
        kept = mark.read(mark.path_in(where["marks_dir"]))
        first, everything, *_ = journal.read(journal.path_in(where["journal_dir"])).entries
        assert (kept.state, kept.journal) == (mark.READY, first.facts[0]["journal"])
        assert [fact["epoch"] for fact in everything.facts if fact["fact"] == "verdict"] == [1]
        for path in (one.directory / "state" / upgrade.STATE_MARK, one.root / upgrade.RUN_ROOT_MARK):
            assert read_record(str(path)) == {"format": upgrade.FORMAT}
        assert (_events(one), _logs(one)) == (b1s_events, b1s_logs)  # nothing b1 recorded was touched, or ran again

        for epoch in (2, 3):
            assert one.look("resume", id=f"r-{epoch}", run=RUN)["epoch"] == epoch
            await _failed(one, epoch)
            if epoch == 2:
                before = _logs(one)

        records = _records(one)
        assert [records[epoch]["history"] for epoch in (1, 2, 3)] == [True, True, True]
        assert old.read_bytes() == b1_record
        logs = _logs(one)
        assert [(number, epoch) for number, (epoch, _) in logs.items()] == [("0001", 1), ("0002", 2), ("0003", 3)]
        assert logs["0001"] == b1s_logs["0001"] and logs["0002"] == before["0002"]
        numbers = [seq for _, seq in b1s_events]
        assert _events(one) == [(epoch, seq) for epoch in (1, 2, 3) for seq in numbers]
