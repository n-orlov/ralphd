"""F.2 rows of history, ingestion and links: each scenario passes on the real code and reaches its
guard.

In the ingestion rows a fake engine stops between two of its durable writes, as a death there would
leave them, and the worker's real ingestion reads what is left and reports to a real controller
(``tests.component.distributed.test_dist_ingest.Rig``). The link rows move the real controller's and
worker's frames by hand (``tests.component.distributed.test_dist_links.Wire``).
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import links
from ralphd.dist.protocol import engine_records, seam
from ralphd.dist.protocol.durable import Filesystem, read_record
from tests.component.distributed.test_dist_ingest import WatchedReads, rig_at
from tests.component.distributed.test_dist_links import (
    DELIVERY,
    Connection,
    Wire,
    changed,
    decoded,
    emitted,
)

pytestmark = pytest.mark.component


class Died(Exception):
    """The engine's process ends here."""


class DiesAtTheMark(Filesystem):
    """Once `armed`, the next mark is never written: its line is in the source already."""

    armed = False

    def create_temp(self, directory: str, name: str) -> tuple[int, str]:
        if self.armed and name.endswith(".mark"):
            raise Died
        return super().create_temp(directory, name)


class DiesAfterItsIdentity(Filesystem):
    """The engine ends as soon as its identity record is durably in place."""

    def rename(self, source: str, target: str) -> None:
        super().rename(source, target)
        if target.endswith(engine_records.IDENTITY_FILE):
            raise Died


@pytest.fixture
def rig(tmp_path):
    with rig_at(tmp_path) as one:
        yield one


@pytest.mark.parametrize("variant", ["ingest_before_mark_fsync"])
async def test_guard_ingest_within_mark(rig, variant: str) -> None:
    """J2: the second event's line is written, and the mark that would cover it is not."""
    await rig.prepare()
    await rig.link()
    fs = DiesAtTheMark()
    engine = rig.engine(fs=fs)
    assert engine.start()
    assert engine.step()
    fs.armed = True
    with pytest.raises(Died):
        engine.step()
    assert len(rig.lines()) == 2

    rig.ingestor.fs = reads = WatchedReads()
    await rig.ingestor.ingest()

    mark = read_record(engine_records.mark_path(rig.run_dir, 1), engine_records.MARK_FIELDS)
    assert rig.buffered() == list(range(1, mark["count"] + 1)), "J2: an event past the durable mark was taken"
    assert reads.furthest == mark["length"], "J2: bytes past the durable mark were read"
    assert rig.holds() == []
    assert seam.hits()["ingest_within_mark"] > 0


@pytest.mark.parametrize("variant", ["live_before_source"])
async def test_guard_source_before_identity(rig, variant: str) -> None:
    """J5: the worker reads as soon as the launcher can read the engine `live`."""
    await rig.prepare()
    await rig.link()
    engine = rig.engine(fs=DiesAfterItsIdentity())
    with pytest.raises(Died):
        engine.start()

    await rig.ingestor.ingest()

    assert rig.holds() == [], "J5: a hold with no evidence: the history was only not there yet"
    assert rig.reports() == [] and rig.buffered() == []
    assert seam.hits()["source_before_identity"] > 0


@pytest.fixture
def wire(tmp_path):
    seam.reset_hits()
    one = Wire(tmp_path)
    yield one
    one.close()


@pytest.mark.parametrize("variant", ["older_link"])
async def test_guard_drop_superseded_hello(wire, variant: str) -> None:
    """J5: the hello of an older connection, scanned before the assignment reached the worker, arrives
    after the newer link's worker accepted it."""
    await wire.submit("run-1")
    older = await wire.hello()
    await wire.connect()
    await wire.pump()
    newest = wire.controller.links["node-a"]

    admission, _ = links.accept_hello(wire.controller, wire.ledger, older, Connection())

    assert wire.rows("SELECT run_id, cause FROM holds") == [], "J5: an older connection's manifest raised a hold"
    assert admission.outcome == "dropped"
    assert wire.controller.links["node-a"] is newest and not wire.connection.cut
    assert seam.hits()["drop_superseded_hello"] > 0


@pytest.mark.parametrize("variant", ["gap"])
async def test_guard_seq_gap_is_contradiction(wire, variant: str) -> None:
    """J5: event 3 is delivered where event 2 is the next one, in valid link order."""
    await emitted(wire)
    first, second, third = wire.take_up()
    assert wire.give_up(first)

    assert wire.give_up(changed(second, events=decoded(third)["events"]))

    assert wire.rows("SELECT run_id, cause FROM holds") == [("run-1", "history_conflict")], (
        "J5: a gap in the history was delivered and its run is not held"
    )
    assert wire.committed() == [1], "J5: the gap was adopted"
    assert seam.hits()["seq_gap_is_contradiction"] > 0


@pytest.mark.parametrize("variant", ["invalid_frame"])
async def test_guard_end_link_on_dead_frame(wire, variant: str) -> None:
    """Drain: run-1's assignment frame is lost and its run is held, so that number can never be sent
    again; run-2's assignment is behind it on the same link."""
    await wire.submit("run-1", "run-2")
    await wire.connect()
    welcome, _, second = wire.take_down()  # the first is lost
    await wire.give_down(welcome)
    await wire.give_down(second)
    wire.controlling.hold("run-1")

    for _ in range(5):
        await wire.pump()
        if not wire.linked:
            await wire.connect()
        await wire.interval()

    assert wire.rows(DELIVERY) == [("run-1", "sent"), ("run-2", "accepted")], (
        "drain: run-2's assignment never reached its worker"
    )
    assert [one["run"] for one in wire.records.assignments()] == ["run-2"]
    assert seam.hits()["end_link_on_dead_frame"] > 0


@pytest.mark.parametrize("variant", ["ack_above"])
async def test_guard_ack_range_check(wire, variant: str) -> None:
    """J5: an event ack names a position past the last event the worker produced."""
    await emitted(wire)
    await wire.pump(lose=("event_ack",))
    wire.take_down()
    await wire.interval()
    for message in wire.take_up():
        wire.give_up(message)
    [ack] = wire.take_down()

    await wire.give_down(changed(ack, position=9))

    assert (wire.watermark(), wire.buffered()) == (0, [1, 2, 3]), "J5: a position the worker never produced trimmed"
    assert seam.hits()["ack_range_check"] > 0


@pytest.mark.parametrize("variant", ["ack_above_holds", "welcome_position_above"])
async def test_guard_ack_refusal_reported(wire, variant: str) -> None:
    """J5: the refused position, of an event ack or of a welcome, holds its run."""
    await emitted(wire)
    for message in wire.take_up():
        wire.give_up(message)
    if variant == "welcome_position_above":
        await wire.connect()
        welcome = wire.down.popleft()
        await wire.give_down(changed(welcome, positions=[{**decoded(welcome)["positions"][0], "position": 9}]))
    else:
        ack = next(one for one in wire.take_down() if decoded(one)["type"] == "event_ack")
        await wire.give_down(changed(ack, position=9))

    await wire.pump()

    assert wire.rows("SELECT run_id, cause FROM holds") == [("run-1", "history_conflict")], (
        "J5: the worker refused a position and its run was never held"
    )
    assert seam.hits()["ack_refusal_reported"] > 0
