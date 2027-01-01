"""What the crash cases hold against the journal (PRD A.4): `crash_changes.unheld` reports each frame and
answer that left a controller and whose change the journal lacks.

The cases are the product's own: the frames and answers of each change, held against the journal as it was
before the change and as it is after it.
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import manifests, needs

needs.require_websockets()

from ralphd.dist.protocol import codec, transport
from ralphd.dist.store import journal
from tests.component.distributed.crash_changes import (
    CHANGES,
    RUN,
    SAID,
    SENT,
    change_made,
    held,
    send_and_record,
    sent_assignment,
    unheld,
)
from tests.component.distributed.killed_controllers import Stores

pytestmark = pytest.mark.component

# a frame that the doomed controller may have sent, of which an empty journal holds nothing
UNHELD = {
    "proceed": {},
    "answer": {"id": "r-1", "verb": "submit"},
    "assignment": {"assignment": "a-1"},
    "resend": {"assignment": "a-1"},
    "command": {"command": "c-1"},
    "lookup": {"command": "c-1"},
    "event_ack": {"run": "run-1", "epoch": 1, "position": 1},
}
# what each change has its controller send, which rests on the change's entry
SENT_BY = {
    "node": {"answer"},
    "reserve": {"assignment"},
    "accept": {"link_ack"},
    "verdict": {"link_ack"},
    "command": {"command"},
    "command_answer": {"link_ack", "answer"},
    "hold": {"link_ack"},
    "no-fact": {"answer"},
    "last-event-with-its-verdict": {"event_ack"},
    "inventory-with-an-acceptance": {"welcome"},
}


@pytest.mark.parametrize("frame_type", UNHELD)
def test_the_oracle_reports_what_the_journal_does_not_hold(frame_type) -> None:
    line = SENT + codec.canonical_dumps({"type": frame_type, **UNHELD[frame_type]}).decode()

    assert unheld([line], ()) == [line]


@pytest.mark.parametrize("name", CHANGES)
def test_the_oracle_reports_what_a_change_sends_where_its_entry_is_missing(tmp_path, monkeypatch, name) -> None:
    lines: list[str] = []
    monkeypatch.setattr(transport, "send_text", send_and_record(lines.append))
    stores = Stores(tmp_path, node_auth="none")

    base = change_made(stores, name, lines)

    entries = journal.read(str(stores.journal)).entries
    assert len(entries) == base + 1
    assert unheld(lines, entries) == []
    reported = {codec.decode(line.removeprefix(SENT))["type"] for line in unheld(lines, entries[:base])}
    assert SENT_BY[name] <= reported <= SENT_BY[name] | {"link_ack"}


@pytest.mark.parametrize("final, position", [(0, 0), (None, 1), (None, 0)], ids=["tuple", "events", "neither"])
def test_the_oracle_reports_a_welcome_whose_tuple_or_events_the_journal_lacks(
    tmp_path, monkeypatch, final, position
) -> None:
    """On the journal of an accepted assignment, which holds no tuple and no event of it."""
    lines: list[str] = []
    monkeypatch.setattr(transport, "send_text", send_and_record(lines.append))
    stores = Stores(tmp_path, node_auth="none")
    change_made(stores, "accept", lines)
    hello = manifests.hello([held(sent_assignment(lines), final=final)], attempt=2)
    positions = [{"run": RUN, "epoch": 1, "position": position}]
    welcome = SENT + codec.canonical_dumps({"type": "welcome", "attempt": 2, "positions": positions}).decode()

    lost = unheld([SAID + hello, welcome], journal.read(str(stores.journal)).entries)

    assert lost == ([] if (final, position) == (None, 0) else [welcome])
