"""D.3's stop rows: each stop raised by its evidence, through the real worker, with what it leaves
unchanged.

Rows 11, 12 and 15: a generation above the catalogue's, an assignment it never made so, and another
catalogue's id. A frame altered on its way to the worker leaves the real worker holding what this
catalogue never gave it, and its next hello reports that.

Row 14: a command binding the catalogue lacks or has differently. The controller's `command` frame is
altered on its way to the worker, which logs what it was given, or the worker's `result` on its way
back.

Row 13: a watermark beyond what is committed. The worker can bound a position only by what it
produced, so an event ack altered to a position it produced and the controller never committed moves
its watermark there, and its next hello stops the catalogue.

Row 16: each of those stops stands. A second node, linked with work of its own before the stop, shows
what the stop takes from it (P.13).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist import admin
from ralphd.dist.controller import admin_server, links
from ralphd.dist.protocol import codec, equality, manifest, seam
from ralphd.dist.protocol.causes import STOP_CAUSES
from ralphd.dist.worker.records import WorkerRecords
from ralphd.testing.distfake.arrivals import assert_delivered, times_arrived
from tests.component.distributed.test_dist_completion import restart_controller
from tests.component.distributed.test_dist_links import (
    Answering,
    Connection,
    Wire,
    changed,
    decoded,
    emitted,
    of_type,
    wire,
)
from tests.component.distributed.test_dist_refusal_matrix_fixtures import deliveries  # noqa: F401  (autouse)
from tests.component.distributed.test_dist_refusal_matrix_holds import asked

pytestmark = pytest.mark.component

__all__ = ["wire"]  # the fixture, imported

CATALOGUE = (
    "SELECT * FROM jobs ORDER BY job_id",
    "SELECT * FROM assignments ORDER BY assignment_id",
    "SELECT * FROM events ORDER BY run_id, epoch, seq",
    "SELECT * FROM event_cursors ORDER BY run_id, epoch",
    "SELECT * FROM holds",
    "SELECT * FROM command_bindings ORDER BY command_id",
)


def catalogue(wire: Wire) -> list:
    return [wire.rows(sql) for sql in CATALOGUE]


async def dial(wire: Wire, hello: str | None = None) -> tuple[str, Connection]:
    """The worker's `hello`, or its next one, shown to be delivered: what became of it, and its
    connection."""
    connection = Connection()
    hello = await wire.hello() if hello is None else hello
    before = times_arrived(hello)
    admission, link = links.accept_hello(wire.controller, wire.ledger, hello, connection)
    if link is not None:
        await links.admit(wire.controller, wire.ledger, admission, link, connection)
    assert_delivered(hello, times=before + 1)
    return admission.reason or admission.outcome, connection


async def stops(wire: Wire, hello: str, cause: str) -> dict:
    """Deliver `hello`: it commits the stop with `cause` alone, before any welcome and with nothing
    else changed, and the next hello is refused. The stop's evidence of `cause`."""
    assert wire.rows("SELECT * FROM stop") == []
    before = catalogue(wire)

    _, connection = await dial(wire, hello)

    [(causes, evidence)] = wire.rows("SELECT cause, evidence FROM stop")
    assert causes == cause
    assert connection.sent == [] and not wire.linked  # no welcome
    assert catalogue(wire) == before

    refused, connection = await dial(wire)

    assert refused == "stopped" and connection.sent == [] and not wire.linked
    assert catalogue(wire) == before
    return codec.decode(evidence)[cause]


async def given(wire: Wire, altered: dict[str, dict]) -> dict[str, dict]:
    """A link whose frames reach the worker with the fields `altered` names for their type changed,
    and whatever the worker sends back is lost. The frames as the worker was given them."""
    await wire.connect()
    frames = {}
    for message in wire.take_down():
        message = changed(message, **altered.get(decoded(message)["type"], {}))
        await wire.give_down(message)
        frames[decoded(message)["type"]] = decoded(message)
    wire.take_up()
    return frames


async def test_stop_on_generation_ahead(wire) -> None:
    await wire.submit("run-1")
    ahead = wire.ledger.read(lambda view: view.generation) + 1000
    await given(wire, {"welcome": {"generation": ahead}})
    hello = await wire.hello()
    report = decoded(hello)
    assert report["generation"] == ahead > wire.ledger.read(lambda view: view.generation)
    assert [entry["entry"] for entry in report["entries"]] == ["assignment"]  # ordinary, not applied

    recorded = await stops(wire, hello, "gen_ahead")

    assert recorded["generation"] == ahead > recorded["committed"]
    assert wire.rows("SELECT delivery FROM assignments") == [("sent",)]


OTHER_PAYLOAD = '{"events":9}'  # a payload no client submitted

# what of the `assignment` frame is altered on its way down, and the field of the worker's entry
# that then differs from the catalogue's assignment
UNKNOWN_ASSIGNMENTS = {
    "unknown": ({"assignment": "as-9"}, "assignment"),
    "different": (
        {"payload": OTHER_PAYLOAD, "sha256": manifest.record_digest(OTHER_PAYLOAD.encode(), "")},
        "sha256",
    ),
    "future_epoch": ({"epoch": 2}, "epoch"),
}


def differences(wire: Wire, entry: dict) -> list[str]:
    """The names under which the worker's entry and the catalogue's one assignment differ."""
    [row] = wire.rows(
        "SELECT assignment_id, run_id, job_id, epoch, node, installation, catalogue_id, issue_generation,"
        " payload_sha256 FROM assignments"
    )
    held = dict(zip(equality.ASSIGNMENT_FIELDS, row, strict=True))
    return [name for name in equality.ASSIGNMENT_FIELDS if entry[name] != held[name]]


@pytest.mark.parametrize("name", UNKNOWN_ASSIGNMENTS)
async def test_stop_on_unknown_assignment(wire, name: str) -> None:
    altered, field = UNKNOWN_ASSIGNMENTS[name]
    await wire.submit("run-1")
    with seam.disabled("worker_refuses_live_predecessor"):  # a worker that records a resume it cannot check
        await given(wire, {"assignment": altered})
    hello = await wire.hello()
    [entry] = decoded(hello)["entries"]
    assert entry[field] == altered[field]
    assert differences(wire, entry) == [field]

    recorded = await stops(wire, hello, "unknown_assignment")

    assert [recorded[one] for one in ("assignment", "run", "epoch")] == [
        entry[one] for one in ("assignment", "run", "epoch")
    ]


async def test_stop_on_catalogue_mismatch(wire) -> None:
    await wire.submit("run-1")
    other = {"catalogue": "cat-other"}
    await given(wire, {"welcome": other, "assignment": other})
    assert wire.records.binding()["catalogue"] == "cat-other"
    hello = await wire.hello()
    report = decoded(hello)
    assert (report["catalogue"], report["name"], report["identity"]) == ("cat-other", "node-a", "inst-a")
    [entry] = report["entries"]
    assert differences(wire, entry) == ["catalogue"]

    recorded = await stops(wire, hello, "catalogue_mismatch")

    assert recorded["catalogue"] == "cat-other"


@pytest.fixture
def answering(tmp_path):
    one = Answering(tmp_path)
    yield one
    one.close()


OTHER = '{"n":1}'  # arguments no client gave


async def take(wire: Wire, frame: str) -> None:
    """The worker takes a command frame, and what it answers is lost."""
    await wire.give_down(frame)
    wire.take_up()


async def unbound_id(wire: Wire, frame: str) -> None:
    await take(wire, changed(frame, command="c-9"))


async def other_arguments(wire: Wire, frame: str) -> None:
    await take(wire, changed(frame, arguments=OTHER))


def lose_record(wire: Wire) -> None:
    [record] = Path(wire.records.state_dir, "assignments").glob("*.json")
    record.unlink()
    wire.records = WorkerRecords(wire.records.state_dir)


async def orphan_of_an_unbound_id(wire: Wire, frame: str) -> None:
    await unbound_id(wire, frame)
    lose_record(wire)


async def orphan_with_other_arguments(wire: Wire, frame: str) -> None:
    await other_arguments(wire, frame)
    lose_record(wire)


async def refused_delivery(wire: Wire, frame: str) -> None:
    """The log holds the binding as committed, and the next frame of the link carries another: only
    the worker's logged refusal says so."""
    await take(wire, frame)
    await take(wire, changed(frame, number=decoded(frame)["number"] + 1, arguments=OTHER))


UNKNOWN_BINDINGS = {
    "unbound_id": (unbound_id, "assignment", "c-9"),
    "other_arguments": (other_arguments, "assignment", "c-1"),
    "orphan_of_an_unbound_id": (orphan_of_an_unbound_id, "orphan_command", "c-9"),
    "orphan_with_other_arguments": (orphan_with_other_arguments, "orphan_command", "c-1"),
    "refused_delivery": (refused_delivery, "assignment", "c-1"),
}


@pytest.mark.parametrize("name", UNKNOWN_BINDINGS)
async def test_stop_on_unknown_command_binding(answering, name: str) -> None:
    leave, kind, command = UNKNOWN_BINDINGS[name]
    [frame] = await answering.told(("c-1", "run-1"))
    await leave(answering, frame)
    hello = await answering.hello()
    report = decoded(hello)
    assert [entry["entry"] for entry in report["entries"]] == [kind]
    refusals = [one for one in report["evidence"] if one["kind"] == manifest.BINDING_REFUSAL_KIND]
    assert len(refusals) == (name == "refused_delivery")
    before = catalogue(answering)

    _, connection = await dial(answering, hello)

    [(cause, evidence)] = answering.rows("SELECT cause, evidence FROM stop")
    assert cause == "unknown_binding"
    recorded = codec.decode(evidence)["unknown_binding"]
    assert recorded.get("command", recorded.get("body", {}).get("command")) == command
    assert connection.sent == [] and not answering.linked  # no welcome
    assert catalogue(answering) == before

    refused, connection = await dial(answering)

    assert refused == "stopped" and connection.sent == []
    assert catalogue(answering) == before


@pytest.mark.parametrize(
    "changes", [{"command": "c-9"}, {"run": "run-2"}], ids=["unbound_id", "another_run"]
)
async def test_stop_on_unknown_command_binding_of_a_result(answering, changes: dict) -> None:
    """A `result` on the live link stops the catalogue as it arrives, and is no answer."""
    [frame] = await answering.told(("c-1", "run-1"))
    await answering.give_down(frame)
    [result] = [message for message in answering.take_up() if decoded(message)["type"] == "result"]
    before = catalogue(answering)

    sent = changed(result, **changes)
    assert answering.give_up(sent)

    assert_delivered(sent)
    [ack] = of_type(answering.take_down(), "link_ack")
    assert [done["disposition"] for done in ack["dispositions"]] == ["refused"]
    assert answering.rows("SELECT cause FROM stop") == [("unknown_binding",)]
    assert catalogue(answering) == before
    refused, connection = await dial(answering)
    assert refused == "stopped" and connection.sent == []


async def test_stop_on_watermark_ahead(wire) -> None:
    await emitted(wire)
    first = wire.take_up()[0]
    assert wire.give_up(first)  # events 2 and 3 never arrive: only 1 is committed
    ack = next(one for one in wire.take_down() if decoded(one)["type"] == "event_ack")
    await wire.give_down(changed(ack, position=3))
    assert wire.watermark() == 3
    before = catalogue(wire)

    hello = await wire.hello()
    _, connection = await dial(wire, hello)

    [(cause, evidence)] = wire.rows("SELECT cause, evidence FROM stop")
    assert cause == "watermark_ahead"
    recorded = codec.decode(evidence)["watermark_ahead"]
    assert (recorded["run"], recorded["epoch"], recorded["position"], recorded["committed"]) == ("run-1", 1, 3, 1)
    assert connection.sent == [] and not wire.linked  # no welcome
    assert catalogue(wire) == before

    refused, connection = await dial(wire)

    assert refused == "stopped" and connection.sent == [] and not wire.linked
    assert catalogue(wire) == before


# ---- row 16: the stop stands -----------------------------------------------------------------------


async def generation_ahead(wire: Wire) -> str:
    await wire.submit("run-1")
    ahead = wire.ledger.read(lambda view: view.generation) + 1000
    await given(wire, {"welcome": {"generation": ahead}})
    return await wire.hello()


async def unknown_assignment(wire: Wire) -> str:
    await wire.submit("run-1")
    await given(wire, {"assignment": UNKNOWN_ASSIGNMENTS["unknown"][0]})
    return await wire.hello()


async def watermark_ahead(wire: Wire) -> str:
    await emitted(wire)
    assert wire.give_up(wire.take_up()[0])  # events 2 and 3 never arrive
    ack = next(one for one in wire.take_down() if decoded(one)["type"] == "event_ack")
    await wire.give_down(changed(ack, position=3))
    return await wire.hello()


async def unknown_binding(wire: Answering) -> str:
    [frame] = await wire.told(("c-1", "run-1"))
    await unbound_id(wire, frame)
    return await wire.hello()


async def catalogue_mismatch(wire: Wire) -> str:
    await wire.submit("run-1")
    other = {"catalogue": "cat-other"}
    await given(wire, {"welcome": other, "assignment": other})
    return await wire.hello()


# rows 11-15: the stop's cause, and what leaves node-a's worker with the hello that raises it
ROWS = {
    "gen_ahead": generation_ahead,
    "unknown_assignment": unknown_assignment,
    "watermark_ahead": watermark_ahead,
    "unknown_binding": unknown_binding,
    "catalogue_mismatch": catalogue_mismatch,
}

# every admin verb, as one that changes the catalogue or one that reads it. Without the stop `resume`,
# `command` and `abort` would each find a run to act on
MUTATING = (
    {"verb": "register", "node": "node-c", "identity": "inst-c"},
    {"verb": "submit", "run": "run-new", "payload": {}},
    {"verb": "resume", "run": "run-failed"},
    {"verb": "command", "id": "c-new", "run": "run-live", "kind": "note", "arguments": {}},
    {"verb": "abort", "id": "c-abort", "run": "run-live"},
)
READING = (
    {"verb": "runs"},
    {"verb": "jobs"},
    {"verb": "assignments"},
    {"verb": "events", "run": "run-failed"},
    {"verb": "commands", "run": "run-live"},
    {"verb": "nodes"},
    {"verb": "catalogue"},
    {"verb": "backup"},
)
STOPPED = {"ok": False, "status": 503, "reason": "stopped"}


async def working(wire: Wire) -> None:
    """node-b beside node-a: `run-failed` settled `failed`, and `run-live` running, its three events
    sent and not delivered."""
    wire.reads_launcher = True
    for run in ("run-failed", "run-live"):
        await wire.controlling.submit(run, "node-b")
    await wire.connect()
    await wire.pump()
    wire.engine("run-failed", 1, outcome="failed")
    await wire.ingest()
    await wire.pump()
    wire.end("run-failed")
    await wire.ingest()
    await wire.pump()
    assert wire.rows("SELECT run_id, outcome FROM verdicts") == [("run-failed", "failed")]
    wire.engine("run-live", 3)
    await wire.ingest()
    assert [decoded(message)["type"] for message in wire.up] == ["events"] * 3


async def stands(wire: Answering, other: Wire, cause: str, backup: Path) -> None:
    """Both nodes' hellos refused, every mutating verb refused and every reading one answered, with
    nothing of the catalogue changed but the audit log, the request binding of the backup the stop lets
    through and the generation."""

    def everything() -> tuple:
        return wire.ledger.read(lambda view: view.generation), catalogue(wire), wire.rows("SELECT * FROM queue")

    def links_held() -> dict:
        return {installation: link.link for installation, link in wire.controller.links.items()}

    before, linked = everything(), links_held()
    for node in (wire, other):
        refused, connection = await dial(node)
        assert refused == "stopped" and connection.sent == []
    assert links_held() == linked  # neither hello became its node's link
    for request in MUTATING:
        assert await asked(wire, **request) == STOPPED, request["verb"]
    for request in READING:
        if request["verb"] == "backup":
            request = {**request, "path": str(backup)}
        reply = await asked(wire, **request)
        assert reply["ok"], (request["verb"], reply)
        if request["verb"] == "catalogue":
            assert reply["stop"]["causes"] == [cause]
    # a row and a generation for each refused write, and two for the backup
    generation, tables, queue = before
    assert everything() == (generation + len(MUTATING) + 2, tables, queue) and backup.exists()
    written = wire.rows("SELECT outcome, reason FROM audit_log ORDER BY number")[-len(MUTATING) - 2 :]
    assert written == [("refused", "stopped")] * len(MUTATING) + [("started", None), ("succeeded", None)]


def test_every_stop_cause_and_admin_verb_is_covered() -> None:
    assert tuple(ROWS) == STOP_CAUSES
    assert sorted(request["verb"] for request in (*MUTATING, *READING)) == sorted(admin.ADMIN_VERBS)


@pytest.mark.parametrize("cause", ROWS)
async def test_stop_is_terminal(answering, tmp_path, cause: str) -> None:
    hello = await ROWS[cause](answering)
    other = Wire(tmp_path / "node-b", node="node-b", identity="inst-b", controlling=answering.controlling)
    try:
        await working(other)
        await dial(answering, hello)
        assert answering.rows("SELECT cause FROM stop") == [(cause,)]
        seam.reset_hits()

        # node-b's link outlives the stop: its events are disposed of, and no event ack comes
        for message in other.take_up():
            assert other.give_up(message)
            assert_delivered(message)
        down = other.take_down()
        acks = of_type(down, "link_ack")
        assert of_type(down, "event_ack") == []
        assert [one["disposition"] for one in acks[-1]["dispositions"]] == ["refused"]
        for message in down:
            await other.give_down(message)
        assert other.committed("run-live") == []
        assert (other.watermark("run-live"), other.buffered("run-live")) == (0, [1, 2, 3])

        await stands(answering, other, cause, tmp_path / "backup.db")

        restart_controller(answering)
        other.controller, other.ledger = answering.controller, answering.ledger
        answering.controlling.admin = admin_server.Admin(
            answering.controller, answering.ledger, catalogue=str(tmp_path / "catalogue.db")
        )
        await stands(answering, other, cause, tmp_path / "backup-after.db")

        assert other.committed("run-live") == []
        assert (other.watermark("run-live"), other.buffered("run-live")) == (0, [1, 2, 3])
        assert seam.hits()["stop_admission"] > 0
    finally:
        other.close()
