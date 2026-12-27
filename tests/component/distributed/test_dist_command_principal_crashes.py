"""D.3: the controller is killed on either side of the commit that binds a token's `command` or `abort`,
asked on the API or on the admin socket and retried on either.

The controller, the worker, the launcher and the fake engine are real processes. No principal may ask
either verb under ``auth: token`` yet, so every controller here is this module run as a script, which
goes around that one check (``policy.unavailable``) and then is the controller: an ordinary one, or one
that stops for good before or after the ``COMMIT`` that binds the request id and is killed there. No
reply reaches the client, and the same request sent again to an ordinary controller is carried out once.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
from collections.abc import AsyncIterator

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import policy, start
from ralphd.testing.distfake.engine import read_counter
from tests.component.distributed.test_dist_admin import AFTER_COMMIT
from tests.component.distributed.test_dist_api_ids import PAIR_IDS, PAIRS, Asked, id_of, line_write
from tests.component.distributed.test_dist_api_ids_crashes import ID, Tokened
from tests.component.distributed.test_dist_loopback import HELD, NODE, RUN, Loopback, loopback
from tests.component.distributed.test_dist_version2_crashes import (
    BARRIERS,
    BOUND,
    _rows,
    _trapped_controller,
    _verdicts,
)
from tests.event_wait import wait_bound

pytestmark = pytest.mark.component

SELF = [sys.executable, "-m", "tests.component.distributed.test_dist_command_principal_crashes"]
ORDINARY = "ordinary"
FAMILY = ("command", "abort")


def _controller(directory: str, barrier: str, ident: str, config: str) -> int:
    """A controller that offers `abort` and `command` to tokens, trapped at `barrier` unless ordinary."""
    policy.unavailable = lambda action, *, auth: False
    if barrier == ORDINARY:
        return start.main([config])
    return _trapped_controller(directory, barrier, BOUND, ident, config)


class Offering(Tokened):
    """`Tokened` whose controllers, the trapped one too, are this module's."""

    def __init__(self, one: Loopback) -> None:
        super().__init__(one)
        others = one.command_line
        one.command_line = lambda role, *options: (
            self.trapped(ORDINARY, str(one.directory / "controller.json"))
            if role == "controller"
            else others(role, *options)
        )

    def trapped(self, barrier: str, config: str) -> list[str]:
        return [*SELF, str(self.one.directory), barrier, ID, config]

    async def answered(self, interface: str, asked: Asked) -> tuple[dict, int]:
        """The reply to the request sent again, once it has its answer, which one more retry repeats,
        and how often it was sent."""
        sent = 0

        async def ask() -> dict:
            nonlocal sent
            sent += 1
            return await self.call(interface, asked, ID)

        async def settled() -> dict:
            while True:
                reply = await ask()
                if (reply["ok"], reply.get("state")) != (True, "pending"):
                    return reply

        first = await asyncio.wait_for(settled(), wait_bound())
        assert await ask() == first
        return first, sent


@contextlib.asynccontextmanager
async def offering() -> AsyncIterator[Offering]:
    """A loopback whose run is live on node-a, then under ``auth: token``."""
    async with loopback() as one:
        await one.join()
        await one.linked()
        await one.ask("submit", id="seed", run=RUN, payload=HELD, node=NODE)
        await one.held()
        served = Offering(one)
        await served.switch()
        await served.welcomed()
        yield served


@pytest.mark.parametrize(("first", "then"), PAIRS, ids=PAIR_IDS)
@pytest.mark.parametrize("barrier", BARRIERS)
@pytest.mark.parametrize("verb", FAMILY)
async def test_a_command_or_an_abort_across_a_controller_kill_is_carried_out_once(
    verb: str, barrier: str, first: str, then: str
) -> None:
    async with offering() as served:
        one, action = served.one, "note" if verb == "command" else verb
        asked = line_write(verb, {"run": RUN} | ({"kind": "note", "arguments": {}} if verb == "command" else {}))

        await served.killed_at(barrier, first, asked)
        assert bool(served.bound()) is (barrier == AFTER_COMMIT)
        assert read_counter(one.run_dir) == 0 and one.identity()["exit"] is None  # sent after the commit
        await served.recovered()

        reply, sent = await served.answered(then, asked)

        said = ("ok", 1) if verb == "command" else ("stopped", None)
        assert reply == {"ok": True, "id": ID, "state": "answered", "answer": said[0], "result": said[1]}
        if verb == "command":
            assert read_counter(one.run_dir) == 1
        else:
            await _verdicts(one, 1)
            assert _rows(one, "SELECT epoch, outcome FROM verdicts") == [(1, "aborted")]
        who = id_of(served.bearer)
        assert served.bound() == [(who, action, "final")]
        assert _rows(one, "SELECT command_id, principal FROM command_bindings") == [(ID, who)]
        replays = [(then, who, action, "replayed", None)] * (sent - 1)
        if barrier == AFTER_COMMIT:
            assert served.rows() == [
                (first, who, action, "accepted", None), (then, who, action, "replayed", None), *replays,
            ]
        else:
            assert served.rows() == [(then, who, action, "accepted", None), *replays]
        await served.starts_again()


if __name__ == "__main__":
    sys.exit(_controller(*sys.argv[1:]))
