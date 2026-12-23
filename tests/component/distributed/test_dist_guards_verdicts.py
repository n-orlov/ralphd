"""F.2's guards outside the table for J6, true verdicts, and J7, the stop and holds: each scenario
passes on the real code and reaches its guard at its nominated transition
(``ralphd.testing.distfake.nominated``).
"""

from __future__ import annotations

import signal

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import engine_records
from ralphd.dist.protocol.durable import read_record, write_record
from ralphd.testing.distfake import nominated
from ralphd.testing.distfake.launcher_answers import holder
from tests.component.distributed.test_dist_classification import (
    apply_under_the_stop,
    controller,  # noqa: F401 - fixture
    lift_a_hold,
    lift_the_stop,
)
from tests.component.distributed.test_dist_completion_construction import linked, record, says
from tests.component.distributed.test_dist_ingest import rig_at
from tests.component.distributed.test_dist_launcher_effects import Signals, send
from tests.component.distributed.test_dist_launcher_evidence import Node as LauncherNode
from tests.component.distributed.test_dist_launcher_evidence import ask
from tests.component.distributed.test_dist_launcher_reconcile import Node as RestartedNode

pytestmark = pytest.mark.component


# ---- J6: true verdicts -----------------------------------------------------------------------------


@pytest.mark.parametrize("variant", ["engine_gone_across_a_restart"])
def test_guard_launcher_start_reconcile(tmp_path, variant: str) -> None:
    """J6: an engine ends with no exit record while no launcher runs; the next one starts."""
    node = RestartedNode(tmp_path / "runs")
    try:
        node.row(recorded="live").engine.kill()

        with nominated.transition():
            node.open()

        assert node.settled() == ("ambiguous", "no_exit_record"), (
            "J6: an engine that ended with no exit record is still recorded live"
        )
    finally:
        node.close()


@pytest.mark.parametrize("variant", ["pid_reused"])
def test_guard_pidfd_signal(tmp_path, monkeypatch, variant: str) -> None:
    """J6: a cancel of a live engine whose pid now names a process of another start time. The engine
    then dies of a signal that is not the launcher's, with no exit record."""
    (tmp_path / "runs").mkdir()
    node = LauncherNode(tmp_path / "runs")
    try:
        launcher, child = node.live()
        path = engine_records.identity_path(node.run_dir)
        identity = read_record(path, engine_records.IDENTITY_FIELDS)
        write_record(path, {**identity, "start_time": identity["start_time"] + 1})
        signals = Signals(monkeypatch)

        with nominated.transition():
            send(launcher)
        write_record(path, identity)
        child.die(-signal.SIGKILL)

        ended = ask(launcher)
        assert (ended["state"], ended["evidence"]) == ("exited", "child")
        assert ended["outcome"] == "failed", (
            "J6: an engine that no signal is shown to have reached is recorded as aborted"
        )
        assert signals.sent == []
    finally:
        node.close()


@pytest.mark.parametrize("variant", ["engine_running"])
async def test_guard_completion_built_from_evidence(tmp_path, variant: str) -> None:
    """J6: the ingestion finds no exit evidence, the launcher reading the engine `live`."""
    with rig_at(tmp_path) as rig:
        await rig.prepare()
        await linked(rig)
        engine = rig.engine()
        assert engine.start() and engine.step()
        says(rig, state="live", by=holder("a-1"))

        with nominated.transition():
            await rig.ingestor.ingest()

        assert record(rig)["completion"] is None, "J6: a completion was built for an engine that still runs"


# ---- J7: the stop and holds ------------------------------------------------------------------------


@pytest.mark.parametrize("variant", ["two_frames_of_a_held_run"])
def test_guard_holds_never_lift(controller, variant: str) -> None:  # noqa: F811
    """J7: clean frames arrive for a held run."""
    with nominated.transition():
        stood = lift_a_hold(controller)

    assert stood, "J7: a held run's hold was lifted and the run gained a position"


@pytest.mark.parametrize("variant", ["frame_under_the_stop"])
def test_guard_stop_admission(controller, variant: str) -> None:  # noqa: F811
    """J7: a clean frame arrives under the stop."""
    with nominated.transition():
        stood = apply_under_the_stop(controller)

    assert stood, "J7: a run gained a position under the stop"


@pytest.mark.parametrize("variant", ["frame_under_the_stop"])
def test_guard_stop_terminal(controller, variant: str) -> None:  # noqa: F811
    """J7: a later frame of clean evidence arrives under the stop."""
    with nominated.transition():
        stood = lift_the_stop(controller)

    assert stood, "J7: the stop was lifted by a frame of clean evidence"
