"""The witnesses of ``current_connection_only``: a frame of an earlier connection reaches the real link
server, for its text and for its data, and a frame of an earlier link reaches the worker's session."""

from __future__ import annotations

import contextlib

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import history
from ralphd.dist.protocol import codec, frames
from ralphd.testing.distfake import nominated
from tests.component.distributed.test_dist_connection_judged import (
    ACCEPTS,
    acceptances,
    reserved,
    rows,
    serving,
    two_links,
)
from tests.component.distributed.test_dist_dispatch import Controlling
from tests.component.distributed.test_dist_installations_apart import asked
from tests.component.distributed.test_dist_links import Wire
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component


async def _at_the_worker(wire: Wire) -> None:
    """J1: the assignment that an earlier link carried reaches the session of the next one."""
    assignment, current = await two_links(wire)
    await wire.session.handle(current[0])  # the welcome

    with nominated.transition():
        await wire.session.handle(assignment)

    assert (list(wire.records.assignments()), wire.take_up()) == ([], []), (
        "J1: an assignment of an earlier link was taken on the current one"
    )


async def _at_the_controller(controlling: Controlling, variant: str) -> None:
    """J1 and service: the installation has a newer link, and what its earlier connection still delivers
    names that link's own numbers, an `accepted` and the data of a call."""
    async with serving(controlling) as server:
        old = await server.linked(1)
        await reserved(server)
        new = await server.linked(2)

        if variant == "accepted_on_the_old_connection":
            with nominated.transition():
                await old.read(server.accepted(1))

            assert (acceptances(controlling), rows(controlling, ACCEPTS)) == (0, [("sent",)]), (
                "J1: an accepted that came on an earlier connection was journalled"
            )
            return

        await new.read(server.accepted(1))
        call = history.Read(server.controller, server.ledger, asked("run-1"), "iterations", {})._admit()
        opened = await wait_for_event_async(
            lambda: next((one for one in map(codec.decode, new.sent) if one["type"] == "open"), None),
            what="the call's open",
        )
        await new.read(server.frame("head", call=opened["call"], length=5, about={"run": "run-1"}))

        with nominated.transition():
            await old.read(frames.encode_data(opened["call"], b"stale"))

        assert not call.data, "service: a data frame of an earlier connection reached a call of the current one"


@pytest.mark.parametrize(
    "variant", ["accepted_on_the_old_connection", "data_on_the_old_connection", "assignment_of_the_old_link"]
)
async def test_guard_current_connection_only(tmp_path, variant: str) -> None:
    if variant == "assignment_of_the_old_link":
        with contextlib.closing(Wire(tmp_path)) as wire:
            await _at_the_worker(wire)
        return
    controlling = Controlling(tmp_path)
    with contextlib.closing(controlling.conn):
        await _at_the_controller(controlling, variant)
