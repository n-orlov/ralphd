"""What an earlier, settled epoch still says after its run was resumed (PRD P.4 historical evidence, E.4).

The controller and the worker, its command handling included, are the real ones on a hand-moved link
(``test_dist_links.Answering``). The first epoch's engine, a fake one, has emitted two events and
failed, the client's command ``c-1`` is bound to it and its frame not yet delivered, and the run is
resumed. The first epoch's frames are then delivered again, as they were sent or altered, and its
commands answered.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import NamedTuple

import pytest

from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import admin_server, audit, commands
from ralphd.dist.protocol import codec, engine_records, seam
from ralphd.dist.protocol.durable import read_record
from ralphd.dist.worker.commands import Commands
from ralphd.dist.worker.records import WorkerRecords
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.engine import read_counter
from ralphd.testing.distfake.launcher_answers import reply
from tests.component.distributed.test_dist_completion import restart_controller
from tests.component.distributed.test_dist_links import (
    Answering,
    assigned,
    changed,
    decoded,
    of_type,
)
from tests.component.distributed.test_dist_refusal_matrix_holds import admit
from tests.component.distributed.test_dist_resume_rules import resume

pytestmark = pytest.mark.component

CATALOGUE = (
    "assignments", "events", "event_cursors", "completion_pending", "verdicts", "command_bindings", "holds", "stop",
)
BINDINGS = "SELECT command_id, epoch, answer FROM command_bindings ORDER BY command_id"
HOLDS = "SELECT run_id, cause FROM holds"


class Resumable(Answering):
    """The launcher has an engine of the first epoch's assignment only, and nothing of any other."""

    async def query(self, run: str, assignment: str) -> dict:
        path = engine_records.identity_path(str(self.run_root / run))
        identity = read_record(path, engine_records.IDENTITY_FIELDS)
        if identity is not None and identity["assignment"] != assignment:
            return reply("none")
        return await super().query(run, assignment)

    async def restart_worker(self) -> None:
        """The worker process dies and another starts, not yet linked."""
        self.commands.close()
        self.records = WorkerRecords(self.records.state_dir)

        async def answered(command, binding, found) -> None:
            await self.session.result(command, binding, found)

        self.commands = Commands(
            store=self.records, run_root=self.run_root, query=self.query, request=self.request,
            clock=FakeClock(), answered=answered,
        )
        await self.commands.reissue(await self.records.unfinish_begun())


@pytest.fixture
def wire(tmp_path):
    seam.reset_hits()
    one = Resumable(tmp_path)
    one.reads_launcher = True
    yield one
    one.close()


class History(NamedTuple):
    events: list[str]  # the first epoch's frames as the worker sent them
    finished: str
    command: str  # `c-1`, sent under the first epoch and not yet given to the worker
    resumed: str  # the second epoch's assignment frame, not yet given to the worker


async def resumed_history(wire: Resumable, kind: str = "note") -> History:
    await assigned(wire, "run-1")
    wire.engine("run-1", 2, outcome="failed")
    await wire.ingest()
    events = [message for message in wire.up if decoded(message)["type"] == "events"]
    await wire.pump()
    commands.request(wire.controller, wire.ledger, "c-1", "run-1", kind, "{}", principal=audit.LOCAL)
    [command] = wire.take_down()
    wire.end("run-1")
    await wire.ingest()
    [finished] = [message for message in wire.up if decoded(message)["type"] == "finished"]
    await wire.pump()
    assert (await resume(wire))["epoch"] == 2
    [second] = wire.take_down()
    assert wire.committed() == [1, 2] and len(events) == 2
    return History(events, finished, command, second)


def catalogue(wire: Resumable) -> tuple:
    """The ledger's generation and everything a frame of the settled epoch could change."""
    return wire.ledger.read(
        lambda view: (view.generation, {name: view.rows(f"SELECT * FROM {name}") for name in CATALOGUE})
    )


def of_this_link(wire: Resumable, message: str, **fields) -> str:
    """A worker's frame, as the next numbered one of the current link."""
    link = wire.controller.links["node-a"]
    return changed(message, link=link.link, attempt=link.attempt, number=link.inbound.applied + 1, **fields)


def delivered(wire: Resumable, message: str) -> str:
    """Give the controller the frame; what its link ack says of it."""
    wire.take_down()
    assert wire.give_up(message)
    [ack] = of_type(wire.take_down(), "link_ack")
    [done] = ack["dispositions"]
    return done["disposition"]


async def answer_first(wire: Resumable, history: History) -> str:
    """Give the worker `c-1`'s frame and the second epoch's assignment, and the controller all that
    comes of it: the `result` frame."""
    await wire.give_down(history.command)
    [result] = [message for message in wire.up if decoded(message)["type"] == "result"]
    await wire.give_down(history.resumed)
    await wire.pump()
    return result


# ---- evidence equal to the settled history ----------------------------------------------------------


def accepted_again(history: History) -> str:
    first = decoded(history.events[0])
    return codec.canonical_dumps(
        {name: first[name] for name in ("link", "attempt", "number", "run", "epoch", "assignment")}
        | {"type": "accepted"}
    ).decode()


EQUAL = {
    "the_first_event": lambda history, result: history.events[0],
    "the_last_event": lambda history, result: history.events[1],
    "the_tuple": lambda history, result: history.finished,
    "the_result": lambda history, result: result,
    "the_acceptance": lambda history, result: accepted_again(history),
}


@pytest.mark.parametrize("name", EQUAL)
async def test_evidence_equal_to_a_settled_history_is_acked_and_changes_nothing(wire, name: str) -> None:
    history = await resumed_history(wire)
    result = await answer_first(wire, history)
    before = catalogue(wire)

    assert delivered(wire, of_this_link(wire, EQUAL[name](history, result))) == "applied"

    assert catalogue(wire) == before


async def test_a_hello_reporting_the_settled_epoch_as_it_was_holds_nothing(wire) -> None:
    history = await resumed_history(wire)
    await answer_first(wire, history)
    before = catalogue(wire)[1]
    entries = decoded(await wire.hello())["entries"]
    assert sorted(entry["epoch"] for entry in entries) == [1, 2]

    await wire.connect()
    await wire.pump()

    assert catalogue(wire)[1] == before


# ---- evidence that differs from the settled history --------------------------------------------------


def event(history: History, seq: int, content_of: int) -> str:
    """The first epoch's `events` frame carrying, at `seq`, what its event `content_of` holds."""
    [sent] = decoded(history.events[content_of - 1])["events"]
    return changed(history.events[0], events=[{"seq": seq, "content": sent["content"]}])


def tuple_with(history: History, **changes) -> str:
    """The first epoch's `finished` frame with its tuple changed, the launcher's reading beside it
    saying the same."""
    fields = decoded(history.finished)
    tup = {**fields["tuple"], **changes}
    mark = {**fields["launcher"]["mark"], "count": tup["final"]}
    launcher = {**fields["launcher"], "outcome": tup["outcome"], "mark": mark}
    return changed(history.finished, tuple=tup, launcher=launcher)


class Differs(NamedTuple):
    frame: object  # (history, result) -> the frame
    cause: str


DIFFERS = {
    "an_event_of_other_content": Differs(lambda h, r: event(h, 1, 2), "history_conflict"),
    "an_event_past_the_final": Differs(lambda h, r: event(h, 3, 2), "history_conflict"),
    "an_event_after_a_gap": Differs(lambda h, r: event(h, 5, 2), "history_conflict"),
    "a_tuple_of_another_outcome": Differs(lambda h, r: tuple_with(h, outcome="succeeded"), "completion_conflict"),
    "a_tuple_of_a_later_final": Differs(lambda h, r: tuple_with(h, final=3), "completion_conflict"),
    "another_answer": Differs(lambda h, r: changed(r, answer="ok", result=1), "command_conflict"),
    "an_event_named_for_the_new_epoch": Differs(
        lambda h, r: changed(h.events[0], epoch=2), "execution_mismatch"
    ),
}


@pytest.mark.parametrize("name", DIFFERS)
async def test_evidence_that_differs_from_a_settled_history_holds_by_kind(wire, name: str) -> None:
    one = DIFFERS[name]
    history = await resumed_history(wire)
    result = await answer_first(wire, history)
    before = catalogue(wire)[1]

    assert delivered(wire, of_this_link(wire, one.frame(history, result))) == "refused"

    after = catalogue(wire)[1]
    assert wire.rows(HOLDS) == [("run-1", one.cause)]
    assert {name: rows for name, rows in after.items() if name != "holds"} == {
        name: rows for name, rows in before.items() if name != "holds"
    }


async def test_a_hello_with_another_tuple_of_the_settled_epoch_holds_completion_conflict(wire) -> None:
    history = await resumed_history(wire)
    await answer_first(wire, history)
    before = catalogue(wire)[1]
    fields = decoded(await wire.hello())
    [settled] = [entry for entry in fields["entries"] if entry["epoch"] == 1]
    settled["completion"]["outcome"] = settled["launcher"]["outcome"] = "succeeded"
    fields["digest"] = manifests.manifest_digest(fields)

    admit(wire, codec.canonical_dumps(fields).decode())

    assert wire.rows(HOLDS) == [("run-1", "completion_conflict")]
    after = catalogue(wire)[1]
    assert (after["events"], after["verdicts"]) == (before["events"], before["verdicts"])


# ---- commands of the settled epoch -------------------------------------------------------------------


def nothing_applied(wire: Resumable) -> None:
    """No engine of either epoch was given a command."""
    run_dir = wire.run_root / "run-1"
    assert not any(Path(engine_records.inbox_dir(run_dir, epoch)).exists() for epoch in (1, 2))
    assert read_counter(run_dir) == 0


def answer_of(wire: Resumable, command: str = "c-1") -> tuple[int, str]:
    [(epoch, record)] = [(epoch, answer) for known, epoch, answer in wire.rows(BINDINGS) if known == command]
    return epoch, codec.decode(record)["answer"]


async def test_a_command_received_after_the_resume_is_engine_gone_from_the_finished_record(wire) -> None:
    history = await resumed_history(wire)
    events, verdicts = wire.committed(), catalogue(wire)[1]["verdicts"]

    result = await answer_first(wire, history)

    assert (decoded(result)["answer"], decoded(result)["source"]) == ("engine_gone", "record")
    assert wire.records.command("c-1")["reply"]["answer"] == "engine_gone"
    assert answer_of(wire) == (1, "engine_gone")
    assert (wire.committed(), catalogue(wire)[1]["verdicts"], wire.rows(HOLDS)) == (events, verdicts, [])
    nothing_applied(wire)


async def test_a_restarted_worker_answers_a_command_of_the_settled_epoch_engine_gone(wire) -> None:
    history = await resumed_history(wire)
    await wire.restart_worker()
    await wire.connect()
    welcome, *rest = wire.take_down()
    assert [decoded(message)["type"] for message in rest] == ["resend", "lookup"]
    resend, lookup = rest
    await wire.give_down(welcome)
    await wire.give_down(resend)
    wire.take_up()
    now = decoded(lookup)

    # the frame the first process never received, in the place of the `lookup`
    frame = changed(history.command, link=now["link"], attempt=now["attempt"], number=now["number"])
    await wire.give_down(frame)

    [sent] = of_type(wire.up, "result")
    assert (sent["answer"], sent["source"], sent["epoch"]) == ("engine_gone", "record", 1)
    await wire.pump()
    assert answer_of(wire) == (1, "engine_gone") and wire.rows(HOLDS) == []
    nothing_applied(wire)


async def test_the_answer_stays_after_a_restart(wire) -> None:
    history = await resumed_history(wire)
    await wire.give_down(history.command)
    wire.take_up()  # the result is lost with the link
    await wire.restart_worker()

    await wire.connect()  # the hello brings the logged answer, so nothing is asked
    assert [decoded(message)["type"] for message in wire.take_down()] == ["welcome", "resend"]

    assert wire.records.command("c-1")["reply"] == {"answer": "engine_gone", "result": None, "source": "record"}
    assert answer_of(wire) == (1, "engine_gone") and wire.rows(HOLDS) == []
    nothing_applied(wire)


# how far `c-1` got before the controller restarted, what the controller then sends for it, and what a
# retry of it is answered
RETRIED = {
    "from_the_catalogue": ([], "engine_gone"),
    "from_the_workers_log": ([], "engine_gone"),
    "by_lookup_of_a_command_never_received": ([("lookup", "c-1", 1)], "superseded"),
}


@pytest.mark.parametrize("name", RETRIED)
async def test_a_retry_after_a_restart_is_never_forwarded_to_the_new_engine(wire, name: str) -> None:
    wanted, answered = RETRIED[name]
    history = await resumed_history(wire)
    if name == "from_the_catalogue":
        await answer_first(wire, history)
    elif name == "from_the_workers_log":
        await wire.give_down(history.command)
        wire.take_up()  # the result is lost with the link

    restart_controller(wire)
    catalogue_path = str(wire.run_root.parent / "catalogue.db")
    admin = admin_server.Admin(wire.controller, wire.ledger, catalogue=catalogue_path)
    retry = socket_line.line({"verb": "command", "id": "c-1", "run": "run-1", "kind": "note", "arguments": {}})
    await wire.connect()
    asked = asyncio.ensure_future(admin.handle(retry))
    await asyncio.sleep(0)
    sent = [decoded(message) for message in wire.take_down()]
    assert [
        (one["type"], one["command"], one["epoch"]) for one in sent if one["type"] not in ("welcome", "resend")
    ] == wanted
    await wire.connect()  # the frames looked at are sent again
    await wire.pump()

    assert await asked == {"ok": True, "id": "c-1", "state": "answered", "answer": answered, "result": None}
    assert len(wire.rows(BINDINGS)) == 1 and wire.rows(HOLDS) == []
    nothing_applied(wire)


@pytest.mark.parametrize("arrival", ["lost", "received_after_the_resume"])
async def test_an_older_abort_is_never_delivered_to_the_new_epoch(wire, arrival: str) -> None:
    history = await resumed_history(wire, commands.ABORT)
    requests: list[dict] = []
    real = wire.commands.request

    async def request(message):
        requests.append(dict(message))
        return await real(message)

    wire.commands.request = request
    if arrival == "received_after_the_resume":
        await wire.give_down(history.command)
        await wire.give_down(history.resumed)
    else:
        await wire.connect()
    wire.collect()
    frames_down = [decoded(message) for message in wire.down]
    assert [one["type"] for one in frames_down] == (
        [] if arrival == "received_after_the_resume" else ["welcome", "resend", "lookup"]
    )
    assert all(one["epoch"] == 1 for one in frames_down if one["type"] == "lookup")
    await wire.pump()
    await wire.connect()
    wire.collect()
    assert not [one for one in map(decoded, wire.down) if one["type"] in ("command", "lookup")]
    await wire.pump()

    answer = "already_exited" if arrival == "received_after_the_resume" else "superseded"
    assert answer_of(wire) == (1, answer)
    assert requests == [] and wire.rows(HOLDS) == []
    assert wire.rows("SELECT epoch FROM verdicts") == [(1,)]
    nothing_applied(wire)
