"""F.2's guards outside the table for J6, true verdicts, and J7, the stop and holds: each scenario
passes on the real code and reaches its guard at its nominated transition
(``ralphd.testing.distfake.nominated``). Those of J6 run the whole chain in one process
(``tests.component.distributed.test_distfake_tap.Cluster``) to the run's committed verdict.
"""

from __future__ import annotations

import asyncio
import os
import signal

import pytest

from ralphd.testing.distfake import line as socket_line
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import codec, engine_records
from ralphd.dist.protocol.durable import read_record, write_record
from ralphd.dist.worker.commands import REPLY_PAUSE
from ralphd.testing.distfake import nominated
from tests.component.distributed.test_dist_classification import (
    apply_under_the_stop,
    controller,  # noqa: F401 - fixture
    lift_a_hold,
    lift_the_stop,
)
from tests.component.distributed.test_distfake_tap import (
    SCRIPT,
    Cluster,
    judged,
    run_live,
    run_started,
    turns,
    violated,
)

pytestmark = pytest.mark.component


# ---- J6: true verdicts -----------------------------------------------------------------------------


@pytest.fixture
def cluster(tmp_path):
    one = Cluster(tmp_path)
    yield one
    one.close()


def settled(cluster: Cluster, outcome: str, final: int) -> list[str]:
    """The J6 problems of a run that is over; with none, its verdict is `outcome` after `final` events
    and no other invariant is broken."""
    durable, found = judged(cluster)
    assert set(durable.catalogue.verdicts) == {("run-1", 1)} and durable.catalogue.holds == {}
    if not found["J6"]:
        verdict = durable.catalogue.verdicts["run-1", 1]
        assert (verdict["outcome"], verdict["final"], violated(found)) == (outcome, final, set())
    return found["J6"]


@pytest.mark.parametrize("variant", ["engine_succeeded_across_a_restart"])
async def test_guard_launcher_start_reconcile(cluster, variant: str) -> None:
    """J6: an engine succeeds while no launcher runs; the next launcher starts and the run settles."""
    assignment = await run_live(cluster)
    cluster.end_launcher()
    engine = cluster.engines[assignment]
    engine.release()
    while not engine.done:
        engine.step()

    with nominated.transition():
        cluster.open_launcher()
    await cluster.ingest()

    assert settled(cluster, "succeeded", 1) == [], (
        "J6: an engine that succeeded across a launcher restart has another verdict"
    )


@pytest.mark.parametrize("variant", ["pid_reused"])
async def test_guard_pidfd_signal(cluster, monkeypatch, variant: str) -> None:
    """J6: an abort of a live engine whose pid now names a process of another start time. The engine
    then dies of a signal that is not the launcher's, with no exit record, and the run settles."""
    assignment = await run_live(cluster)
    path = engine_records.identity_path(cluster.run_root / "run-1")
    identity = read_record(path, engine_records.IDENTITY_FIELDS)
    write_record(path, {**identity, "start_time": identity["start_time"] + 1})
    sent: list[int] = []  # to the process that has the pid now, and never the engine's
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda handle, number: sent.append(number))
    monkeypatch.setattr(os, "kill", lambda pid, number: sent.append(number))

    with nominated.transition():
        abort = asyncio.create_task(cluster.controlling.admin.handle(socket_line.line(
            {"verb": "abort", "id": "c-1", "run": "run-1"}
        )))
        await turns()
        await cluster.pump()
    write_record(path, identity)
    cluster.kill(assignment)
    for _ in range(3):
        cluster.pauses.advance(REPLY_PAUSE)
        await cluster.pump()
    await abort
    await cluster.ingest()

    durable, _ = judged(cluster)
    verdict = durable.catalogue.verdicts["run-1", 1]
    assert verdict["outcome"] == "failed", (
        "J6: an engine that no signal of the launcher reached has the verdict of an aborted one"
    )
    assert sent == [] and settled(cluster, "failed", 0) == []


@pytest.mark.parametrize("variant", ["engine_running"])
async def test_guard_completion_built_from_evidence(cluster, variant: str) -> None:
    """J6: with the link cut, the ingestion first looks at an engine the launcher reads `live`. The
    engine writes one more event and dies with no exit record, the worker reconnects and the run settles.

    A tuple built at that look says the engine ended there. The launcher's reading of the death beside
    it has the same outcome and no final mark, so no check of the controller bars the verdict."""
    assignment = await run_started(cluster, {**SCRIPT, "events": 2, "hold_at": 2})
    engine = cluster.engines[assignment]
    cluster.cut()
    assert engine.step()

    with nominated.transition():
        await cluster.look_at_the_source()
    assert engine.step()
    cluster.kill(assignment)
    await cluster.look_at_the_source()
    await cluster.connect(attempt=2)
    await cluster.pump()

    assert settled(cluster, "failed", 2) == [], (
        "J6: a completion built while its engine ran became a verdict of what the engine did not do"
    )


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
