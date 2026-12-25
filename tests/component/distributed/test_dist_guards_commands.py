"""F.2 rows of commands: each scenario passes on the real code and reaches its guard.

The rows of manifests and links run the real controller and the real worker on one hand-moved link
(``tests.component.distributed.test_dist_links.Answering``). In the controller's rows the admin verb, ledger, welcome and frame handling are the real ones on a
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
from tests.component.distributed.test_dist_links import ANSWERS, Answering, changed, decoded
from tests.component.distributed.test_dist_refusal_matrix_holds import HOLDS, admit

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


@pytest.fixture
def answering(tmp_path):
    seam.reset_hits()
    one = Answering(tmp_path)
    yield one
    one.close()


def answered(one: Answering) -> dict[str, bool]:
    """Whether each bound command has its answer."""
    return {command: answer is not None for command, answer in one.rows(ANSWERS)}


async def drain(one: Answering) -> None:
    """A few retransmit intervals with everything delivered, a link that ended dialled again."""
    for _ in range(5):
        await one.pump()
        if not one.linked:
            await one.connect()
        await one.interval()


@pytest.mark.parametrize("variant", ["held_frame"])
async def test_guard_dispose_refused_frames(answering, variant: str) -> None:
    """Drain: run-1 is held with its `result` on the way, and run-2's `result` is behind it."""
    for frame in await answering.told(("c-1", "run-1"), ("c-2", "run-2")):
        await answering.give_down(frame)
    answering.controlling.hold("run-1")

    await drain(answering)

    assert answered(answering) == {"c-1": False, "c-2": True}, "drain: run-2's answer never applied"
    assert seam.hits()["dispose_refused_frames"] > 0


@pytest.mark.parametrize("variant", ["invalid_frame"])
async def test_guard_end_link_on_dead_frame(answering, variant: str) -> None:
    """Drain: run-1's command frame is lost and its run is held, so that number can never be sent
    again; run-2's command is behind it on the same link."""
    _, second = await answering.told(("c-1", "run-1"), ("c-2", "run-2"))
    await answering.give_down(second)
    answering.controlling.hold("run-1")

    await drain(answering)

    assert answered(answering) == {"c-1": False, "c-2": True}, "drain: run-2's command never reached its worker"
    assert seam.hits()["end_link_on_dead_frame"] > 0


@pytest.mark.parametrize("variant", ["result_conflict"])
async def test_guard_causes_before_apply(answering, variant: str) -> None:
    """J7: a manifest carries a result unequal to the committed one and, of the same run, the result of
    a command the catalogue has no answer for: nothing ordinary of the run may apply."""
    for frame in await answering.told(("c-1", "run-1"), ("c-2", "run-1")):
        await answering.give_down(frame)
    first, _ = [message for message in answering.take_up() if decoded(message)["type"] == "result"]
    assert answering.give_up(changed(first, answer="ok", result=1))  # c-2's is lost
    assert answered(answering) == {"c-1": True, "c-2": False}

    admit(answering, await answering.hello())

    assert answering.rows(HOLDS) == [("run-1", "command_conflict")]
    assert answered(answering) == {"c-1": True, "c-2": False}, "J7: a held run's command was answered"
    assert seam.hits()["causes_before_apply"] > 0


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
