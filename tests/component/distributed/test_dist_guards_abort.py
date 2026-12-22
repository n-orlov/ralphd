"""F.2 rows of aborts: each scenario passes on the real code and reaches its guard.

The controller's rows run the real admin verbs, ledger, welcome and frame handling on a real
catalogue, the worker being the hellos and frames a scenario writes. The worker's rows run the real
session, command handling and records: with the launcher's answers written by the scenario, or with
the real launcher, whose engines run only as the scenario says.
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import admin_server
from ralphd.dist.controller.controller import Controller
from ralphd.dist.protocol import seam
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.clock import FakeClock
from tests.component.distributed.test_dist_abort import Aborts
from tests.component.distributed.test_dist_commands_controller import pending
from tests.component.distributed.test_dist_commands_worker import Aborting, Commanded, terminated

pytestmark = pytest.mark.component


@pytest.fixture
def aborts(tmp_path):
    seam.reset_hits()
    one = Aborts(tmp_path)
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


@pytest.fixture
async def aborting(tmp_path):
    seam.reset_hits()
    one = Aborting(tmp_path)
    await one.connect()
    yield one
    one.commands.close()
    one.session.close()
    one.node.close()


@pytest.mark.parametrize("variant", ["abort_after_finish"])
async def test_guard_finished_record_answer(worker, variant: str) -> None:
    """J3: an abort reaches the worker after the record finished."""
    await worker.take("finished")

    await worker.deliver(kind="abort")
    await worker.run()

    assert worker.answers() == [("c-1", "already_exited", None)], "J3: a finished record's abort read as never run"
    assert seam.hits()["finished_record_answer"] > 0


@pytest.mark.parametrize("variant", ["signalled_without_exit_record"])
async def test_guard_signal_proves_abort(aborting, variant: str) -> None:
    """J3: the engine dies of the abort's signal and leaves no exit record."""
    await aborting.take("live")
    _, child = aborting.node.live()
    await aborting.abort()
    assert (aborting.effect(), aborting.answers()) == ("signalled", [])

    terminated(child)
    await aborting.run()

    assert aborting.answers() == [("c-1", "stopped", None)], "J3: the abort that stopped the engine says it did not"
    assert aborting.node.record()["outcome"] == "aborted"
    assert seam.hits()["signal_proves_abort"] > 0


@pytest.mark.parametrize("variant", ["abort_result_under_hold"])
async def test_guard_hold_admission(aborts, variant: str) -> None:
    """J7: an abort's result arrives after its run is held."""
    await aborts.connect()
    task = await aborts.asking_abort()
    assert aborts.sent() == [("command", "c-1")]
    aborts.hold("run-1")

    aborts.result(answer="cancelled", result=None)

    assert [row[-1] for row in aborts.rows()] == [None], "J7: a held run's command was answered"
    aborts.controller.clock.advance(aborts.controller.request_timeout)
    assert await task == pending()
    assert seam.hits()["hold_admission"] > 0


@pytest.mark.parametrize("variant", ["controller_restart"])
async def test_guard_abort_bars_launch(aborts, variant: str) -> None:
    """J8: the abort's frame is lost with a controller that dies, and the next one welcomes a worker
    whose record is still ``pending``."""
    await aborts.connect()
    await aborts.asking_abort()
    assert aborts.sent() == [("command", "c-1")]
    aborts.controller = Controller(clock=FakeClock())
    aborts.admin = admin_server.Admin(aborts.controller, aborts.ledger, catalogue=str(aborts.path))
    unstarted = manifests.assignment_entry(
        1, state="pending", launcher=manifests.launcher("none"), lock={"reading": "free", "holder": None}
    )

    sent = await aborts.connect(entries=[unstarted, *map(manifests.assignment_entry, (2, 3))])

    assert sent == [("command", "c-1")], "J8: launch authority was sent after the abort was bound"
    assert seam.hits()["abort_bars_launch"] > 0
