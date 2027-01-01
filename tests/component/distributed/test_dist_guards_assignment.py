"""F.2 rows of launch authority and installation identity: each scenario passes on the real code and
reaches its guard.

A restarted worker holds a ``pending`` record from before it exited, or an impostor takes its node's
name. The controller's admission, resends and sends are the real ones on a real catalogue, the
worker's records, session and starts too; the link between them is carried by hand, and the launcher
only notes what it is asked.
"""

from __future__ import annotations

import functools
import sqlite3
import threading

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import assignments, links
from ralphd.dist.controller.controller import Controller, NodeLink
from ralphd.dist.controller.ledger import Decision, Ledger, Write
from ralphd.dist.controller.stop_holds import HoldCause, hold_writes
from ralphd.dist.protocol import seam
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import consistency
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.records import WorkerRecords
from ralphd.dist.worker.session import Session
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed.test_dist_ledger import Watched
from tests.event_wait import wait_bound

pytestmark = pytest.mark.component


class Restarted:
    """node-a's worker after a restart: a ``pending`` record of assignment a-1, no authority."""

    def __init__(self, path, ledger: Ledger) -> None:
        self.ledger = ledger
        self.controller = Controller(clock=FakeClock(), node_auth="none")
        (path / "state").mkdir()
        self.records = WorkerRecords(path / "state")
        self.asked: list[dict] = []
        self.launches = Launches(store=self.records, request=self.request, clock=FakeClock(), delay=lambda n: 1)

    async def take_assignment(self) -> None:
        """What the process before this one recorded."""
        await self.records.bind(manifests.CATALOGUE, 5)
        await self.records.accept(manifests.assignment_frame(1))

    async def request(self, message) -> dict:
        self.asked.append(dict(message))
        return {"ok": True, "state": "starting", "reason": None}

    def starts(self) -> list[str]:
        return [message["assignment"] for message in self.asked if message["verb"] == "start"]

    async def reconcile(self) -> None:
        """One link: the hello of the record, then the welcome and every frame after it, each handled."""
        entry = manifests.assignment_entry(
            1,
            state="pending",
            launcher=manifests.launcher("none"),
            lock={"reading": "free", "holder": None},
        )
        sent: list[str] = []

        class Connection:
            async def send(self, message, text=None) -> None:
                sent.append(message)

        admission, link = links.accept_hello(
            self.controller, self.ledger, manifests.hello([entry]), Connection()
        )
        assert admission.outcome == "admitted"
        resends = self.ledger.read(lambda view: assignments.resends_for(view, admission.manifest))
        await links.welcome(self.controller, admission, link, self.controller.links["inst-a"].connection)
        for one in resends:
            assignments.hand_out(self.controller, self.ledger, "inst-a", one, assignments.RESEND)
        outbox = self.controller.links["inst-a"].outbox
        while not outbox.empty():
            sent.append(outbox.get_nowait())

        async def answer(message: str) -> None:
            pass

        session = Session(
            store=self.records, launches=self.launches, send=answer, node="node-a", identity="inst-a",
            clock=FakeClock(), retransmit_interval=5,
        )
        for message in sent:
            await session.handle(message)


@pytest.fixture
def seeded(tmp_path):
    """The seeded catalogue's path and node-a's restarted worker over its ledger."""
    path = tmp_path / "catalogue.db"
    path.touch()
    store.create_catalogue(path, manifests.CATALOGUE).close()
    conn = sqlite3.connect(path, isolation_level=None)
    manifests.seed_catalogue(conn)  # all accepted: the two the worker has no record of hold their runs
    conn.close()
    # as a controller start opens it: the ledger's lock, not the opening thread, serializes its use
    conn = store.open_connection(path, connect=functools.partial(sqlite3.connect, check_same_thread=False))
    seam.reset_hits()
    yield path, Restarted(tmp_path, Ledger(conn, die=pytest.fail))
    conn.close()


@pytest.fixture
def worker(seeded):
    path, one = seeded
    yield one
    assert consistency.classify_with_consistency(path).ok


@pytest.mark.parametrize("variant", ["pending_under_hold"])
async def test_guard_no_start_without_frame(worker, variant: str) -> None:
    """J7: the run was held while the worker was down, so no frame gives its authority back."""
    await worker.take_assignment()
    held = [HoldCause("run-1", "launch_ambiguous", {})]
    worker.ledger.transition(lambda view: Decision(hold_writes(view, held)[0]))

    await worker.reconcile()
    await worker.launches.start_pending()

    assert "a-1" not in worker.starts(), "J7: a worker with no authority asked for a start under a hold"
    assert seam.hits()["no_start_without_frame"] > 0


async def test_a_worker_composed_without_a_controller_starts_what_the_fixture_grants_alone(
        worker, launch_grants) -> None:
    await worker.take_assignment()
    await worker.records.accept(manifests.assignment_frame(2))

    launch_grants(worker.launches, "a-2")
    await worker.launches.start_pending()

    assert worker.starts() == ["a-2"]


@pytest.mark.parametrize("variant", ["restart_starts_pending"])
async def test_guard_no_start_without_frame_restart(worker, variant: str) -> None:
    """J1: before its first welcome the restarted worker has been given nothing to start."""
    await worker.take_assignment()

    await worker.launches.start_pending()

    assert worker.starts() == [], "J1: a start asked for with no authority since the worker started"
    assert seam.hits()["no_start_without_frame"] > 0

    await worker.reconcile()  # the welcome's resend gives it, once
    await worker.launches.start_pending()
    await worker.launches.start_pending()

    assert worker.starts() == ["a-1"]


class Carried:
    """A connection the controller can write to and cut."""

    def __init__(self) -> None:
        self.transport = self
        self.cut = False

    def abort(self) -> None:
        self.cut = True


@pytest.mark.parametrize("variant", ["impostor_hello"])
def test_guard_impostor_refused(worker, variant: str) -> None:
    """J5: another installation under node-a's name, reporting node-a's runs, says hello while the real
    one is linked."""
    genuine = Carried()
    healthy = [manifests.assignment_entry(n) for n in (1, 2, 3)]
    admission, link = links.accept_hello(worker.controller, worker.ledger, manifests.hello(healthy), genuine)
    assert admission.outcome == "admitted"
    impostor = manifests.hello(healthy, attempt=2, identity="inst-b")  # node-b's own

    admission, taken = links.accept_hello(worker.controller, worker.ledger, impostor, Carried())

    holds = worker.ledger.read(lambda view: view.rows("SELECT run_id, cause FROM holds"))
    assert holds == [], "J5: an impostor's manifest raised holds its delivery permits no cause for"
    assert (admission.outcome, admission.reason, taken) == ("refused", "identity_mismatch", None)
    assert worker.controller.links["inst-a"].link == link and not genuine.cut
    assert seam.hits()["impostor_refused"] > 0


@pytest.mark.parametrize("variant", ["dispatch_race"])
def test_guard_ledger_atomic(seeded, monkeypatch, variant: str) -> None:
    """J4: the welcome's dispatch runs while the submit's is between its check and its commit."""
    path, worker = seeded
    ledger, controller = worker.ledger, worker.controller
    run = "run-4"  # queued, and nothing assigned
    ledger.transition(
        lambda view: Decision([
            Write(
                "INSERT INTO jobs VALUES ('job-4', ?, ?, 'node-a', ?, 1)", (manifests.PAYLOAD, manifests.SHA, run)
            ),
            Write("INSERT INTO queue (job_id, node) VALUES ('job-4', 'node-a')"),
        ])
    )
    controller.links["inst-a"] = NodeLink(1, eligible=True, attempt=1, installation="inst-a", node="node-a")

    checked, release = threading.Event(), threading.Event()
    moved = threading.Event()  # the second one waits for the lock, or has committed
    real = assignments._assign
    order: list[str] = []

    def held(view, eligible):
        decision = real(view, eligible)
        order.append(threading.current_thread().name)
        if threading.current_thread().name == "submit":
            checked.set()
            assert release.wait(wait_bound())
        return decision

    monkeypatch.setattr(assignments, "_assign", held)
    Watched(ledger).waiting.append(moved)
    failed: list[BaseException] = []

    def dispatch(ended: threading.Event) -> None:
        try:
            assignments.dispatch(controller, ledger)
        except BaseException as exc:  # pytest.fail of the ledger's `die` too
            failed.append(exc)
        finally:
            ended.set()

    first = threading.Thread(target=dispatch, args=(checked,), name="submit")
    second = threading.Thread(target=dispatch, args=(moved,), name="welcome")
    first.start()
    assert checked.wait(wait_bound())
    second.start()
    assert moved.wait(wait_bound())
    release.set()
    for thread in (first, second):
        thread.join(wait_bound())
        assert not thread.is_alive()

    assert failed == [] and order == ["submit", "welcome"]
    epochs = ledger.read(lambda view: view.rows("SELECT epoch FROM assignments WHERE run_id = ? ORDER BY epoch", (run,)))
    assert epochs == [(1,)], "J4: a later epoch was issued with no verdict of its predecessor"
    assert controller.links["inst-a"].outbox.qsize() == 1
    assert consistency.classify_with_consistency(path).ok
    assert seam.hits()["ledger_atomic"] > 0
