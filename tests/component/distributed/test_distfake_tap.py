"""The observation tap and the observer on the real parts (PRD F).

One process composes node-a's records, session, ingestion and commands, a launcher on a temporary
run root and a controller, each through the tap's seams. The launcher's spawn starts a fake engine
in this process, and the two ends' frames pass through two lists the test empties, on fake clocks.
The run goes from its submission through a note to its verdict.
"""

from __future__ import annotations

import asyncio
import os
from collections import deque
from types import SimpleNamespace

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import links
from ralphd.dist.launcher.launcher import EFFECTS_DIR, STATE_DIR, Launcher
from ralphd.dist.protocol import codec, engine_records
from ralphd.dist.protocol.durable import write_record
from ralphd.dist.store import catalogue as store
from ralphd.dist.worker.commands import REPLY_PAUSE, Commands
from ralphd.dist.worker.ingest import Ingestor, read_event
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.records import EVIDENCE_DIR, WorkerRecords
from ralphd.dist.worker.scan import Scanner
from ralphd.dist.worker.session import Session
from ralphd.testing.distfake import observer as observed
from ralphd.testing.distfake import tap as tapped
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.engine import FakeEngine
from ralphd.testing.distfake.oracles import j1_one_launch, j2_one_stream, j3_commands_once, j4_epochs
from ralphd.testing.distfake.tap import EVENTS, Tap
from tests.component.distributed.test_dist_dispatch import Controlling

pytestmark = pytest.mark.component

WORKER, LAUNCHER = "worker:node-a", "launcher:node-a"
INTERVAL = 5


class Cluster:
    def __init__(self, path) -> None:
        self.controlling = Controlling(path)
        self.controller, self.ledger = self.controlling.controller, self.controlling.ledger
        self.observer = observed.Observer(path / "catalogue.db")
        self.tap = Tap(clock=self.controller.clock, snapshot=self.observer.admission, observer=self.observer)
        self.tap.links(self.controller)
        self.to_worker: deque[str] = deque()
        self.to_controller: deque[str] = deque()
        self.engines: dict[str, FakeEngine] = {}
        for actor in (tapped.CONTROLLER, WORKER, LAUNCHER):
            self.tap.started(actor)

        self.run_root = path / "runs"
        self.run_root.mkdir()
        write_record(engine_records.run_root_marker_path(self.run_root), {"identity": "inst-a"})
        launcher = Launcher(
            run_root=self.run_root, engine_command=["engine"], launch_timeout=30, clock=FakeClock(),
            fs=self.tap.filesystem(LAUNCHER), spawn=self.tap.spawn(LAUNCHER, self._spawn),
        )
        launcher.open()
        self.launcher = self.tap.launcher(LAUNCHER, launcher)

        (path / "state").mkdir()
        self.records = self.tap.store(WORKER, WorkerRecords(path / "state", fs=self.tap.filesystem(WORKER)))
        self.pauses = FakeClock()
        self.request = self.tap.request(WORKER, self._request)
        self.commands = Commands(
            store=self.records, run_root=self.run_root, query=self._query, request=self.request,
            clock=self.pauses, answered=self._answered,
        )
        self.launches = self.tap.launches(
            WORKER, Launches(store=self.records, request=self.request, clock=FakeClock(), delay=lambda n: 1)
        )
        self.session: Session | None = None

    def close(self) -> None:
        self.commands.close()
        if self.session is not None:
            self.session.close()
        for engine in self.engines.values():
            engine.kill()
        self.launcher.close()
        self.observer.close()
        self.controlling.conn.close()

    # ---- the launcher and its engines --------------------------------------------------------------

    def _spawn(self, argv):
        launch = engine_records.read_launch_argument(argv[-1])
        engine = FakeEngine(
            launch.pop("run_dir"), clock=FakeClock(), argv=argv, pid=os.getpid(),
            fs=self.tap.filesystem(f"engine:{launch['assignment']}"), **launch,
        )
        assert engine.start()
        self.engines[engine.assignment] = engine
        return SimpleNamespace(pid=os.getpid(), poll=lambda: 0 if engine.done else None)

    async def _request(self, message):
        return self.launcher.handle(message)

    async def _query(self, run: str, assignment: str):
        return self.launcher.handle({"verb": "query", "run": run, "assignment": assignment})

    async def _bind(self) -> None:
        return None

    async def _answered(self, command, binding, reply) -> None:
        await self.session.result(command, binding, reply)

    # ---- the link ----------------------------------------------------------------------------------

    async def connect(self) -> None:
        sent: list[str] = []

        async def keep(message: str) -> None:
            sent.append(message)

        scanner = Scanner(
            store=self.records, bind=self._bind, query=self._query, run_root=str(self.run_root),
            node="node-a", identity="inst-a", clock=FakeClock(),
        )
        assert (await scanner.hello(1, keep)).failed is None
        self.tap.sent(WORKER, sent[0])

        async def deliver(message: str, text=None) -> None:
            self.to_worker.append(message)

        connection = self.tap.connection(
            SimpleNamespace(send=deliver, transport=SimpleNamespace(abort=lambda: None))
        )
        self.tap.delivered(tapped.CONTROLLER, sent[0])
        admission, number = links.accept_hello(self.controller, self.ledger, sent[0], connection)
        assert admission.outcome == "admitted", admission

        async def send(message: str) -> None:
            self.to_controller.append(message)

        self.session = Session(
            store=self.records, launches=self.launches, send=self.tap.sender(WORKER, send), node="node-a",
            identity="inst-a", clock=self.controller.clock, retransmit_interval=INTERVAL,
            read_event=lambda event: read_event(str(self.run_root / event["run"]), event),
            read_launcher=self._query, attempt=1, commands=self.commands,
        )
        await links.admit(self.controller, self.ledger, admission, number, connection)

    async def pump(self) -> None:
        handle = self.tap.receiver(WORKER, self.session.handle)
        for _ in range(500):
            await turns()
            outbox = self.controller.links["node-a"].outbox
            while not outbox.empty():
                self.to_worker.append(outbox.get_nowait())
            if self.to_worker:
                await handle(self.to_worker.popleft())
            elif self.to_controller:
                message = self.to_controller.popleft()
                self.tap.delivered(tapped.CONTROLLER, message)
                assert links.receive(self.controller, self.ledger, "node-a", "inst-a", message), message
            else:
                return
        raise AssertionError("the link never fell quiet")

    async def ingest(self) -> None:
        self.launcher.poll()
        await Ingestor(
            store=self.records, query=self._query, report=self.session.report, run_root=self.run_root,
            clock=FakeClock(), buffered=self.session.publish, live=self.session.live,
        ).ingest()
        await self.pump()


async def turns() -> None:
    for _ in range(40):
        await asyncio.sleep(0)


@pytest.fixture
def cluster(tmp_path):
    one = Cluster(tmp_path)
    yield one
    one.close()


async def run_to_its_verdict(cluster: Cluster) -> str:
    await cluster.controlling.submit("run-1")
    await cluster.connect()
    cluster.controller.clock.advance(INTERVAL)  # nothing acknowledged yet: the assignment goes again
    await cluster.pump()
    assert await cluster.launches.start_pending()
    [assignment] = cluster.engines
    engine = cluster.engines[assignment]
    await cluster.ingest()

    request = asyncio.create_task(cluster.controlling.admin.handle(codec.canonical_dumps(
        {"verb": "command", "id": "c-1", "run": "run-1", "kind": "note", "arguments": {}}
    )))
    await turns()
    for _ in range(5):
        await cluster.pump()
        engine.step()
        cluster.pauses.advance(REPLY_PAUSE)
    await cluster.pump()
    assert (await request)["answer"] == "ok"

    engine.release()
    while not engine.done:
        engine.step()
    await cluster.ingest()
    return assignment


async def test_every_seam_writes_and_the_oracles_pass_the_real_run(cluster) -> None:
    assignment = await run_to_its_verdict(cluster)
    await cluster.records.log_evidence("history_unavailable", {"run": "run-1"})
    cluster.tap.died(tapped.CONTROLLER)

    records = cluster.tap.records
    assert set(EVENTS) == {one["event"] for one in records}
    assert [one["n"] for one in records] == list(range(len(records)))
    of = {event: [one for one in records if one["event"] == event] for event in EVENTS}
    assert [(one["actor"], one["assignment"]) for one in of["grant"]] == [(WORKER, assignment)] * len(of["grant"])
    assert [one["assignment"] for one in of["start_request"]] == [assignment]
    assert [(one["actor"], one["assignment"], one["pid"]) for one in of["spawn"]] == [
        (LAUNCHER, assignment, os.getpid())
    ]
    assert [(one["command"], one["admitted"], one["state"]) for one in of["admission"]] == [("c-1", True, "live")]
    assert ("start", "starting") in [(one["verb"], one["state"]) for one in of["launcher_disposition"]]
    assert [(one["node"], one["link"]) for one in of["link_acceptance"]] == [("node-a", 1)]
    assert {"assignment"} <= {one["type"] for one in of["retransmission"]}
    assert {"hello", "welcome", "assignment", "command", "events", "finished", "result", "link_ack"} <= {
        one["type"] for one in of["send"]
    }
    assert {"hello", "welcome", "assignment", "accepted", "events", "finished"} <= {
        one["type"] for one in of["delivery"]
    }
    assert {one["disposition"] for one in of["disposition"]} == {"applied"}
    assert [(one["kind"], one["acked"]) for one in of["evidence_write"]] == [("history_unavailable", False)]
    for actor in (LAUNCHER, f"engine:{assignment}"):
        taken = [one for one in of["lock_acquire"] if one["actor"] == actor]
        given = [one for one in of["lock_release"] if one["actor"] == actor]
        assert taken and len(taken) == len(given), actor
        assert {one["run"] for one in taken} == {"run-1"}

    durable = observed.read_durable(cluster.observer, [cluster.run_root])
    assert durable.catalogue.verdicts["run-1", 1]["outcome"] == "succeeded"
    assert durable.marks["run-1", 1] == 1 and durable.launched[assignment]["state"] == "exited"
    assert j1_one_launch(durable, records) == []
    assert j2_one_stream(durable) == []
    assert j3_commands_once(durable, records) == []
    assert j4_epochs([durable.catalogue], records) == []


async def test_an_answer_with_no_begin_is_written_as_refused_admission(cluster) -> None:
    binding = {"run": "run-1", "epoch": 1, "assignment": "a-1", "kind": "note", "arguments": "{}"}
    reply = {"answer": "superseded", "result": None, "source": "log"}
    await cluster.records.answer_command("c-9", binding, reply)
    await cluster.records.answer_command("c-9", binding, reply)  # the same answer, written again
    found = [one for one in cluster.tap.records if one["event"] == "admission"]
    assert [(one["admitted"], one["answer"], one["state"]) for one in found] == [(False, "superseded", None)]


async def test_the_observer_reads_only_and_is_reopened_at_a_controller_death(cluster) -> None:
    await cluster.controlling.submit("run-1")
    opened = cluster.observer.opens
    cluster.tap.died(WORKER)
    assert cluster.observer.opens == opened
    cluster.controlling.conn.close()
    cluster.tap.died(tapped.CONTROLLER)
    assert cluster.observer.opens == opened + 1
    with pytest.raises(Exception, match="readonly"):
        cluster.observer._rows("DELETE FROM jobs")
    cluster.controlling.conn = store.open_connection(cluster.observer.path)
    cluster.controlling.conn.execute("INSERT INTO runs (run_id, created_generation) VALUES ('run-9', 1)")
    cluster.controlling.conn.execute("INSERT INTO holds VALUES ('run-9', 'launch_ambiguous', NULL, '{}', 1)")
    assert cluster.observer.admission() == {"stop": (), "holds": {"run-9": ("launch_ambiguous",)}}


def test_the_names_the_test_support_keeps_are_the_packages_own() -> None:
    assert tapped.EVIDENCE_DIR == EVIDENCE_DIR
    assert (observed.LAUNCHER_STATE_DIR, observed.LAUNCHER_EFFECTS_DIR) == (STATE_DIR, EFFECTS_DIR)
