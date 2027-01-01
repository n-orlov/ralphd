"""a1's disconnect history is bounded (PRD B.7): what the refusal of an unregistered name adds to it,
read from the catalogue on a fake clock, whose first minute ends 40 seconds after it starts."""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from websockets.exceptions import ConnectionClosed

from ralphd.dist.controller import (
    admin_server,
    delivery,
    links,
    manifest_transition,
    refusals,
    start,
)
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.protocol import codec, frames, transport
from ralphd.testing.distfake import manifests, opening
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed.test_dist_admin import refused, served, short  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_manifest_admission import Connection
from tests.component.distributed.test_dist_refusals_counted import LEFT, _listening, _opening
from tests.component.distributed.test_dist_upgrade_check import _catalogue
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

MOST = delivery.MAX_UNREGISTERED_NAMES
ROWS = "SELECT node, cause FROM node_disconnects ORDER BY id"


def _hello(name: str, identity: str = "inst-z", **fields) -> str:
    return manifests.hello(name=name, identity=identity, **{"catalogue": None, "generation": None, **fields})


def _dial(served, *names: str) -> None:
    """A well-formed `hello` of each of these names, none of them registered."""
    for name in names:
        admission, link = links.accept_hello(served.controller, served.ledger, _hello(name), Connection())
        assert (admission.reason, link) == ("node_unknown", None)


def _names(count: int, first: int = 0) -> list[str]:
    return [f"name-{number:04}" for number in range(first, first + count)]


def _kept(served) -> list[str]:
    """The names of the history's rows, in their order."""
    return [name for name, _ in served.rows(ROWS)]


def _restart(served) -> None:
    """A new controller over the same file, at the same time. What the old one had in memory is gone."""
    at = served.controller.clock.time()
    served.conn.close()
    served.conn = start.open_catalogue(served.path)
    served.ledger = Ledger(served.conn, die=pytest.fail)
    served.controller = Controller(clock=FakeClock(epoch=at), node_auth="none")
    served.admin = admin_server.Admin(served.controller, served.ledger, catalogue=served.path)


def test_one_name_has_one_row_a_minute_whatever_restarts(served):
    _dial(served, *["node-z"] * 5)
    served.controller.clock.advance(LEFT - 0.5)
    _dial(served, "node-z")
    _restart(served)
    generation = served.generation()
    _dial(served, "node-z")
    assert (_kept(served), served.generation()) == (["node-z"], generation)  # nothing was committed

    served.controller.clock.advance(0.5)
    _dial(served, "node-z", "node-z")
    assert _kept(served) == ["node-z", "node-z"]
    served.controller.clock.advance(60)
    _dial(served, "node-z")
    assert _kept(served) == ["node-z"] * 3
    assert served.consistent() == []


def test_the_hundredth_unregistered_name_has_a_row_and_the_next_has_none(served):
    _dial(served, *_names(MOST - 1))
    assert _kept(served) == _names(MOST - 1)
    _dial(served, *_names(1, MOST - 1))
    assert _kept(served) == _names(MOST)
    _dial(served, "one-more")
    assert _kept(served) == _names(MOST)

    served.controller.clock.advance(LEFT)
    _restart(served)
    _dial(served, "one-more", "name-0000")  # a name the history has is not a new one
    assert _kept(served) == [*_names(MOST), "name-0000"]
    listed = [one["node"] for one in served.ask("nodes")["items"]]
    assert listed == _names(MOST)
    assert served.consistent() == []


def test_the_rows_of_a_migrated_catalogue_are_all_kept_and_count(short):
    old = [
        "INSERT INTO node_disconnects (node, link, cause, at)"
        f" VALUES ('{name}', 1, 'closed', '2023-01-01T00:00:00+00:00')"
        for name in _names(150)
    ]
    path = _catalogue(short, *old)

    class Migrated:
        conn = start.open_catalogue(str(path))
        ledger = Ledger(conn, die=pytest.fail)
        controller = Controller(clock=FakeClock(), node_auth="none")

        def rows(self, sql):
            return self.ledger.read(lambda view: view.rows(sql))

    migrated = Migrated()
    try:
        assert _kept(migrated) == _names(150)
        _dial(migrated, "one-more", "name-0149")
        assert _kept(migrated) == [*_names(150), "name-0149"]
    finally:
        migrated.conn.close()


def test_a_name_registered_since_is_counted_no_longer_and_keeps_its_rows(served):
    _dial(served, *_names(MOST), "one-more")
    served.register("name-0000", "inst-a")
    _dial(served, "one-more", "yet-another")
    assert _kept(served) == [*_names(MOST), "one-more"]
    assert served.consistent() == []


def test_a_registered_node_s_disconnects_are_written_beside_them_and_count_for_none(served):
    served.register()

    def connect_and_drop() -> None:
        admission, link = links.accept_hello(
            served.controller, served.ledger, _hello("node-a", "inst-a", attempt=next(attempts)), Connection()
        )
        assert admission.outcome == "admitted"
        delivery.end_link(served.controller, served.ledger, "inst-a", link, "error")

    attempts = iter(range(1, 10))
    connect_and_drop()
    _dial(served, *_names(MOST), "one-more")
    connect_and_drop()
    connect_and_drop()
    assert served.rows(ROWS) == [
        ("node-a", "error"), *((name, "closed") for name in _names(MOST)), ("node-a", "error"), ("node-a", "error"),
    ]
    assert served.consistent() == []


# a link that was admitted, ended by the node's next `hello`: the fields of that `hello` and what it comes to
NEXT = {
    "admitted_and_withdrawn": ({"digest": "0" * 64}, "withdrawn"),
    "proves_a_stop": ({"catalogue": "cat-other", "generation": 1}, "stopped"),
    "supersedes": ({}, "admitted"),
}


@pytest.mark.parametrize("case", NEXT)
def test_the_end_of_a_link_is_written_as_a1_writes_it(served, case):
    """Neither limit is asked: the name has a row of this minute already, and the history is full."""
    served.register()
    _dial(served, *_names(MOST))
    served.write((
        "INSERT INTO node_disconnects (node, link, cause, at) VALUES ('node-a', 1, 'error', ?)",
        ("2023-11-14T22:13:20+00:00",),
    ))
    first, old = links.accept_hello(served.controller, served.ledger, _hello("node-a", "inst-a"), Connection())
    assert first.outcome == "admitted"
    before = len(served.rows(ROWS))

    fields, outcome = NEXT[case]
    admission, link = links.accept_hello(
        served.controller, served.ledger, _hello("node-a", "inst-a", attempt=2, **fields), Connection()
    )

    assert admission.outcome == outcome
    ended = served.rows(f"SELECT node, link, cause FROM node_disconnects ORDER BY id LIMIT -1 OFFSET {before}")
    if link is None:  # its own link ends with the one it supersedes
        assert ended == [("node-a", old, "closed"), ("node-a", old + 1, "closed")]
    else:
        assert ended == [("node-a", old, "closed")]
    assert served.consistent() == []


def test_a_malformed_opening_is_only_counted(served):
    good = _hello("node-z")
    openings = [
        good.encode(),
        good[:-1],
        _hello("node-z", entries=[{"entry": "nothing"}]),
        good.replace(f'"version":{frames.PROTOCOL_VERSION}', '"version":99'),
        frames.encode_frame("heartbeat", link=1, attempt=1).decode(),
        codec.canonical_dumps({"type": "hello", "name": "node-z"}).decode(),
    ]

    async def drive() -> None:
        async with _listening(served) as port:
            for total, message in enumerate(openings, start=1):
                with contextlib.suppress(ConnectionClosed):
                    # as the connection's first frame: a node of no name the catalogue holds passes no opening
                    await _opening(port, message, announced=False)
                await wait_for_event_async(
                    lambda total=total: len(tallied) >= total or None, what=f"refusal {total} to be counted"
                )
            assert served.rows(ROWS) == []
            # the variant the admission still judges is judged there as it was
            assert manifest_transition.apply_hello(served.ledger, openings[2]).outcome == "unreadable"
            assert served.rows(ROWS) == []
            with contextlib.suppress(ConnectionClosed):
                await _opening(port, good)

    tallied: list[str] = []
    tally = served.controller.refusals.tally

    def counting(ledger, request, reason):
        tally(ledger, request, reason)
        tallied.append(reason)

    served.controller.refusals.tally = counting
    asyncio.run(drive())
    assert "node_unknown" not in tallied[: len(openings)]
    assert served.rows(ROWS) == [("node-z", "closed")]  # the well-formed one alone


class Dialer(opening.Dialer):
    """One connection of the worker listener from `peer`, which says the opening and `hello` of `name`."""

    def __init__(self, name: str, peer: str) -> None:
        super().__init__(_hello(name), peer=peer)


def test_a_restart_after_more_than_a_thousand_keys_writes_no_disconnect_row_again(served):
    # the rows are the subject, not their durability: a thousand commits need no flush to disk
    def unflushed() -> None:
        served.conn.set_authorizer(None)
        served.conn.execute("PRAGMA synchronous=OFF")

    async def dial(number: int) -> None:
        await links.serve_link(
            served.controller, served.ledger, transport.MAX_FRAME_BYTES, Dialer(f"name-{number:04}", f"peer-{number}")
        )

    async def drive(*numbers: int) -> None:
        for number in numbers:
            await dial(number)

    unflushed()
    keys = refusals.MAX_KEYS + 1
    asyncio.run(drive(*range(keys)))
    assert _kept(served) == _names(MOST)
    [(counted,)] = served.rows("SELECT COUNT(*) FROM audit_log")
    assert counted == refusals.MAX_KEYS  # the key past the bound waits for the end of the minute

    _restart(served)
    asyncio.run(drive(0, keys - 1))
    assert _kept(served) == _names(MOST)
    # the counts were in memory: each key's first row is written again
    assert served.rows(f"SELECT peer, reason FROM audit_log WHERE number > {counted} ORDER BY number") == [
        ("peer-0", "node_unknown"), (f"peer-{keys - 1}", "node_unknown"),
    ]
