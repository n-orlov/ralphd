"""What the controller reads for one frame, one command and one send (PRD D.1).

The real hello admission, welcome, frame handling, dispatch, admin `command` verb and retransmit timer
on a seeded catalogue: run-n is assignment a-n on node-a. Each test traces the statements one of these
runs on the ledger's connection and asks SQLite for their query plans: none may read through a table
that keeps a row of a finished run.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import admin_server, assignments, commands, links
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Decision, Ledger, Write
from ralphd.dist.controller.stop_holds import HoldCause, StopCause, hold_writes, stop_writes
from ralphd.dist.protocol import frames
from ralphd.dist.store import catalogue as store
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock

pytestmark = pytest.mark.component

# the tables that hold no row of a finished run; every other one may be read by a key alone
NO_ROW_OF_A_RUN = frozenset({
    "api_tokens", "catalogue_meta", "connection_attempts", "enrolment_tokens", "node_keys", "nodes", "queue", "stop",
})
# node-a's manifest once run-1 has ended
ENDED = [manifests.finished_entry(1), manifests.assignment_entry(2), manifests.assignment_entry(3)]
# the two reads no key serves, each named by what its statement says
ABORT_OF_A_RESENT_ASSIGNMENT = {"command_bindings": "kind = 'abort'"}
JOB_OF_A_RUN_NOT_IN_RUNS = {"jobs": "FROM jobs WHERE run_id = "}

_TEXT = re.compile(r"'(?:[^']|'')*'")
_NAMED = re.compile(r"\b(?:FROM|JOIN|UPDATE|INTO)\s+(\w+)(?:\s+(?:AS\s+)?(?!(?:ON|WHERE|SET|ORDER|UNION)\b)(\w+))?")
_STEP = re.compile(r"(SCAN|SEARCH) (?:TABLE )?(\w+)")


class Connection:
    def __init__(self) -> None:
        self.transport = self

    def abort(self) -> None:
        pass

    async def send(self, message, text=None) -> None:
        pass


class Plane:
    def __init__(self, directory: Path, *, seed=manifests.seed_catalogue) -> None:
        path = directory / "catalogue.db"
        path.touch()
        store.create_catalogue(path, manifests.CATALOGUE).close()
        conn = sqlite3.connect(path, isolation_level=None)
        seed(conn)
        conn.close()
        self.conn = store.open_connection(path)
        self.plans = sqlite3.connect(path)
        self.ledger = Ledger(self.conn, die=pytest.fail)
        # a request's wait must not pass the retransmit interval: what is sent is counted
        self.controller = Controller(clock=FakeClock(), node_auth="none", request_timeout=0.001)
        self.admin = admin_server.Admin(self.controller, self.ledger, catalogue=str(path))
        self.statements: list[str] = []
        self.numbered = 0  # the worker's frames on node-a's link
        self.attempt = 0

    def close(self) -> None:
        self.plans.close()
        self.conn.close()

    # ---- what is read ------------------------------------------------------------------------------

    @contextmanager
    def traced(self) -> Iterator[None]:
        """Keep the statements run inside, instead of what an earlier block kept."""
        self.statements = []
        self.conn.set_trace_callback(self.statements.append)
        try:
            yield
        finally:
            self.conn.set_trace_callback(None)

    def read_through(self, statement: str) -> set[str]:
        """The tables that keep rows of runs and that the plan of `statement` reads through."""
        shape = _TEXT.sub("''", statement)
        aliases = {alias: table for table, alias in _NAMED.findall(shape) if alias}
        found = set()
        for *_, detail in self.plans.execute(f"EXPLAIN QUERY PLAN {statement}"):
            step = _STEP.match(detail)
            # an automatic index is built by reading the whole table
            if step and (step[1] == "SCAN" or "AUTOMATIC" in detail):
                found.add(aliases.get(step[2], step[2]))
        return found - NO_ROW_OF_A_RUN - {"CONSTANT"}

    def scans(self, allowed: dict[str, str] | None = None) -> list[tuple[str, str]]:
        """(table, statement) of each traced read through a table that `allowed` does not excuse."""
        assert any(statement.startswith("SELECT") for statement in self.statements), "nothing was traced"
        found = []
        for statement in self.statements:
            if statement.startswith(("BEGIN", "COMMIT", "ROLLBACK", "PRAGMA", "--")):
                continue
            for table in sorted(self.read_through(statement)):
                said = (allowed or {}).get(table)
                if said is None or said not in statement:
                    found.append((table, statement))
        return found

    def scanned(self) -> set[str]:
        return {table for table, _ in self.scans()}

    # ---- the worker ----------------------------------------------------------------------------------

    async def connect(self, entries: list | None = None) -> None:
        """A new welcomed link of node-a, its manifest as of three healthy runs unless given."""
        self.attempt += 1
        if entries is None:
            entries = [manifests.assignment_entry(n) for n in (1, 2, 3)]
        connection = Connection()
        admission, link = links.accept_hello(
            self.controller, self.ledger, manifests.hello(entries, attempt=self.attempt), connection
        )
        assert admission.outcome == "admitted", admission
        await links.admit(self.controller, self.ledger, admission, link, connection)
        self.numbered = 0
        self.taken()

    def disconnect(self) -> None:
        links.end_link(self.controller, self.ledger, "inst-a", self.controller.links["inst-a"].link, "closed")

    def taken(self) -> list[frames.Frame]:
        """The frames queued for node-a since the last look."""
        link, found = self.controller.links.get("inst-a"), []
        while link is not None and not link.outbox.empty():
            found.append(frames.decode_frame(link.outbox.get_nowait(), sender=frames.CONTROLLER))
        return found

    def sent(self) -> list[str]:
        return [frame.type for frame in self.taken() if frame.numbered]

    def deliver(self, frame_type: str, **fields) -> list[frames.Frame]:
        """One frame of node-a's link, a numbered one as its next: what the controller queues for it."""
        link = self.controller.links["inst-a"]
        if frame_type != "position_query":
            self.numbered += 1
            fields["number"] = self.numbered
        message = frames.encode_frame(frame_type, link=link.link, attempt=link.attempt, **fields).decode()
        assert links.receive(self.controller, self.ledger, "node-a", "inst-a", message)
        return self.taken()

    def disposed(self, frame_type: str, **fields) -> str:
        [ack] = [frame for frame in self.deliver(frame_type, **fields) if frame.type == "link_ack"]
        [one] = ack["dispositions"]
        return one["disposition"]

    def events(self, *seqs: int, n: int = 1, run: int | None = None, assignment: str | None = None) -> str:
        return self.disposed(
            "events", assignment=assignment or f"a-{n}", run=f"run-{run or n}", epoch=1,
            events=[{"seq": seq, "content": {"at": seq}} for seq in seqs],
        )

    def finished(self, *, n: int = 1, final: int = 0, outcome: str = "succeeded") -> str:
        return self.disposed(
            "finished", run=f"run-{n}", tuple=manifests.completion(n, outcome=outcome, final=final),
            launcher=manifests.launcher("exited", outcome=outcome, evidence="child"),
        )

    def interval(self) -> list[str]:
        """The retransmit interval passes: what is queued again."""
        self.controller.clock.advance(self.controller.retransmit_interval)
        return self.sent()

    # ---- the client ----------------------------------------------------------------------------------

    async def ask(self, command: str = "c-1", *, run: str = "run-1", kind: str = "note", arguments=None) -> dict:
        """The reply of one `command` or `abort` request, its timeout passing if nothing answers it."""
        request = {"verb": "command", "id": command, "run": run, "kind": kind, "arguments": arguments or {}}
        if kind == "abort":
            request = {"verb": "abort", "id": command, "run": run}
        task = asyncio.create_task(self.admin.handle(socket_line.line(request)))
        await asyncio.sleep(0)
        if not task.done():
            self.controller.clock.advance(self.controller.request_timeout)
        return await task

    # ---- the catalogue ---------------------------------------------------------------------------------

    def write(self, *writes: Write) -> None:
        self.ledger.transition(lambda view: Decision(writes))

    def rows(self, sql: str, params=()) -> list:
        return self.ledger.read(lambda view: view.rows(sql, params))

    def queued(self, n: int) -> None:
        """A job of a run of its own that waits for node-a."""
        self.write(
            Write("INSERT INTO jobs VALUES (?, ?, ?, 'node-a', ?, 1)",
                  (f"job-{n}", manifests.PAYLOAD, manifests.SHA, f"run-{n}")),
            Write("INSERT INTO queue (job_id, node) VALUES (?, 'node-a')", (f"job-{n}",)),
        )

    def dispatched(self) -> str:
        """The assignment id of a queued job's run, dispatched now."""
        self.queued(9)
        assignments.dispatch(self.controller, self.ledger)
        [(assignment,)] = self.rows("SELECT assignment_id FROM assignments WHERE run_id = 'run-9'")
        return assignment

    def hold(self, run: str) -> None:
        self.ledger.transition(lambda view: Decision(hold_writes(view, [HoldCause(run, "history_conflict", {})])[0]))

    def stop(self) -> None:
        self.ledger.transition(lambda view: Decision(stop_writes(view, [StopCause("unknown_binding", {})])))


@pytest.fixture
def plane(tmp_path: Path) -> Iterator[Plane]:
    made = Plane(tmp_path)
    yield made
    made.close()


def test_the_plan_reader_sees_a_read_through_a_table_and_through_its_alias(plane) -> None:
    assert plane.read_through("SELECT 1 FROM jobs WHERE run_id = 'run-1'") == {"jobs"}
    assert plane.read_through("SELECT 1 FROM verdicts v WHERE v.assignment_id = 'a-1'") == {"verdicts"}
    assert plane.read_through(
        "SELECT 1 FROM assignments a JOIN command_bindings c ON c.assignment_id = a.assignment_id"
        " WHERE a.assignment_id = 'a-1'"
    ) == {"command_bindings"}
    assert plane.read_through("SELECT 1 FROM runs WHERE run_id = 'run-1'") == set()
    assert plane.read_through("SELECT 1 FROM queue") == set()


# ---- a worker's frames ----------------------------------------------------------------------------------


async def test_events_frames_read_no_table_through(plane) -> None:
    await plane.connect()
    assert plane.finished(n=2, final=2) == "applied"  # a pending completion of run-2
    with plane.traced():
        assert plane.events(1, 2) == "applied"
        assert plane.events(1, 2) == "applied"  # repeated
        assert plane.events(1, 2, n=2) == "applied"  # reaches the final: the verdict is committed
        assert plane.events(3, n=2) == "refused"  # above the final
        assert plane.events(9) == "refused"  # a gap
        assert plane.events(3) == "refused"  # of a held run
        assert plane.events(1, n=3, run=2) == "refused"  # another run than the assignment's
    assert plane.rows("SELECT run_id FROM verdicts") == [("run-2",)]
    assert plane.scans() == []


async def test_events_frames_under_the_stop_read_no_table_through(plane) -> None:
    await plane.connect()
    with plane.traced():
        assert plane.events(1, assignment="a-none") == "refused"  # an assignment never issued: the stop
        assert plane.events(1) == "refused"
    assert plane.rows("SELECT cause FROM stop") == [("unknown_assignment",)]
    assert plane.scans() == []


async def test_finished_frames_read_no_table_through(plane) -> None:
    await plane.connect()
    with plane.traced():
        assert plane.finished() == "applied"  # whole: the verdict with it
        assert plane.finished() == "applied"  # repeated
        assert plane.finished(n=2, final=2) == "applied"  # pending
        assert plane.finished(n=2, final=2) == "applied"
        assert plane.finished(n=2, final=3) == "refused"  # a second tuple
        assert plane.finished(outcome="failed") == "refused"
    assert plane.rows("SELECT run_id FROM verdicts") == [("run-1",)]
    assert plane.scans() == []


async def test_position_queries_read_no_table_through(plane) -> None:
    await plane.connect()
    assert plane.events(1) == "applied"
    with plane.traced():
        for _ in range(2):  # and repeated
            [answer] = plane.deliver("position_query", run="run-1", epoch=1)
            assert (answer.type, answer["position"]) == ("event_ack", 1)
        assert plane.deliver("position_query", run="run-none", epoch=1) == []  # no assignment of it here
        assert plane.deliver("position_query", run="run-1", epoch=2) == []  # never issued: the stop
    assert plane.scans() == []


# ---- commands -------------------------------------------------------------------------------------------


async def test_admitting_a_command_for_an_assigned_run_reads_no_table_through(plane) -> None:
    await plane.connect()
    with plane.traced():
        assert (await plane.ask())["state"] == "pending"  # bound and sent
        assert (await plane.ask())["state"] == "pending"  # repeated
        assert (await plane.ask(run="run-2"))["reason"] == "command_id_reused"
    assert plane.sent() == ["command"]
    assert plane.scans() == []
    plane.hold("run-2")
    plane.disconnect()
    with plane.traced():
        assert (await plane.ask("c-2", run="run-2"))["reason"] == "held"
        assert (await plane.ask("c-3"))["reason"] == "node_unreachable"
    assert plane.scans() == []
    plane.stop()
    with plane.traced():
        assert (await plane.ask("c-4"))["reason"] == "stopped"
    assert plane.scans() == []


async def test_admitting_an_abort_for_an_assigned_run_reads_no_table_through(plane) -> None:
    await plane.connect()
    assert plane.finished(n=2) == "applied"
    plane.write(Write("UPDATE assignments SET delivery = 'sent' WHERE assignment_id = 'a-3'"))
    with plane.traced():
        assert (await plane.ask(kind="abort"))["state"] == "pending"
        assert (await plane.ask(kind="abort"))["state"] == "pending"
        assert (await plane.ask("c-2", run="run-2", kind="abort"))["reason"] == "already_finished"
        assert (await plane.ask("c-3", run="run-3", kind="abort"))["reason"] == "abort_not_accepted"
    assert plane.sent() == ["command"]
    assert plane.scans() == []
    plane.disconnect()
    plane.write(Write("UPDATE assignments SET delivery = 'accepted' WHERE assignment_id = 'a-3'"))
    with plane.traced():
        assert (await plane.ask("c-4", run="run-3", kind="abort"))["reason"] == "abort_unavailable_offline"
    assert plane.scans() == []


async def test_a_command_for_a_run_that_no_row_of_runs_names_may_read_jobs_through(plane) -> None:
    await plane.connect([manifests.assignment_entry(n) for n in (1, 2, 3)])
    plane.write(
        Write("INSERT INTO jobs VALUES ('job-8', ?, ?, 'node-b', 'run-8', 1)", (manifests.PAYLOAD, manifests.SHA))
    )
    for command, run, reason in (("c-1", "run-8", "not_assigned"), ("c-2", "run-none", "run_not_found")):
        with plane.traced():
            assert (await plane.ask(command, run=run))["reason"] == reason
        assert plane.scanned() == {"jobs"}
        assert plane.scans(JOB_OF_A_RUN_NOT_IN_RUNS) == []


async def test_the_sends_of_a_command_read_no_table_through(plane) -> None:
    await plane.connect()
    with plane.traced():
        assert (await plane.ask())["state"] == "pending"
    assert plane.sent() == ["command"]  # the first send
    assert plane.scans() == []
    with plane.traced():
        assert plane.interval() == ["command"]  # retransmitted
    assert plane.scans() == []
    await plane.connect()
    with plane.traced():
        commands.hand_out(plane.controller, plane.ledger, "c-1")  # sent again
    assert plane.sent() == ["command"]
    assert plane.scans() == []
    assert plane.finished() == "applied"  # its assignment has ended: a lookup from now on
    await plane.connect(ENDED)
    with plane.traced():
        commands.hand_out(plane.controller, plane.ledger, "c-1")
    assert plane.sent() == ["lookup"]
    assert plane.scans() == []
    with plane.traced():
        assert plane.interval() == ["lookup", "lookup"]  # the welcome's and the one after it
    assert plane.scans() == []


async def test_a_command_that_is_not_sent_reads_no_table_through(plane) -> None:
    await plane.connect()
    assert (await plane.ask())["state"] == "pending"
    assert plane.sent() == ["command"]
    assert plane.finished() == "applied"
    with plane.traced():
        assert plane.interval() == []  # the retransmission finds it dead and ends the link
    assert plane.controller.links == {}
    assert plane.scans() == []
    await plane.connect(ENDED)
    plane.hold("run-1")
    with plane.traced():
        commands.hand_out(plane.controller, plane.ledger, "c-1")  # of a held run
    assert plane.sent() == []
    assert plane.scans() == []
    assert (await plane.ask("c-2", run="run-2"))["state"] == "pending"
    assert plane.sent() == ["command"]
    assert plane.disposed(
        "result", run="run-2", epoch=1, assignment="a-2", command="c-2", answer="ok", result=1, source="engine"
    ) == "applied"
    with plane.traced():
        commands.hand_out(plane.controller, plane.ledger, "c-2")  # answered
    assert plane.sent() == []
    assert plane.scans() == []
    assert (await plane.ask("c-3", run="run-3"))["state"] == "pending"
    assert plane.sent() == ["command"]
    plane.stop()
    with plane.traced():
        commands.hand_out(plane.controller, plane.ledger, "c-3")  # under the stop
    assert plane.sent() == []
    assert plane.scans() == []


# ---- assignments ------------------------------------------------------------------------------------------


async def test_the_first_send_of_an_assignment_reads_no_table_through(plane) -> None:
    await plane.connect()
    plane.queued(8)  # of a held run
    plane.hold("run-8")
    plane.write(  # of a run that another job owns
        Write("INSERT INTO jobs VALUES ('job-x', ?, ?, 'node-a', 'run-1', 1)", (manifests.PAYLOAD, manifests.SHA)),
        Write("INSERT INTO queue (job_id, node) VALUES ('job-x', 'node-a')"),
    )
    plane.queued(9)
    with plane.traced():
        assignments.dispatch(plane.controller, plane.ledger)
        assignments.dispatch(plane.controller, plane.ledger)  # nothing is left to send
    assert plane.sent() == ["assignment"]
    assert plane.scans() == []


@pytest.mark.parametrize("kind", [assignments.ASSIGNMENT, assignments.RESEND])
async def test_a_retransmitted_or_resent_assignment_reads_bindings_through_for_an_abort_alone(plane, kind) -> None:
    await plane.connect()
    assignment = plane.dispatched()
    if kind == assignments.RESEND:
        await plane.connect()  # the manifest lacks the assignment: the welcome resends it
    else:
        assert plane.sent() == ["assignment"]
    with plane.traced():
        assignments.hand_out(plane.controller, plane.ledger, "inst-a", assignment, kind)  # again
    assert plane.sent() == [kind]
    if kind == assignments.RESEND:
        assert plane.scanned() == {"command_bindings"}
        assert plane.scans(ABORT_OF_A_RESENT_ASSIGNMENT) == []
    else:
        assert plane.scans() == []
    with plane.traced():
        assert plane.interval() != []
    assert plane.scanned() == {"command_bindings"}
    assert plane.scans(ABORT_OF_A_RESENT_ASSIGNMENT) == []


@pytest.mark.parametrize("refusal", ["verdict", "held", "abort"])
async def test_an_assignment_that_is_not_sent_again_reads_bindings_through_for_an_abort_alone(plane, refusal) -> None:
    await plane.connect()
    assignment = plane.dispatched()
    assert plane.sent() == ["assignment"]
    if refusal == "verdict":
        assert plane.disposed(
            "finished", run="run-9", launcher=manifests.launcher("exited", outcome="succeeded", evidence="child"),
            tuple={"assignment": assignment, "epoch": 1, "outcome": "succeeded", "evidence": "child", "final": 0},
        ) == "applied"
    elif refusal == "held":
        plane.hold("run-9")
    else:
        assert plane.disposed("accepted", run="run-9", epoch=1, assignment=assignment) == "applied"
        reply = await plane.ask(run="run-9", kind="abort")
        assert reply.get("state") == "pending", reply
        assert plane.sent() == ["command"]
    with plane.traced():
        assignments.hand_out(plane.controller, plane.ledger, "inst-a", assignment, assignments.RESEND)
    assert plane.sent() == []
    assert plane.scans(ABORT_OF_A_RESENT_ASSIGNMENT) == []
    with plane.traced():
        assert plane.interval() == []  # the retransmission finds the frame dead and ends the link
    assert plane.controller.links == {}
    assert plane.scans(ABORT_OF_A_RESENT_ASSIGNMENT) == []
