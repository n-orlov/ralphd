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
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import links
from ralphd.dist.protocol import codec, equality, manifest, seam
from ralphd.dist.worker.records import WorkerRecords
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
    """The worker's `hello`, or its next one, delivered: what became of it, and its connection."""
    connection = Connection()
    hello = await wire.hello() if hello is None else hello
    admission, link = links.accept_hello(wire.controller, wire.ledger, hello, connection)
    if link is not None:
        await links.admit(wire.controller, wire.ledger, admission, link, connection)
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
    report = decoded(await answering.hello())
    assert [entry["entry"] for entry in report["entries"]] == [kind]
    refusals = [one for one in report["evidence"] if one["kind"] == manifest.BINDING_REFUSAL_KIND]
    assert len(refusals) == (name == "refused_delivery")
    before = catalogue(answering)

    _, connection = await dial(answering)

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

    assert answering.give_up(changed(result, **changes))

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

    _, connection = await dial(wire)

    [(cause, evidence)] = wire.rows("SELECT cause, evidence FROM stop")
    assert cause == "watermark_ahead"
    recorded = codec.decode(evidence)["watermark_ahead"]
    assert (recorded["run"], recorded["epoch"], recorded["position"], recorded["committed"]) == ("run-1", 1, 3, 1)
    assert connection.sent == [] and not wire.linked  # no welcome
    assert catalogue(wire) == before

    refused, connection = await dial(wire)

    assert refused == "stopped" and connection.sent == [] and not wire.linked
    assert catalogue(wire) == before
