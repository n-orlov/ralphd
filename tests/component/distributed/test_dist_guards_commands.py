"""F.2 rows of commands: each scenario passes on the real code and reaches its guard.

The controller's admin verb, ledger, welcome and frame handling are the real ones on a real
catalogue; the worker is the hellos and frames a scenario writes.
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import seam
from ralphd.testing.distfake import manifests
from tests.component.distributed.test_dist_commands_controller import Commanding, answer, refused

pytestmark = pytest.mark.component


@pytest.fixture
def commanding(tmp_path):
    seam.reset_hits()
    one = Commanding(tmp_path)
    yield one
    one.conn.close()


@pytest.mark.parametrize("variant", ["authority_ends_before_send"])
async def test_guard_command_state_at_send(commanding, variant: str) -> None:
    """Drain: the link is lost with the command on it, and the run is settled before the binding is
    sent again."""
    await commanding.connect()
    await commanding.asking()
    assert commanding.sent() == [("command", "c-1")]
    commanding.disconnect()

    # the next hello settles run-1, and its welcome delivers what is unanswered
    ended = [manifests.finished_entry(1), *map(manifests.assignment_entry, (2, 3))]
    sent = await commanding.connect(entries=ended)

    assert commanding.rows("SELECT run_id, outcome FROM verdicts") == [("run-1", "succeeded")]
    assert sent == [("lookup", "c-1")], "drain: nothing asks the worker for the answer of a settled run's command"
    assert seam.hits()["command_state_at_send"] > 0
    commanding.result(answer="superseded", result=None)
    assert await commanding.ask() == answer(answered="superseded", result=None)


@pytest.mark.parametrize("variant", ["second_binding"])
async def test_guard_id_bound_once(commanding, variant: str) -> None:
    """J3: an answered id is asked again for another run."""
    await commanding.connect()
    first = await commanding.asking()
    commanding.result()
    assert await first == answer()
    bound = commanding.rows()
    commanding.sent()

    reply = await commanding.ask(run="run-2")

    assert commanding.rows() == bound, "J3: a command binding did not stay as first committed"
    assert reply == refused("command_id_reused", 409)
    assert commanding.sent() == []
    assert await commanding.ask() == answer()
    assert seam.hits()["id_bound_once"] > 0
