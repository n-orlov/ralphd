"""D.3's stop rows: each stop raised by its evidence, through the real worker, with what it leaves
unchanged.

Row 13: a watermark beyond what is committed. The worker can bound a position only by what it
produced, so an event ack altered to a position it produced and the controller never committed moves
its watermark there, and its next hello stops the catalogue.
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import links
from ralphd.dist.protocol import codec
from tests.component.distributed.test_dist_links import Connection, Wire, changed, decoded, emitted, wire

pytestmark = pytest.mark.component

__all__ = ["wire"]  # the fixture, imported

CATALOGUE = (
    "SELECT * FROM jobs ORDER BY job_id",
    "SELECT * FROM assignments ORDER BY assignment_id",
    "SELECT * FROM events ORDER BY run_id, epoch, seq",
    "SELECT * FROM event_cursors ORDER BY run_id, epoch",
    "SELECT * FROM holds",
)


def catalogue(wire: Wire) -> list:
    return [wire.rows(sql) for sql in CATALOGUE]


async def dial(wire: Wire) -> tuple[str, Connection]:
    """The worker's next hello, delivered: what became of it, and its connection."""
    connection = Connection()
    admission, link = links.accept_hello(wire.controller, wire.ledger, await wire.hello(), connection)
    if link is not None:
        await links.admit(wire.controller, wire.ledger, admission, link, connection)
    return admission.reason or admission.outcome, connection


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
