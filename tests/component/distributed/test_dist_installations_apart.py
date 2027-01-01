"""Two installations under one name are each one's own at the controller (PRD P.4.1, C.1).

"Current" is kept per installation, never per name: a link, a waiting opening, a call of the run service
and a follower of one bearer of a name is never taken for the other's. Only a removal makes a second
bearer, so its rows are planted once the first is linked and has a run. Both bearers are then linked
under ``node-a``, each with a run of its own, and both links' numbers and call ids start at 1.
"""

from __future__ import annotations

import contextlib
from typing import Any, NamedTuple

import pytest

from ralphd.testing.distfake import manifests, needs

needs.require_websockets()

from ralphd.dist.controller import (
    audit,
    commands,
    delivery,
    enrolment,
    following,
    history,
    links,
    reads,
    service,
)
from ralphd.dist.controller.controller import NodeLink
from ralphd.dist.protocol import codec, frames, transport
from tests.component.distributed.test_dist_dispatch import controlling  # noqa: F401 - fixture
from tests.component.distributed.test_dist_links import Connection
from tests.component.distributed.test_dist_opening import heard, listening, said, stage1

pytestmark = pytest.mark.component

FIRST, SECOND = "inst-a", "inst-c"  # the two bearers of node-a


def hello(identity: str, attempt: int = 1) -> str:
    return manifests.hello(identity=identity, attempt=attempt, generation=1)


async def linked(controlling, identity: str, attempt: int = 1) -> NodeLink:  # noqa: F811
    """`identity`'s welcomed link, opened by its `hello` under the name node-a."""
    connection = Connection()
    controller, ledger = controlling.controller, controlling.ledger
    admission, number = links.accept_hello(controller, ledger, hello(identity, attempt), connection)
    assert admission.outcome == "admitted", admission
    await links.admit(controller, ledger, admission, number, connection)
    return controller.links[identity]


def replaced(controlling) -> None:  # noqa: F811
    """node-a's first installation is removed, and another is registered under the name."""
    controlling.write("UPDATE nodes SET removed_generation = 2 WHERE installation = ?", (FIRST,))
    controlling.write(
        "INSERT INTO nodes (name, installation, registered_generation) VALUES ('node-a', ?, 2)", (SECOND,))


def accepted(controlling, run: str) -> None:  # noqa: F811
    controlling.write("UPDATE assignments SET delivery = 'accepted' WHERE run_id = ?", (run,))


def queued(link: NodeLink) -> list[tuple]:
    """(type, run) of the frames queued on `link` since the last look."""
    found = []
    while not link.outbox.empty():
        frame = codec.decode(link.outbox.get_nowait())
        found.append((frame["type"], frame.get("run")))
    return found


class Bearers(NamedTuple):
    first: NodeLink  # of the removed installation, which holds run-1
    second: NodeLink  # of the one that has the name now, which holds run-2


@pytest.fixture
async def bearers(controlling) -> Bearers:  # noqa: F811
    first = await linked(controlling, FIRST)
    await controlling.submit("run-1", node="node-a")
    accepted(controlling, "run-1")
    replaced(controlling)
    second = await linked(controlling, SECOND)
    await controlling.submit("run-2", node="node-a")
    accepted(controlling, "run-2")
    return Bearers(first, second)


def from_worker(link: NodeLink, frame_type: str, **fields: Any) -> str:
    return frames.encode_frame(frame_type, link=link.link, attempt=link.attempt, **fields).decode()


def received(controlling, link: NodeLink, message: str) -> bool:  # noqa: F811
    """`message` arrives on `link`'s connection; false when that link has to end."""
    return links.receive(controlling.controller, controlling.ledger, "node-a", link.installation, message)


def asked(run: str) -> audit.Request:
    return audit.Request(audit.LOCAL, "api", "history", run, b"{}", None)


# ---- links ------------------------------------------------------------------------------------------


async def test_a_hello_ends_only_its_own_installation_s_link(controlling, bearers) -> None:  # noqa: F811
    controller, ledger = controlling.controller, controlling.ledger
    first, second = bearers

    assert dict(controller.links) == {FIRST: first, SECOND: second}
    assert (first.node, second.node) == ("node-a", "node-a")
    assert not first.connection.cut and not second.connection.cut

    newer = await linked(controlling, SECOND, attempt=2)

    assert dict(controller.links) == {FIRST: first, SECOND: newer}
    assert (first.connection.cut, second.connection.cut) == (False, True)

    delivery.end_link(controller, ledger, SECOND, newer.link, "closed")

    assert dict(controller.links) == {FIRST: first}
    ended = ledger.read(lambda view: view.rows(
        "SELECT node, link, installation FROM node_disconnects ORDER BY id"))
    assert ended == [("node-a", second.link, SECOND), ("node-a", newer.link, SECOND)]


async def test_what_is_sent_and_acknowledged_stays_on_its_own_link(controlling, bearers) -> None:  # noqa: F811
    first, second = bearers
    assert queued(first) == [("assignment", "run-1")]
    assert queued(second) == [("assignment", "run-2")]
    assert list(first.unacked) == list(second.unacked) == [1]

    assert received(controlling, second, from_worker(second, "link_ack", dispositions=[
        {"number": 1, "disposition": "applied"}]))

    assert (list(first.unacked), list(second.unacked)) == ([1], [])

    assert received(controlling, first, from_worker(first, "position_query", run="run-1", epoch=1))

    assert (queued(first), queued(second)) == ([("event_ack", "run-1")], [])

    commands.request(
        controlling.controller, controlling.ledger, "c-1", "run-2", "abort", "{}", principal=audit.LOCAL
    )

    assert (queued(first), queued(second)) == ([], [("command", "run-2")])

    controlling.controller.clock.advance(controlling.controller.retransmit_interval)

    # run-1's holder has the name no more: its frame's authority is gone, which ends that link alone
    assert (queued(first), queued(second)) == ([], [("command", "run-2")])
    assert dict(controlling.controller.links) == {SECOND: second}


async def test_the_name_s_new_bearer_alone_takes_what_is_queued_for_the_name(controlling) -> None:  # noqa: F811
    first = await linked(controlling, FIRST)
    replaced(controlling)

    await controlling.submit("run-1", node="node-a")
    await controlling.submit("run-2")

    # the removed installation's link makes neither the name nor itself eligible
    assert controlling.assigned() == [] and queued(first) == []
    listed = controlling.ledger.read(lambda view: reads.nodes(view, controlling.controller.links))["items"]
    assert [(one["identity"], one["link"]) for one in listed if one["node"] == "node-a"] == [(SECOND, None)]

    second = await linked(controlling, SECOND)

    assert controlling.assigned() == [("run-1", "node-a"), ("run-2", "node-a")]
    assert queued(second) == [("assignment", "run-1"), ("assignment", "run-2")]
    assert queued(first) == []


async def test_a_new_key_of_the_name_s_bearer_ends_no_link_of_the_other(controlling, bearers) -> None:  # noqa: F811
    first, second = bearers

    request = audit.Request(audit.LOCAL, "api", "node_revoke", "node-a", b"{}", "r-1")
    enrolment.revoke(controlling.controller, controlling.ledger, request)

    assert dict(controlling.controller.links) == {FIRST: first}
    assert (first.connection.cut, second.connection.cut) == (False, True)


# ---- the run service --------------------------------------------------------------------------------


def opened(call) -> int:
    """`call`'s `open` and first `grant` go to its link's socket: its id."""
    [message] = call.service.turn()
    call.service.turn()
    return frames.decode_frame(message, sender=frames.CONTROLLER)["call"]


def head(link: NodeLink, call: int, run: str) -> str:
    return from_worker(link, "head", call=call, length=4, about={"run": run})


def read_of(controlling, run: str):  # noqa: F811
    return history.Read(controlling.controller, controlling.ledger, asked(run), "iterations", {})._admit()


async def test_a_call_is_made_and_answered_on_the_link_of_the_run_s_installation(
    controlling, bearers  # noqa: F811
) -> None:
    controller = controlling.controller
    first, second = bearers

    of_first, of_second = read_of(controlling, "run-1"), read_of(controlling, "run-2")

    assert (of_first.service, of_second.service) == (first.service, second.service)
    assert opened(of_first) == opened(of_second) == 1

    assert received(controlling, second, head(second, 1, "run-2"))

    assert of_first.head is None and of_second.head["about"] == {"run": "run-2"}

    # a data frame is its connection's: on the other installation's it is dropped
    assert service.take_data(controller, SECOND, first.connection, frames.encode_data(1, b"lost"))
    assert service.take_data(controller, FIRST, second.connection, frames.encode_data(1, b"lost"))
    assert not of_first.data and not of_second.data

    assert received(controlling, first, head(first, 1, "run-1"))
    assert service.take_data(controller, FIRST, first.connection, frames.encode_data(1, b"one-"))
    assert service.take_data(controller, SECOND, second.connection, frames.encode_data(1, b"two-"))

    assert (of_first.head["about"], list(of_first.data)) == ({"run": "run-1"}, [b"one-"])
    assert (of_second.head["about"], list(of_second.data)) == ({"run": "run-2"}, [b"two-"])


async def test_a_follower_follows_on_the_link_of_the_run_s_installation(controlling, bearers) -> None:  # noqa: F811
    controller, ledger = controlling.controller, controlling.ledger
    first, second = bearers
    followers = [following.Follower(controller, ledger, asked(run)) for run in ("run-1", "run-2")]
    try:
        for follower in followers:
            assert await follower._step() is None  # it has opened its call
        of_first, of_second = (follower._call for follower in followers)
        assert (of_first.service, of_second.service) == (first.service, second.service)

        delivery.end_link(controller, ledger, SECOND, second.link, "closed")

        assert (of_first.outcome, of_second.outcome) == (None, "link_lost")
    finally:
        for follower in followers:
            follower.close()


# ---- openings ---------------------------------------------------------------------------------------


async def test_each_opening_is_its_connection_s_own(controlling) -> None:  # noqa: F811
    """Both bearers are in their openings at once, under one name: neither's is taken for the other's,
    whichever says its `hello` first."""
    controller = controlling.controller
    async with listening(controlling) as url, transport.dial(url) as old, transport.dial(url) as new:
        await said(old, stage1(identity=FIRST))
        assert (await heard(old)).type == "proceed"
        replaced(controlling)
        await said(new, stage1(identity=SECOND))
        assert (await heard(new)).type == "proceed"
        assert len(controller.unwelcomed) == 2

        await said(new, hello(SECOND))

        assert (await heard(new)).type == "welcome"
        assert list(controller.links) == [SECOND] and len(controller.unwelcomed) == 1

        # what the other connection opened as, not what this one did, is what this one may say
        with contextlib.suppress(TimeoutError):
            await said(old, hello(SECOND, attempt=2))
        assert await heard(old) == ("closed", "identity_mismatch")
        assert list(controller.links) == [SECOND] and controller.links[SECOND].attempt == 1
