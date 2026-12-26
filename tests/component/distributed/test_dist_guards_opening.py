"""The witness of ``opening_always_fits``: a `connect` of exactly the bound is judged, and one a byte
longer is refused before anything of it is."""

from __future__ import annotations

import asyncio

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import links
from ralphd.dist.protocol import frames
from ralphd.testing.distfake import nominated, opening
from tests.component.distributed.test_dist_opening import CURRENT, a_world
from tests.event_wait import wait_bound

pytestmark = pytest.mark.component


@pytest.mark.parametrize("variant", ["one_byte_past_the_bound"])
def test_guard_opening_always_fits(variant: str, tmp_path) -> None:
    with a_world(tmp_path) as world:
        connect = opening.connect("node-a", "inst-a", key=CURRENT)
        heard = {}
        for past in (0, 1):
            connection = opening.Dialer(connect)
            connection.said = [connect + " " * (frames.OPENING_MAX_BYTES - len(connect) + past)]

            async def serve(connection=connection) -> None:
                with nominated.transition():
                    await links.serve_link(world.controller, world.ledger, wait_bound(), connection)

            connection.said.append("{")  # what follows a challenge, and ends the link
            asyncio.run(serve())
            heard[past] = connection
        assert heard[1].closed_with == "opening_too_long" and not heard[1].sent, (
            "refusal: a frame of the opening above 4,096 bytes was not refused opening_too_long"
        )
        assert [frames.decode_frame(sent).type for sent in heard[0].sent] == ["challenge"]
