"""The observation tap and the observer on the real parts (PRD F).

One process composes node-a's records, session, ingestion and commands, a launcher on a temporary
run root and a controller, each through the tap's seams. The launcher's spawn starts a fake engine
in this process, and the two ends' frames pass through two lists the test empties, on fake clocks.
The run goes from its submission through a note, an abort or an engine's death to its verdict, and
the oracles judge it, also with the guard disabled that kept them satisfied.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest

from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import delivery, links
from ralphd.dist.launcher.launcher import EFFECTS_DIR, STATE_DIR, Launcher
from ralphd.dist.protocol import codec, engine_records, seam
from ralphd.dist.protocol.durable import read_record, write_record
from ralphd.dist.store import catalogue as store
from ralphd.dist.worker.commands import REPLY_PAUSE, Commands
from ralphd.dist.worker.ingest import Ingestor, read_event
from ralphd.dist.worker.launch import Launches
from ralphd.dist.worker.records import EVIDENCE_DIR, WorkerRecords
from ralphd.dist.worker.scan import Scanner
from ralphd.dist.worker.session import Session
from ralphd.testing.distfake import observer as observed
from ralphd.testing.distfake import tap as tapped
from ralphd.testing.distfake.causes import Causes
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.engine import FakeEngine, oracle_path
from ralphd.testing.distfake.oracles import (
    Standing,
    Streams,
    Verdicts,
    j1_one_launch,
    j2_one_stream,
    j3_commands_once,
    j4_epochs,
    j8_abort_gate,
)
from ralphd.testing.distfake.tap import EVENTS, Tap
from tests.component.distributed.test_dist_dispatch import SCRIPT, Controlling, ask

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
        self.killed: dict[str, int] = {}  # assignment -> the signal its engine died of
        for actor in (tapped.CONTROLLER, WORKER):
            self.tap.started(actor)

        self.run_root = path / "runs"
        self.run_root.mkdir()
        write_record(engine_records.run_root_marker_path(self.run_root), {"identity": "inst-a"})
        self.open_launcher()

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
        # J5 to J7 look after every frame either end takes
        self.causes = Causes(self.observer.catalogue())
        self.verdicts, self.standing = Verdicts(), Standing()
        self.looks: dict[str, list[str]] = {"J5": [], "J6": [], "J7": []}

    def look(self) -> None:
        durable = observed.read_durable(self.observer, [self.run_root])
        records = self.tap.records
        self.looks["J5"] += self.causes.observe(durable, records)
        self.looks["J6"] += self.verdicts.observe(durable, records)
        self.looks["J7"] += self.standing.observe(durable, records)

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

    def open_launcher(self) -> None:
        self.tap.started(LAUNCHER)
        launcher = Launcher(
            run_root=self.run_root, engine_command=["engine"], launch_timeout=30, clock=FakeClock(),
            fs=self.tap.filesystem(LAUNCHER), spawn=self.tap.spawn(LAUNCHER, self._spawn),
        )
        launcher.open()
        self.launcher = self.tap.launcher(LAUNCHER, launcher)

    def end_launcher(self) -> None:
        self.launcher.close()
        self.tap.died(LAUNCHER)

    def _spawn(self, argv):
        launch = engine_records.read_launch_argument(argv[-1])
        engine = FakeEngine(
            launch.pop("run_dir"), clock=FakeClock(), argv=argv, pid=os.getpid(),
            fs=self.tap.filesystem(f"engine:{launch['assignment']}"), **launch,
        )
        assert engine.start()
        self.engines[engine.assignment] = engine
        return SimpleNamespace(
            pid=os.getpid(), poll=lambda: -self.killed.get(engine.assignment, 0) if engine.done else None
        )

    def kill(self, assignment: str, number: int = signal.SIGKILL) -> None:
        self.killed[assignment] = number
        self.engines[assignment].kill()

    async def _request(self, message):
        return self.launcher.handle(message)

    async def _query(self, run: str, assignment: str):
        return self.launcher.handle({"verb": "query", "run": run, "assignment": assignment})

    async def _report(self, entry) -> None:
        if self.session is not None:
            await self.session.report(entry)

    async def _bind(self) -> None:
        return None

    async def _answered(self, command, binding, reply) -> None:
        await self.session.result(command, binding, reply)

    # ---- the link ----------------------------------------------------------------------------------

    def cut(self) -> None:
        """The link ends, with what it still carried."""
        self.session.close()
        self.session = None
        delivery.end_link(
            self.controller, self.ledger, "node-a", self.controller.links["node-a"].link, "closed"
        )
        self.to_worker.clear()
        self.to_controller.clear()

    async def connect(self, attempt: int = 1) -> None:
        sent: list[str] = []

        async def keep(message: str) -> None:
            sent.append(message)

        scanner = Scanner(
            store=self.records, bind=self._bind, query=self._query, run_root=str(self.run_root),
            node="node-a", identity="inst-a", clock=FakeClock(),
        )
        assert (await scanner.hello(attempt, keep)).failed is None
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
            read_launcher=self._query, attempt=attempt, commands=self.commands,
        )
        await links.admit(self.controller, self.ledger, admission, number, connection)
        self.look()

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
                self.look()
            else:
                self.look()
                return
        raise AssertionError("the link never fell quiet")

    async def ingest(self) -> None:
        await self.look_at_the_source()
        await self.pump()

    async def look_at_the_source(self) -> None:
        """One look of the worker's ingestion, told to its session if it has one."""
        self.launcher.poll()
        session = self.session
        told = {} if session is None else {"buffered": session.publish, "live": session.live}
        await Ingestor(
            store=self.records, query=self._query, report=self._report, run_root=self.run_root,
            clock=FakeClock(), **told,
        ).ingest()


async def turns() -> None:
    for _ in range(40):
        await asyncio.sleep(0)


@pytest.fixture
def cluster(tmp_path):
    one = Cluster(tmp_path)
    yield one
    one.close()


async def run_started(cluster: Cluster, script=SCRIPT) -> str:
    """The run's engine runs, and the worker has not looked at it."""
    await ask(cluster.controlling.admin, "submit", run="run-1", payload=script, node=None)
    await cluster.connect()
    cluster.controller.clock.advance(INTERVAL)  # nothing acknowledged yet: the assignment goes again
    await cluster.pump()
    assert await cluster.launches.start_pending()
    [assignment] = cluster.engines
    return assignment


async def run_live(cluster: Cluster, script=SCRIPT) -> str:
    assignment = await run_started(cluster, script)
    await cluster.ingest()
    return assignment


async def run_to_its_verdict(cluster: Cluster) -> str:
    assignment = await run_live(cluster)
    engine = cluster.engines[assignment]
    request = asyncio.create_task(cluster.controlling.admin.handle(socket_line.line(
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
    delivery.end_link(cluster.controller, cluster.ledger, "node-a", 1, "closed")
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
    assert [(one["node"], one["link"], one["attempt"]) for one in of["link_end"]] == [("node-a", 1, 1)]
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
    assert durable.marks["run-1", 1]["count"] == 1 and durable.launched[assignment]["state"] == "exited"
    assert j1_one_launch(durable, records) == []
    assert j2_one_stream(durable) == []
    assert j3_commands_once(durable, records) == []
    assert j4_epochs([durable.catalogue], records) == []
    cluster.look()
    assert cluster.looks == {"J5": [], "J6": [], "J7": []}
    assert cluster.causes.drain_end(durable) == [] and j8_abort_gate(records) == []


def judged(cluster: Cluster) -> tuple[observed.Durable, dict[str, list[str]]]:
    cluster.look()
    durable, records = observed.read_durable(cluster.observer, [cluster.run_root]), cluster.tap.records
    return durable, {
        **cluster.looks,
        "J5": cluster.looks["J5"] + cluster.causes.drain_end(durable),
        "J8": j8_abort_gate(records),
        "J1": j1_one_launch(durable, records),
        "J2": j2_one_stream(durable),
        "J3": j3_commands_once(durable, records),
        "J4": j4_epochs([durable.catalogue], records),
    }


def violated(found: dict[str, list[str]]) -> set[str]:
    return {name for name, problems in found.items() if problems}


@pytest.mark.parametrize("disabled", [(), ("final_mark_equals_source",)], ids=["intact", "disabled"])
async def test_a_verdict_over_an_uncertain_tail_violates_j2_alone(cluster, disabled) -> None:
    assignment = await run_live(cluster)
    engine = cluster.engines[assignment]
    while engine.step():
        pass
    await cluster.ingest()
    with open(engine_records.source_path(cluster.run_root / "run-1", 1), "ab") as source:
        source.write(b'{"n":9')  # the line it was writing as it died
    cluster.kill(assignment)
    with seam.disabled(*disabled):
        await cluster.ingest()
    durable, found = judged(cluster)
    if disabled:
        assert durable.catalogue.verdicts["run-1", 1]["outcome"] == "failed"
        assert violated(found) == {"J2"} and "uncertain tail" in found["J2"][0], found
    else:
        assert (durable.catalogue.verdicts, durable.catalogue.holds) == ({}, {"run-1": ("history_unavailable",)})
        assert violated(found) == set(), found


@pytest.mark.parametrize("disabled", [(), ("prefix_verified_before_send",)], ids=["intact", "disabled"])
@pytest.mark.parametrize("before", [0, 1], ids=["first_event", "later_event"])
@pytest.mark.parametrize("wrong", ["chain", "count"])
async def test_an_event_committed_under_a_mark_that_does_not_verify_it_violates_j2_alone(
    cluster, wrong, before, disabled
) -> None:
    """The mark's chain or count is changed after `before` events are committed, the source untouched."""
    assignment = await run_live(cluster, {**SCRIPT, "events": 2, "hold_at": 2})
    engine, looks = cluster.engines[assignment], Streams()

    def look() -> tuple[observed.Durable, set[str]]:
        durable, found = judged(cluster)
        return durable, violated({**found, "J2": looks.observe(durable)})

    for _ in range(before):
        assert engine.step()
        await cluster.ingest()
        assert look()[1] == set()
    assert engine.step()
    assert look()[1] == set()
    path = engine_records.mark_path(cluster.run_root / "run-1", 1)
    mark = read_record(path, engine_records.MARK_FIELDS)
    write_record(path, {**mark, **{"chain": {"chain": engine_records.EMPTY_CHAIN}, "count": {"count": 9}}[wrong]})
    assert look()[1] == set()  # what was committed before stands
    with seam.disabled(*disabled):
        await cluster.ingest()
    durable, found = look()
    committed = len(durable.catalogue.events.get(("run-1", 1), ()))
    if disabled:
        assert (committed, durable.catalogue.holds) == (before + 1, {})
        assert found == {"J2"} and j2_one_stream(durable)
    else:
        assert (committed, durable.catalogue.holds) == (before, {"run-1": ("history_unavailable",)})
        assert found == set()


@pytest.mark.parametrize("disabled", [(), ("welcome_binding",)], ids=["intact", "disabled"])
async def test_a_command_applied_before_the_worker_is_bound_violates_j3_alone(cluster, disabled) -> None:
    with seam.disabled(*disabled):
        await run_to_its_verdict(cluster)
    durable, found = judged(cluster)
    assert durable.catalogue.verdicts["run-1", 1]["outcome"] == "succeeded"
    assert violated(found) == ({"J3"} if disabled else set()), found


ABORT_GUARDS = {
    "intact": ((), "stopped", set()),
    # the launcher then calls the engine it signalled `failed`, which its verdict repeats
    "signal_proves_abort": (("signal_proves_abort",), "already_exited", {"J3", "J6"}),
    "retry_keeps_command_id": (("retry_keeps_command_id",), "already_exited", {"J3"}),
    "answer_from_evidence": (("answer_from_evidence",), "stopped", {"J3"}),
}


@pytest.mark.parametrize("case", sorted(ABORT_GUARDS))
async def test_the_answer_of_a_real_abort_is_judged_by_what_became_of_its_engine(cluster, monkeypatch, case) -> None:
    """The reply to the abort's first `stop` is lost, and the engine dies of its signal."""
    disabled, answer, expected = ABORT_GUARDS[case]
    assignment = await run_live(cluster)
    signals: list[int] = []
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda handle, number: signals.append(number))
    handle, lost = cluster.launcher.handle, []

    def losing(request):
        reply = handle(request)
        if request["verb"] == "stop" and not lost:
            lost.append(request)
            raise EOFError("the launcher ended the connection")
        return reply

    cluster.launcher.handle = losing
    with seam.disabled(*disabled):
        request = asyncio.create_task(cluster.controlling.admin.handle(socket_line.line(
            {"verb": "abort", "id": "c-1", "run": "run-1"}
        )))
        await turns()
        await cluster.pump()
        assert signals == [signal.SIGTERM]
        if case == "answer_from_evidence":  # it answers while the engine still runs
            cluster.pauses.advance(REPLY_PAUSE)
            await cluster.pump()
        found = [judged(cluster)[1]]
        cluster.kill(assignment, signal.SIGTERM)
        for _ in range(3):
            cluster.pauses.advance(REPLY_PAUSE)
            await cluster.pump()
        assert (await request)["answer"] == answer
        await cluster.ingest()
        found.append(judged(cluster)[1])
    assert set().union(*map(violated, found)) == expected, found


async def test_an_answer_with_no_begin_is_written_as_refused_admission(cluster) -> None:
    binding = {"run": "run-1", "epoch": 1, "assignment": "a-1", "kind": "note", "arguments": "{}", "principal": {"id": "local", "name": "local"}}
    reply = {"answer": "superseded", "result": None, "source": "log"}
    await cluster.records.answer_command("c-9", binding, reply)
    await cluster.records.answer_command("c-9", binding, reply)  # the same answer, written again
    found = [one for one in cluster.tap.records if one["event"] == "admission"]
    assert [(one["admitted"], one["answer"], one["state"]) for one in found] == [(False, "superseded", None)]


async def test_a_refused_admission_whose_write_failed_answered_nothing(tmp_path) -> None:
    async def failing(*args) -> None:
        raise OSError("the disk is full")

    store = SimpleNamespace(
        begin_command=failing, answer_command=failing, command=lambda command: None,
        assignment=lambda assignment: None, assignments=list, binding=lambda: {"catalogue": "cat-1"},
    )
    tap = Tap(clock=FakeClock(), snapshot=dict)
    tap.store(WORKER, store)
    binding = {"run": "run-1", "epoch": 1, "assignment": "a-1", "kind": "note", "arguments": "{}", "principal": {"id": "local", "name": "local"}}
    with pytest.raises(OSError):
        await store.answer_command("c-9", binding, {"answer": "superseded", "result": None, "source": "log"})
    assert tap.records == ()
    with pytest.raises(OSError):
        await store.begin_command("c-9", binding)
    assert [(one["admitted"], one["failed"]) for one in tap.records] == [(True, False), (True, True)]


def copy_on_node_b(cluster: Cluster, root, assignment: str) -> FakeEngine:
    """An injected copy of the assignment, started by a launcher on another installation's run root."""
    root.mkdir()
    write_record(engine_records.run_root_marker_path(root), {"identity": "inst-b"})
    launcher = Launcher(
        run_root=root, engine_command=["engine"], launch_timeout=30, clock=FakeClock(),
        spawn=cluster.tap.spawn("launcher:node-b", cluster._spawn),
    )
    launcher.open()
    cluster.tap.copy_injected("launcher:node-b", assignment)
    launcher.handle({
        "verb": "start", "run": "run-1", "assignment": assignment, "epoch": 1,
        "payload": cluster.observer.catalogue().assignments[assignment]["payload"].decode(),
    })
    launcher.close()
    return cluster.engines[assignment]


async def test_another_installations_copy_never_stands_for_the_assignments_own_records(cluster, tmp_path) -> None:
    assignment = await run_to_its_verdict(cluster)
    alone = observed.read_durable(cluster.observer, [cluster.run_root])
    other = tmp_path / "other"
    copy_on_node_b(cluster, other, assignment)
    both = observed.read_durable(cluster.observer, [cluster.run_root, other])
    assert set(both.engines) == {(str(cluster.run_root), "run-1"), (str(other), "run-1")}
    assert (both.marks, both.sources, both.launched, both.effects) == (
        alone.marks, alone.sources, alone.launched, alone.effects
    )
    assert j1_one_launch(both, cluster.tap.records) == [] and j2_one_stream(both) == []


def forget_application(run_dir, command: str) -> None:
    """Take the line of `command`'s application out of the run's oracle file."""
    kept = [
        line for line in Path(oracle_path(run_dir)).read_bytes().splitlines(keepends=True)
        if json.loads(line).get("command") != command
    ]
    Path(oracle_path(run_dir)).write_bytes(b"".join(kept))


# case -> whether inst-a's engine applied c-1, inst-b's did, and inst-b's root kept its marker
APPLICATIONS = {
    "assigned_only": (True, False, True),
    "foreign_only": (False, True, True),
    "assigned_and_foreign": (True, True, True),
    "unmarked_root_only": (False, True, False),
    "assigned_and_unmarked_root": (True, True, False),
}


@pytest.mark.parametrize("case", list(APPLICATIONS))
async def test_j3_credits_only_an_application_under_the_assigned_installation(cluster, tmp_path, case) -> None:
    assigned, foreign, marked = APPLICATIONS[case]
    assignment = await run_to_its_verdict(cluster)
    other = tmp_path / "other"
    engine = copy_on_node_b(cluster, other, assignment)
    if foreign:
        engine_records.send_command(
            other / "run-1", inbox=1, command="c-1", assignment=assignment, epoch=1, kind="note"
        )
        assert engine.step()
    engine.release()
    while not engine.done:
        engine.step()
    if not assigned:
        forget_application(cluster.run_root / "run-1", "c-1")
    if not marked:
        os.unlink(engine_records.run_root_marker_path(other))

    durable = observed.read_durable(cluster.observer, [cluster.run_root, other])
    expected = []
    if foreign:
        expected.append(
            f"J3: c-1 was applied in run run-1 by installation {'inst-b' if marked else None},"
            " not the one its assignment was issued to"
        )
    if assigned and foreign:
        expected.append("J3: c-1 was applied 2 times")
    if not assigned:
        expected.append("J3: c-1 is answered ok and was never applied by its assignment's engine")
    assert j3_commands_once(durable, cluster.tap.records) == expected


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        ("indeterminate", "J3: c-1 is answered indeterminate with nothing that leaves it uncertain"),
        ("engine_gone", "J3: c-1 is answered engine_gone and no engine of {} was spawned"),
    ],
)
async def test_j3_takes_no_engines_start_or_end_from_another_installation(cluster, tmp_path, answer, problem) -> None:
    """Only a foreign engine of the assignment is left to have started and ended."""
    assignment = await run_to_its_verdict(cluster)
    other = tmp_path / "other"
    engine = copy_on_node_b(cluster, other, assignment)
    engine.release()
    while not engine.done:
        engine.step()
    durable = observed.read_durable(cluster.observer, [cluster.run_root, other])
    del durable.engines[str(cluster.run_root), "run-1"]
    binding = durable.catalogue.bindings["c-1"]
    binding["answer"] = codec.canonical_dumps({**codec.decode(binding["answer"]), "answer": answer}).decode()
    tap = [one for one in cluster.tap.records if one["event"] != "spawn" or one["injected"]]
    assert problem.format(assignment) in j3_commands_once(durable, tap)


async def test_the_observer_reads_only_and_is_reopened_at_a_controller_death(cluster, agreeing_stores) -> None:
    agreeing_stores.damaged(cluster.observer.path)  # it ends with rows written by hand, past the journal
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
    found = cluster.observer.admission()
    generation, commits = found.pop("generation"), found.pop("commits")
    assert found == {"stop": (), "holds": {"run-9": ("launch_ambiguous",)}, "aborts": ()}
    # one transaction for each commit that raised the generation, none for the rows written by hand
    assert 0 < generation <= commits


def test_the_names_the_test_support_keeps_are_the_packages_own() -> None:
    assert tapped.EVIDENCE_DIR == EVIDENCE_DIR
    assert (observed.LAUNCHER_STATE_DIR, observed.LAUNCHER_EFFECTS_DIR) == (STATE_DIR, EFFECTS_DIR)
