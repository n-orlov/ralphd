"""F.2 rows of commands: each scenario passes on the real code and reaches its guard.

In the controller's rows the admin verb, ledger, welcome and frame handling are the real ones on a
real catalogue, and the worker is the hellos and frames a scenario writes. In the worker's rows the
session, command handling and records are the real ones, with a launcher whose answers the scenario
writes, the fake engine, and the frames a scenario writes.
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import seam
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.engine import read_counter
from ralphd.testing.distfake.launcher_answers import reply as read_as
from tests.component.distributed.test_dist_commands_controller import Commanding, answer, refused
from tests.component.distributed.test_dist_commands_worker import Commanded

pytestmark = pytest.mark.component


@pytest.fixture
def commanding(tmp_path):
    seam.reset_hits()
    one = Commanding(tmp_path)
    yield one
    one.conn.close()


@pytest.fixture
async def worker(tmp_path):
    seam.reset_hits()
    one = Commanded(tmp_path)
    await one.connect()
    yield one
    one.commands.close()
    one.session.close()
    if one.engine is not None:
        one.engine.kill()


@pytest.mark.parametrize("variant", ["premature_ok_at_forward"])
async def test_guard_answer_from_evidence(worker, variant: str) -> None:
    """J3: the engine dies with the command in its inbox."""
    await worker.take("live")
    worker.spawn()
    await worker.deliver()
    await worker.run(engine=False)

    worker.kill()
    await worker.run(engine=False)

    assert read_counter(worker.run_dir) == 0
    assert worker.answers() == [("c-1", "indeterminate", None)], "J3: a command was answered ok and never applied"
    assert seam.hits()["answer_from_evidence"] > 0


@pytest.mark.parametrize("variant", ["never_spawned", "matched_still_pending"])
async def test_guard_command_admission(worker, variant: str) -> None:
    """J3: a command for a ``pending`` assignment, whose engine the launcher refused to start or has
    matched before the worker's record says so."""
    await worker.take("pending")
    if variant == "never_spawned":
        worker.launcher.answers("run-1", "a-1", read_as("refused", reason="bad_payload"))
    else:
        worker.spawn()

    await worker.deliver()
    await worker.run()

    assert worker.answers() == [("c-1", "superseded", None)], "J3: a command was admitted for a pending assignment"
    if variant == "matched_still_pending":
        assert read_counter(worker.run_dir) == 0
    assert seam.hits()["command_admission"] > 0


@pytest.mark.parametrize("variant", ["lost_superseded"])
async def test_guard_durable_negative_answer(worker, variant: str) -> None:
    """J3: a `superseded` answer is lost on its link, the engine is seen running, and the command is
    delivered again."""
    await worker.take("pending")
    await worker.deliver()
    assert worker.answers() == [("c-1", "superseded", None)]

    await worker.records.mark_live("a-1")
    worker.spawn()
    await worker.connect()
    await worker.deliver()
    await worker.run()

    assert read_counter(worker.run_dir) == 0, "J3: a command was applied after its negative answer"
    assert worker.answers() == [("c-1", "superseded", None)] * 2
    assert seam.hits()["durable_negative_answer"] > 0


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
