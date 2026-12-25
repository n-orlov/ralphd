"""F.2 rows of the worker's scan: each scenario passes on the real code and reaches its guard.

A worker scans real records against a launcher whose answers the test writes, and its `hello` goes
into a real ledger on a real catalogue holding the assignments it was handed
(``ralphd.testing.distfake.manifests``). Every scenario ends with the catalogue passing the start-up
consistency check.
"""

from __future__ import annotations

import sqlite3

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.controller.manifest_transition import apply_hello
from ralphd.dist.protocol import seam
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import consistency
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.scan import Scanner
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.launcher_answers import ScriptedLauncher, drive, live, reply

pytestmark = pytest.mark.component

RUNS = (1, 2, 3)


class WorkerDied(Exception):
    """The worker process ends here."""


class Node:
    """node-a's worker, handed all three seeded assignments, and the controller's catalogue."""

    def __init__(self, path, ledger: Ledger) -> None:
        self.ledger = ledger
        self.run_root = path / "runs"
        (path / "state").mkdir()
        self.records = WorkerRecords(path / "state")
        self.launcher = ScriptedLauncher()
        self.clock = FakeClock()

    async def take_assignments(self, *, state: str) -> None:
        """Assignment 1 is left in `state`; the other two run, healthy."""
        await self.records.bind(manifests.CATALOGUE, 5)
        for n in RUNS:
            (self.run_root / f"run-{n}").mkdir(parents=True)
            await self.records.accept(manifests.assignment_frame(n))
            if n != 1:
                await self.records.mark_live(f"a-{n}")
                self.launcher.answers(f"run-{n}", f"a-{n}", live(f"a-{n}"))
        if state == "live":
            await self.records.mark_live("a-1")

    async def hello(self, *, dies: bool = False) -> str:
        """One dial's scan; the hello it sends, not yet delivered. With `dies` the worker is gone as it
        sends, and nothing it does after that happens."""
        sent: list[str] = []

        async def send(message: str) -> None:
            if dies:
                raise WorkerDied
            sent.append(message)

        scanner = Scanner(
            store=self.records,
            bind=self.launcher.bind,
            query=self.launcher.query,
            run_root=self.run_root,
            node="node-a",
            identity="inst-a",
            clock=self.clock,
        )
        await drive(self.clock, scanner.hello(await self.records.next_attempt(), send))
        return sent[-1]

    def restart_worker(self) -> None:
        """What a new worker process finds: the state directory alone."""
        self.records = WorkerRecords(self.run_root.parent / "state")

    def deliver(self, message: str):
        return apply_hello(self.ledger, message)

    @property
    def holds(self) -> list[tuple[str, str]]:
        return self.ledger.read(lambda view: view.rows("SELECT run_id, cause FROM holds ORDER BY run_id, cause"))


@pytest.fixture
def node(tmp_path):
    path = tmp_path / "catalogue.db"
    path.touch()
    store.create_catalogue(path, manifests.CATALOGUE).close()
    conn = sqlite3.connect(path, isolation_level=None)
    manifests.seed_catalogue(conn)
    conn.close()
    conn = store.open_connection(path)
    seam.reset_hits()
    yield Node(tmp_path, Ledger(conn, die=pytest.fail))
    conn.close()
    assert consistency.classify_with_consistency(path).ok


@pytest.mark.parametrize("variant", ["pending_lock_lost_hello"])
async def test_guard_log_every_foreign_lock(node, variant: str) -> None:
    """Drain: a holder of a pending assignment's lock, gone before any hello arrives."""
    await node.take_assignments(state="pending")
    node.launcher.answers("run-1", "a-1", reply(held=True))
    await node.hello()  # lost with its link

    node.launcher.answers("run-1", "a-1", reply())  # the holder let go
    node.deliver(await node.hello())

    assert node.holds == [("run-1", "execution_mismatch")], "drain: the holder seen is never judged"
    assert seam.hits()["log_every_foreign_lock"] > 0


@pytest.mark.parametrize("variant", ["worker_death_before_hello_holder_releases"])
async def test_guard_evidence_logged_before_send(node, variant: str) -> None:
    """Drain: a holder seen by a worker that dies as it says so, and gone before the next one looks."""
    await node.take_assignments(state="pending")
    node.launcher.answers("run-1", "a-1", reply(held=True))
    with pytest.raises(WorkerDied):
        await node.hello(dies=True)

    node.launcher.answers("run-1", "a-1", reply())  # the holder let go
    node.restart_worker()
    node.deliver(await node.hello())

    assert node.holds == [("run-1", "execution_mismatch")], "drain: the holder seen is never judged"
    assert seam.hits()["evidence_logged_before_send"] > 0


@pytest.mark.parametrize("variant", ["empty_manifest_misread"])
async def test_guard_withdraw_on_failed_scan(node, variant: str) -> None:
    """J5: a scan that never settles sends no entry, and says nothing about any assignment."""
    await node.take_assignments(state="live")
    node.launcher.answers("run-1", "a-1", reply("live"))  # live, the lock free, for good

    admission = node.deliver(await node.hello())

    assert node.holds == [], "J5: a failed scan was read as a manifest with nothing in it"
    assert admission.welcome is None
    assert seam.hits()["withdraw_on_failed_scan"] > 0


@pytest.mark.parametrize("variant", ["launcher_lock_race"])
async def test_guard_scan_until_stable(node, variant: str) -> None:
    """J5: the engine has exited and let its lock go before the launcher has looked at it."""
    await node.take_assignments(state="live")
    ended = reply("exited", outcome="succeeded", evidence="child")
    node.launcher.answers("run-1", "a-1", reply("live"), reply("live"), ended)

    admission = node.deliver(await node.hello())

    assert node.holds == [], "J5: a read taken in passing holds the run"
    assert admission.welcome is not None
    assert seam.hits()["scan_until_stable"] > 0


@pytest.mark.parametrize("variant", ["pending_with_live_engine"])
async def test_guard_readopt_pending_live(node, variant: str) -> None:
    """J5: the worker died after the engine started and before it wrote `live`."""
    await node.take_assignments(state="pending")
    node.launcher.answers("run-1", "a-1", live("a-1"))

    admission = node.deliver(await node.hello())

    assert node.holds == [], "J5: the worker's own running engine holds its run"
    assert admission.welcome is not None
    assert seam.hits()["readopt_pending_live"] > 0
