"""D.3's refusal matrix, the rows about what a frame or its absence may cause (PRD D.3 rows 32 to 36
and 38).

For rows 33, 34 and 38 the controller is the real link handling on a real catalogue behind a loopback
websocket (the harness of ``test_dist_worker_start``), and time is the fake clock. For row 38 the
worker is the real start sequence on real records with the real launcher on a socket; the hellos and
reports of rows 33 and 34, which a healthy worker does not make, are written by the test. Rows 32, 35
and 36 are made on a hand-moved link (``test_dist_links.Wire``) between the real controller and the
real worker, a late or altered frame being the real one delivered again.
"""

from __future__ import annotations

import asyncio
import itertools
import os

import pytest

from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import needs

needs.require_websockets()

from websockets.exceptions import ConnectionClosed

from ralphd.dist.controller import (
    admin_server,
    assignments,
    audit,
    commands,
    delivery,
    links,
    manifest_transition,
)
from ralphd.dist.controller.classification import CLASSES
from ralphd.dist.controller.ledger import Decision
from ralphd.dist.controller.stop_holds import HoldCause, StopCause, hold_writes, stop_writes
from ralphd.dist.launcher.launcher import state_path
from ralphd.dist.protocol import codec, frames, seam, transport
from ralphd.dist.worker.session import Unacceptable
from ralphd.testing.distfake import manifests, opening
from ralphd.testing.distfake.arrivals import assert_delivered, hello_id, note
from tests.component.distributed.test_dist_completion import restart_controller
from tests.component.distributed.test_dist_links import (
    Connection,
    Wire,
    assigned,
    changed,
    decoded,
    of_type,
)
from tests.component.distributed.test_dist_refusal_matrix_fixtures import deliveries  # noqa: F401  (autouse)
from tests.component.distributed.test_dist_refusal_matrix_holds import completed
from tests.component.distributed.test_dist_resume_history import (
    DIFFERS,
    EQUAL,
    HOLDS,
    History,
    Resumable,
    answer_first,
    answer_of,
    catalogue,
    delivered,
    nothing_applied,
    of_this_link,
    resumed_history,
)
from tests.component.distributed.test_dist_worker_start import Admitting, node  # noqa: F401  (a fixture)
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component


@pytest.fixture
def controller(tmp_path, monkeypatch):
    one = Admitting(tmp_path, monkeypatch)
    yield one
    one.conn.close()


def starts(node) -> list[str]:  # noqa: F811
    return [request["assignment"] for request in node.asked if request["verb"] == "start"]


def passed_over() -> int:
    """How many times a restarted worker has come to a ``pending`` record it has no authority for."""
    return seam.hits().get("no_start_without_frame", 0)


def hold(controller, *runs: str) -> None:
    causes = [HoldCause(run, "launch_ambiguous", {}) for run in runs]
    controller.ledger.transition(lambda view: Decision(hold_writes(view, causes)[0]))


def heard_the_worker(controller) -> None:
    """The restarted worker's hello, its one report of its `pending` records, reached the controller."""
    assert_delivered(correlation=hello_id("node-a", controller.hellos[0]["attempt"]))


async def run_held(node, controller) -> None:  # noqa: F811
    # run-3 is not held: its start, handed out after the others would have been, shows they were not
    hold(controller, "run-1", "run-2")
    async with controller.listening() as url, node.running(url):
        await wait_for_event_async(lambda: starts(node) or None, what="the healthy run's start")
    heard_the_worker(controller)
    assert starts(node) == ["a-3"]


async def controller_stopped(node, controller) -> None:  # noqa: F811
    stop = [StopCause("gen_ahead", {})]
    controller.ledger.transition(lambda view: Decision(stop_writes(view, stop)))
    async with controller.listening() as url, node.running(url):
        await node.backoff()
    heard_the_worker(controller)
    assert [(one.outcome, one.reason) for one in controller.admissions] == [("refused", "stopped")]
    assert starts(node) == []


async def node_withdrawn(node, controller) -> None:  # noqa: F811
    watermarks = node.state / "watermarks"
    watermarks.mkdir()
    (watermarks / "no-record").write_bytes(b"")  # the scan fails: its hello is a header only
    async with controller.listening() as url, node.running(url):
        await node.backoff()
    heard_the_worker(controller)
    assert [(one.outcome, one.reason) for one in controller.admissions] == [("withdrawn", "failed_scan")]
    assert not controller.eligible() and starts(node) == []


async def before_reconciliation(node, controller) -> None:  # noqa: F811
    heard: list[str] = []

    async def take_the_hello(connection) -> None:
        """A controller that has the manifest and has not answered it."""
        await opening.answer(connection)
        heard.append(await connection.recv())
        note(heard[-1])
        await connection.wait_closed()

    async with transport.listen(take_the_hello, "127.0.0.1", 0) as server:
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        async with node.running(url):
            await wait_for_event_async(lambda: heard or None, what="the hello")
            assert_delivered(heard[0], type="hello", name="node-a")
            assert starts(node) == []
        for connection in list(server.connections):
            transport.abort(connection)


@pytest.mark.parametrize(
    "situation",
    [run_held, controller_stopped, node_withdrawn, before_reconciliation],
    ids=lambda situation: situation.__name__,
)
async def test_pending_record_needs_fresh_authority(node, controller, situation) -> None:  # noqa: F811
    """A restarted worker's three ``pending`` records: none is started on its record alone."""
    await node.take_assignments()

    async with node.launching(), asyncio.timeout(wait_bound()):
        await situation(node, controller)

    assert passed_over() >= 2, "the records were never looked at"
    held_back = ["a-1", "a-2"] if situation is run_held else ["a-1", "a-2", "a-3"]
    assert [a for a in held_back if os.path.exists(state_path(node.run_root, a))] == []
    assert {r["assignment"]: r["state"] for r in node.records.assignments()} == {
        f"a-{n}": "pending" for n in (1, 2, 3)
    }


# ---- row 32: what comes late, twice or from a settled epoch ---------------------------------------


@pytest.fixture
def resumable(tmp_path):
    seam.reset_hits()
    one = Resumable(tmp_path)
    one.reads_launcher = True
    yield one
    one.close()


async def superseded_link_frame_of_the_worker(wire: Resumable) -> None:
    await assigned(wire, "run-1")
    wire.engine("run-1", 2, emitted=1)
    await wire.ingest()
    await wire.pump()
    wire.emit("run-1", 1)
    await wire.ingest()
    [late] = wire.take_up()
    await wire.connect()
    wire.take_up()  # the new link's own copy is not delivered
    wire.take_down()
    before = catalogue(wire)
    unequal = {"seq": 1, "content": {"other": True}}  # not what is committed at 1

    # the event it would commit, and one that would hold the run
    for frame in (late, changed(late, events=[unequal])):
        assert wire.give_up(frame)
        assert_delivered(frame)

    assert catalogue(wire) == before and wire.take_down() == [] and wire.linked
    assert delivered(wire, of_this_link(wire, late)) == "applied"  # the link alone made the difference
    assert wire.committed() == [1, 2]


async def superseded_link_frame_of_the_controller(wire: Resumable) -> None:
    await assigned(wire, "run-1")
    wire.bind_command("c-1")
    [late] = wire.take_down()
    await wire.connect()
    welcome, *rest = wire.take_down()
    await wire.give_down(welcome)
    records = wire.records.assignments()

    await wire.give_down(late)

    assert_delivered(late)
    assert wire.records.command("c-1") is None and wire.records.assignments() == records
    assert wire.take_up() == []
    for message in rest:
        await wire.give_down(message)
    assert wire.records.command("c-1") is not None  # as the current link's it is handled


async def older_attempts_hello(wire: Resumable) -> None:
    await assigned(wire, "run-1")
    old = decoded(await wire.hello())
    await wire.connect()
    live_link, before = wire.controller.links["inst-a"], catalogue(wire)
    attempts = wire.rows("SELECT * FROM connection_attempts")

    def late(**changes) -> str:
        """The old dial's hello, naming a generation the catalogue never reached."""
        fields = {**old, "generation": 10**6, **changes}
        fields["digest"] = manifests.manifest_digest(fields)
        return codec.canonical_dumps(fields).decode()

    old_dial = late()
    admission, link = links.accept_hello(wire.controller, wire.ledger, old_dial, Connection())

    assert_delivered(old_dial)
    assert (admission.outcome, link) == ("dropped", None)
    assert wire.controller.links["inst-a"] is live_link and catalogue(wire) == before
    assert wire.rows("SELECT * FROM connection_attempts") == attempts
    # the attempt alone made the difference
    next_dial = late(attempt=wire.attempt + 1)
    admission, _ = links.accept_hello(wire.controller, wire.ledger, next_dial, Connection())
    assert_delivered(next_dial)
    assert admission.outcome == "stopped"


async def exact_duplicate_of_an_applied_frame(wire: Resumable) -> None:
    await assigned(wire, "run-1")
    wire.engine("run-1", 1)
    await wire.ingest()
    [sent] = wire.take_up()
    assert wire.give_up(sent)
    [ack] = of_type(wire.take_down(), "link_ack")
    before = catalogue(wire)

    assert wire.give_up(sent)

    assert_delivered(sent, times=2)
    assert of_type(wire.take_down(), "link_ack") == [ack] and catalogue(wire) == before and wire.linked


async def history_of_a_settled_epoch(wire: Resumable, *, resumed: bool) -> tuple[History, str]:
    """run-1's first epoch has two events, a `failed` verdict and `c-1` answered, the run resumed or
    not: its frames and the `result` frame, all delivered once."""
    if resumed:
        history = await resumed_history(wire)
        return history, await answer_first(wire, history)
    await assigned(wire, "run-1")
    wire.engine("run-1", 2, outcome="failed")
    await wire.ingest()
    events = [message for message in wire.up if decoded(message)["type"] == "events"]
    await wire.pump()
    commands.request(wire.controller, wire.ledger, "c-1", "run-1", "note", "{}", principal=audit.LOCAL)
    [command] = wire.take_down()
    wire.end("run-1")
    await wire.ingest()
    [finished] = [message for message in wire.up if decoded(message)["type"] == "finished"]
    await wire.pump()
    await wire.give_down(command)
    [result] = [message for message in wire.up if decoded(message)["type"] == "result"]
    await wire.pump()
    assert wire.rows("SELECT outcome FROM verdicts") == [("failed",)]
    return History(events, finished, command, ""), result


# the frame of the settled epoch: as it was, then unequal to what is committed
SETTLED = {
    "event": ("the_first_event", "an_event_of_other_content"),
    "tuple": ("the_tuple", "a_tuple_of_another_outcome"),
    "result": ("the_result", "another_answer"),
}


def settled_frame(kind: str, *, resumed: bool, equal: bool):
    async def case(wire: Resumable) -> None:
        history, result = await history_of_a_settled_epoch(wire, resumed=resumed)
        before = catalogue(wire)
        same, other = SETTLED[kind]
        build = EQUAL[same] if equal else DIFFERS[other].frame

        frame = of_this_link(wire, build(history, result))
        disposition = delivered(wire, frame)

        assert_delivered(frame)
        if equal:
            assert disposition == "applied" and catalogue(wire) == before
            return
        assert disposition == "refused" and wire.rows(HOLDS) == [("run-1", DIFFERS[other].cause)]
        assert {name: rows for name, rows in catalogue(wire)[1].items() if name != "holds"} == {
            name: rows for name, rows in before[1].items() if name != "holds"
        }

    return case


def older_epochs_command(kind: str, answer: str):
    async def case(wire: Resumable) -> None:
        history = await resumed_history(wire, kind)
        before = catalogue(wire)[1]

        result = await answer_first(wire, history)

        assert_delivered(history.command)
        assert (decoded(result)["answer"], decoded(result)["epoch"]) == (answer, 1)
        assert wire.records.command("c-1")["reply"]["answer"] == answer  # durable
        assert answer_of(wire) == (1, answer) and wire.rows(HOLDS) == []
        after = catalogue(wire)[1]
        for name in ("events", "event_cursors", "completion_pending", "verdicts"):
            assert after[name] == before[name]
        nothing_applied(wire)

    return case


async def older_epochs_assignment(wire: Resumable) -> None:
    history = await resumed_history(wire)
    await answer_first(wire, history)
    [(first,)] = wire.rows("SELECT assignment_id FROM assignments WHERE epoch = 1")
    number = decoded(history.resumed)["number"] + 1
    frame = changed(history.resumed, type="resend", epoch=1, assignment=first, number=number)
    before, records = catalogue(wire), wire.records.assignments()

    [refusal] = await asyncio.gather(wire.give_down(frame), return_exceptions=True)

    assert_delivered(frame)
    assert isinstance(refusal, Unacceptable) and "older epoch" in str(refusal)
    assert wire.records.assignments() == records and catalogue(wire) == before
    assert of_type(wire.up, "accepted") == []
    nothing_applied(wire)


ROW_32 = {
    "superseded_link_frame_of_the_worker": superseded_link_frame_of_the_worker,
    "superseded_link_frame_of_the_controller": superseded_link_frame_of_the_controller,
    "older_attempts_hello": older_attempts_hello,
    "exact_duplicate_of_an_applied_frame": exact_duplicate_of_an_applied_frame,
    **{
        f"{'equal' if equal else 'unequal'}_{kind}_of_a_{'resumed' if resumed else 'settled'}_epoch": settled_frame(
            kind, resumed=resumed, equal=equal
        )
        for kind in SETTLED
        for resumed in (False, True)
        for equal in (True, False)
    },
    "older_epochs_command": older_epochs_command("note", "engine_gone"),
    "older_epochs_abort": older_epochs_command(commands.ABORT, "already_exited"),
    "older_epochs_assignment": older_epochs_assignment,
}


@pytest.mark.parametrize("name", ROW_32)
async def test_stale_and_historical_frames(resumable, name: str) -> None:
    await ROW_32[name](resumable)


# ---- row 34: a report with no authority -----------------------------------------------------------

# the genuine installation's manifest, its three engines running
HEALTHY = [manifests.assignment_entry(n) for n in (1, 2, 3)]
# what a run is: nothing of it moves for a report with no authority
RUN_TABLES = (
    "jobs", "queue", "runs", "assignments", "events", "event_cursors", "advertised_seqs",
    "completion_pending", "verdicts",
    "command_bindings", "holds", "stop",
)
# hellos that would hold all three runs if their empty manifest were applied
WITHDRAWN_HELLOS = {
    "failed_scan": ({"scan": "failed"}, "failed_scan"),
    "bad_digest": ({"digest": "0" * 64}, "bad_digest"),
    "launcher_mismatch": ({"scan": "launcher_mismatch"}, "launcher_mismatch"),
}


def run_state(controller) -> list:
    return controller.ledger.read(
        lambda view: [view.rows(f"SELECT * FROM {name} ORDER BY rowid") for name in RUN_TABLES]
    )


async def received(connection) -> frames.Frame:
    return frames.decode_frame(await transport.recv_text(connection), sender=frames.CONTROLLER)


async def closed_with(connection) -> str:
    """The reason the connection is closed with, past what it was still to receive."""
    try:
        while True:
            await connection.recv()
    except ConnectionClosed as closed:
        return "" if closed.rcvd is None else closed.rcvd.reason


async def welcomed(connection, controller, *, attempt: int) -> frames.Frame:
    await opening.say_hello(connection, manifests.hello(HEALTHY, attempt=attempt))
    welcome = await received(connection)
    assert (welcome.type, welcome.attempt) == ("welcome", attempt)
    await controller.welcomed()
    # the seeded bindings are unanswered, so each welcome delivers them
    delivered = [await received(connection) for _ in ("c-1", "c-2")]
    assert [(frame.type, frame["command"]) for frame in delivered] == [("command", "c-1"), ("command", "c-2")]
    return welcome


async def withdrawn_hello(controller, url: str, link, welcome: frames.Frame, name: str) -> str:
    """A newer hello supersedes the live link, its attempt counts, and its own link ends."""
    fields, reason = WITHDRAWN_HELLOS[name]
    async with transport.dial(url) as newer:
        sent = manifests.hello(attempt=2, **fields)
        await opening.say_hello(newer, sent)
        closed = await closed_with(newer)
    assert_delivered(sent)
    assert closed == ""  # cut: no welcome and no refusal reason
    last = controller.admissions[-1]
    assert (last.outcome, last.reason, last.welcome) == ("withdrawn", reason, None)
    return sent


async def unequal_frame(controller, url: str, link, welcome: frames.Frame, name: str) -> str:
    """Other bytes under an applied number: they would commit an event, and they end the link."""
    of_run_1 = {"run": "run-1", "epoch": 1, "assignment": "a-1", "number": 1}
    header = {"link": welcome.link, "attempt": welcome.attempt}
    await transport.send_text(link, frames.encode_frame("accepted", **header, **of_run_1).decode())
    ack = await received(link)
    assert (ack.type, ack["dispositions"]) == ("link_ack", [{"number": 1, "disposition": "applied"}])
    events = [{"seq": 1, "content": {}}]
    sent = frames.encode_frame("events", **header, **of_run_1, events=events).decode()
    await transport.send_text(link, sent)
    return sent


@pytest.mark.parametrize("name", [*WITHDRAWN_HELLOS, "unequal_frame"])
async def test_non_authoritative_report_withdraws_eligibility(controller, tmp_path, name: str) -> None:
    report = unequal_frame if name == "unequal_frame" else withdrawn_hello
    admin = admin_server.Admin(controller.controller, controller.ledger, catalogue=str(tmp_path / "catalogue.db"))
    async with controller.listening() as url, asyncio.timeout(wait_bound()):
        async with transport.dial(url) as link:
            welcome = await welcomed(link, controller, attempt=1)
            before = run_state(controller)

            sent = await report(controller, url, link, welcome, name)

            closed = await closed_with(link)
            assert_delivered(sent)
            assert closed == ""
            await wait_for_event_async(lambda: not controller.controller.links or None, what="no link")
        assert not controller.eligible() and run_state(controller) == before
        attempts = controller.ledger.read(lambda view: view.rows("SELECT * FROM connection_attempts"))
        assert attempts == [("inst-a", 1 if name == "unequal_frame" else 2)]

        # until an accepted hello the node takes no work
        job = {"verb": "submit", "run": "run-9", "payload": {"events": 1}, "node": "node-a"}
        request = socket_line.line(job)
        reply = await admin.handle(request)
        assert_delivered(request)
        assert reply["ok"], reply
        queued = "SELECT run_id FROM jobs JOIN queue USING (job_id)"
        assert controller.ledger.read(lambda view: view.rows(queued)) == [("run-9",)]

        async with transport.dial(url) as link:
            await welcomed(link, controller, attempt=3)
            assignment = await received(link)
            assert (assignment.type, assignment["run"]) == ("assignment", "run-9")


# ---- row 33: a hello P.7 step 1 refuses -----------------------------------------------------------

# Each hello would also be refused or dropped by every later check of step 1 that it could reach, and
# would stop the controller or hold the runs if it were applied: its first failing check is reported.
# name -> (the hello's arguments, the reason it is closed with, the disconnects it adds)
UNBOUND = {"catalogue": None, "generation": None}
AT_CONNECT = ("identity_mismatch", "node_unknown")  # what the opening refuses before any `hello`
IMPOSTORS = {
    "other_identity": (
        {"identity": "inst-z", "attempt": 9, "catalogue": "cat-other"}, "identity_mismatch", []
    ),
    "other_identity_at_a_low_attempt": (
        {"identity": "inst-z", "attempt": 1, "catalogue": "cat-other"}, "identity_mismatch", []
    ),
    "other_identity_unbound_with_entries": (
        {"identity": "inst-z", "attempt": 1, "entries": HEALTHY, **UNBOUND}, "identity_mismatch", []
    ),
    "unregistered_name": (
        {"name": "node-z", "identity": "inst-z", "attempt": 1, "entries": HEALTHY, **UNBOUND},
        "node_unknown",
        [("node-z", "closed")],
    ),
    "unbound_with_entries": ({"attempt": 9, "entries": HEALTHY, **UNBOUND}, "unbound_manifest", []),
    "unbound_with_entries_at_a_low_attempt": (  # its attempt is judged first: dropped, not refused
        {"attempt": 1, "entries": HEALTHY, **UNBOUND}, "dropped", []
    ),
}


@pytest.mark.parametrize("name", IMPOSTORS)
async def test_refuse_impostor_hello(controller, name: str) -> None:
    fields, reason, added = IMPOSTORS[name]
    disconnects = "SELECT node, cause FROM node_disconnects"

    def kept() -> list:
        return run_state(controller) + controller.ledger.read(
            lambda view: [view.rows("SELECT * FROM nodes"), view.rows("SELECT * FROM connection_attempts")]
        )

    async with controller.listening() as url, asyncio.timeout(wait_bound()), transport.dial(url) as link:
        welcome = await welcomed(link, controller, attempt=5)
        live_link = controller.controller.links["inst-a"]
        before = kept()

        async with transport.dial(url) as other:
            sent = manifests.hello(**fields)
            await opening.say_hello(other, sent)
            closed = await closed_with(other)

        if reason in AT_CONNECT:  # refused at its `connect`; the admission's own check judges it too
            last = manifest_transition.apply_hello(controller.ledger, sent)
        else:
            last = controller.admissions[-1]

        assert_delivered(sent)
        assert closed == reason
        if reason in AT_CONNECT:
            announced = codec.decode(sent)
            assert controller.connects[-1] == (announced["name"], announced["identity"], reason)
        outcome = ("dropped", "") if reason == "dropped" else ("refused", reason)
        assert (last.outcome, last.reason, last.supersedes) == (*outcome, False)
        assert kept() == before
        assert controller.ledger.read(lambda view: view.rows(disconnects)) == added
        assert controller.controller.links == {"inst-a": live_link} and controller.eligible()
        # and the live link still carries its frames
        of_run_1 = {"run": "run-1", "epoch": 1, "assignment": "a-1", "number": 1}
        accepted = frames.encode_frame("accepted", link=welcome.link, attempt=welcome.attempt, **of_run_1)
        await transport.send_text(link, accepted.decode())
        ack = await received(link)
        assert (ack.type, ack["dispositions"]) == ("link_ack", [{"number": 1, "disposition": "applied"}])


# ---- row 35: silence is no verdict ----------------------------------------------------------------

# a month of the controller's clock: no deadline of the package is near it
LONG_OUTAGE = 30 * 24 * 3600


@pytest.fixture
def wire(tmp_path):
    seam.reset_hits()
    one = Wire(tmp_path)
    one.reads_launcher = True
    yield one
    one.close()


async def test_long_outage_never_authorizes_replacement(wire) -> None:
    await assigned(wire, "run-1")
    wire.engine("run-1", 2, emitted=1)
    await wire.ingest()
    await wire.pump()
    delivery.end_link(
        wire.controller, wire.ledger, "inst-a", wire.controller.links["inst-a"].link, "heartbeat_timeout"
    )
    wire.controller.clock.advance(LONG_OUTAGE)
    restart_controller(wire)
    wire.controller.clock.advance(LONG_OUTAGE)
    admin = admin_server.Admin(
        wire.controller, wire.ledger, catalogue=str(wire.run_root.parent / "catalogue.db")
    )
    before = run_state(wire)

    request = socket_line.line({"verb": "resume", "run": "run-1"})
    reply = await admin.handle(request)

    assert_delivered(request)
    assert reply == {"ok": False, "status": 409, "reason": "not_settled"}
    assert run_state(wire) == before
    assert seam.hits()["resume_needs_verdict"] > 0

    # the worker returns, and the run it kept running goes on to its own verdict
    wire.emit("run-1", 1)
    await wire.connect()
    await wire.pump()
    wire.end("run-1")
    await wire.ingest()
    await wire.pump()

    assert wire.committed() == [1, 2]
    assert wire.rows("SELECT epoch, outcome FROM verdicts") == [(1, "succeeded")]
    assert wire.rows("SELECT epoch, node FROM assignments") == [(1, "node-a")]
    assert wire.rows("SELECT * FROM holds") == [] and wire.rows("SELECT * FROM stop") == []


# ---- row 36: the first matching class wins --------------------------------------------------------

# Each case delivers, to the real controller's classification with its real judges, a frame that is
# of two adjacent classes, and shows it to be of the later one too with the earlier's condition gone.
# run-1's engine has emitted three events and exited, and none of its frames is delivered.


def classified(wire: Wire, message: str | bytes, *, times: int = 1) -> str:
    """What the controller takes `message` for, which arrives for the `times`-th time."""
    kind = assignments.receive_frame(wire.controller, wire.ledger, "node-a", "inst-a", message).kind
    assert_delivered(message, times=times)
    return kind


def superseded(frame: str) -> str:
    return changed(frame, link=decoded(frame)["link"] + 1)


def unreadable(frame: str, **fields) -> str:
    """A frame the codec refuses, its envelope untouched: a field its type does not have."""
    return changed(frame, unknown=1, **fields)


def stop_rows(wire: Wire) -> list:
    return wire.rows("SELECT cause FROM stop")


def stand_the_stop(wire: Wire) -> None:
    wire.controlling.stop()
    [_] = stop_rows(wire)


async def framing_and_stale(wire: Wire, events: list[str], finished: str) -> None:
    late = superseded(events[0])
    assert classified(wire, late.encode()) == "framing"  # not a text frame
    assert classified(wire, late) == "stale"


async def stale_and_stop(wire: Wire, events: list[str], finished: str) -> None:
    stand_the_stop(wire)
    further = changed(events[0], epoch=2)  # proves a further stop cause
    assert classified(wire, superseded(further)) == "stale"
    assert stop_rows(wire) == [("gen_ahead",)]  # its contents unread
    assert classified(wire, further) == "stop"
    assert stop_rows(wire) == [("gen_ahead,unknown_assignment",)]


async def stop_and_codec(wire: Wire, events: list[str], finished: str) -> None:
    assert classified(wire, unreadable(events[0])) == "codec"
    stand_the_stop(wire)
    again = unreadable(events[0])
    frame = assignments.receive_frame(wire.controller, wire.ledger, "node-a", "inst-a", again)
    assert_delivered(again, times=2)
    assert (frame.kind, frame.ends_link) == ("stop", False)


async def codec_and_stop_evidence(wire: Wire, events: list[str], finished: str) -> None:
    assert classified(wire, unreadable(events[0], epoch=2)) == "codec"
    assert stop_rows(wire) == []
    assert classified(wire, changed(events[0], epoch=2)) == "stop_evidence"
    assert stop_rows(wire) == [("unknown_assignment",)]


async def stop_evidence_and_contradiction(wire: Wire, events: list[str], finished: str) -> None:
    fields = decoded(finished)
    disagreeing = changed(finished, launcher={**fields["launcher"], "outcome": "failed"})
    both = changed(disagreeing, tuple={**fields["tuple"], "epoch": 2})  # an epoch never issued
    assert classified(wire, both) == "stop_evidence"
    assert stop_rows(wire) == [("unknown_assignment",)] and wire.rows(HOLDS) == []
    with seam.disabled("stop_admission"):  # without the stop's say the rest is a contradiction
        assert classified(wire, disagreeing) == "contradiction"
    assert wire.rows(HOLDS) == [("run-1", "completion_unproven")]


async def contradiction_and_duplicate(wire: Wire, events: list[str], finished: str) -> None:
    for frame in (*events, finished):
        assert wire.give_up(frame)
    assert classified(wire, finished, times=2) == "duplicate" and wire.rows(HOLDS) == []
    disagreeing = {**decoded(finished)["launcher"], "outcome": "failed"}
    assert classified(wire, changed(finished, launcher=disagreeing)) == "contradiction"
    assert wire.rows(HOLDS) == [("run-1", "completion_unproven")]


async def duplicate_and_held(wire: Wire, events: list[str], finished: str) -> None:
    assert wire.give_up(events[0])
    wire.controlling.hold("run-1")
    assert classified(wire, events[0], times=2) == "duplicate"
    assert classified(wire, events[1]) == "held" and wire.committed() == [1]


async def held_and_ordinary(wire: Wire, events: list[str], finished: str) -> None:
    wire.controlling.hold("run-1")
    assert classified(wire, events[0]) == "held" and wire.committed() == []
    with seam.disabled("hold_admission"):  # without the hold's say it is an ordinary frame
        assert classified(wire, events[0], times=2) == "ordinary"
    assert wire.committed() == [1]


ADJACENT = {
    ("framing", "stale"): framing_and_stale,
    ("stale", "stop"): stale_and_stop,
    ("stop", "codec"): stop_and_codec,
    ("codec", "stop_evidence"): codec_and_stop_evidence,
    ("stop_evidence", "contradiction"): stop_evidence_and_contradiction,
    ("contradiction", "duplicate"): contradiction_and_duplicate,
    ("duplicate", "held"): duplicate_and_held,
    ("held", "ordinary"): held_and_ordinary,
}


@pytest.mark.parametrize("pair", ADJACENT, ids="-".join)
async def test_classification_order(wire, pair: tuple[str, str]) -> None:
    assert list(ADJACENT) == list(itertools.pairwise(CLASSES))
    events, finished = await completed(wire)

    await ADJACENT[pair](wire, events, finished)
