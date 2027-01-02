"""Flow 5 of the twelve (task 005, requirement G.5): **petition -> park ->
ruling -> history**, over a real `ralphd-engine` subprocess with the stub `pi`
binary on PATH.

The path, end to end, with the engine doing every write:

1. a worker iteration DECLARES a structured impossibility petition on the
   contract's `petition` field alongside its ordinary `verdict: "complete"`
   (`STUB_WORKER_PETITION`) -- the worker never writes the filing itself;
2. the engine parks the task (`petitioned`: the petition wins over the
   `complete`), goes on with the next one, and turns those three declared
   strings into a tracked filing in the RUN dir's own `petitions.md` (task 065,
   requirement N.6, #150), never a workspace file, in
   `docs/petition-format.md`'s field shape;
3. with nothing else left to do the run parks (`petition_hold`): no judge is
   asked about the petition and no review begins (v0.46 R2.4, R4.1);
4. the supervisor's ruling, written as `ralphctl amend` writes it, settles the
   petition on its record, and the run goes on to its review and its end.
"""

from __future__ import annotations

import pytest

import json

from ralphd.engine.state import write_amendment
from tests.event_wait import scaled
from tests.flowlib import (assert_step_sequence, flow_steps, status,
                           wait_engine_exit)

OBLIGATION = "Task 001: task 1"   # the whole task: what review is put for it
PETITION = {
    "obligation": OBLIGATION,
    "type": "environmental",
    "evidence": "no vault socket exists in this sandbox; /run/vault is absent",
}
# the gate runs these nodes, as it ran them below e2e
pytestmark = [pytest.mark.gate, pytest.mark.usefixtures("require_stub_pi")]


def _petition_run(engine_factory, run_id: str):
    return engine_factory(
        job={"run_id": run_id, "on_complete": "exit", "max_approaches": 1,
             "iterations": 30},
        stub_env={"STUB_WORKER_PETITION": json.dumps(PETITION)})


def _petition_file_text(run) -> str:
    """Task 065 (requirement N.6, #150): the filing lands in the RUN dir's
    own `petitions.md`, never a workspace `<wave>-petitions.md` -- asserted
    below alongside reading it, so this same helper both fetches the text a
    caller needs AND proves the negative every caller here relies on.

    The stub `pi` itself pre-creates an EMPTY wave file under the
    workspace (`tests/stub-pi/pi`'s own `_declare_worker_petition`,
    mimicking the pre-created file a real wave's planning phase places) --
    that file existing is not the engine's own doing and is not what N.6
    forbids; what N.6 forbids is the ENGINE ever filing INTO it. So the
    proof below is that no workspace `*-petitions.md` file parses back ANY
    petition section at all, not that no such file exists.
    """
    reports = run.workspace / "artifacts" / "reports"
    from ralphd.engine import petitions as _petitions
    workspace_filed = [p for path in sorted(reports.glob("*-petitions.md"))
                       for p in _petitions.parse_petitions(path.read_text())]
    assert workspace_filed == [], (
        f"flow petition: requirement N.6 -- the engine must file into the "
        f"run dir, never a tracked workspace file, but a workspace file "
        f"under {reports} carries a filed petition: {workspace_filed}")
    path = run.run_dir / "petitions.md"
    assert path.exists(), (
        f"flow petition: no {path} was filed -- the engine never turned the "
        f"worker's declaration into a tracked run-dir filing")
    return path.read_text()


PARKED_STEPS = [
    "state:running",
    "phase:planning@1",
    "iteration:planning",
    "iteration:worker",
    "iteration:worker",
    "escalation:petition_held@None",
]
ENDED_STEPS = [
    "phase:review@1",
    "iteration:review",
    "verdict:review:verified@1",
    "signal:VERIFIED",
    "state:succeeded",
]


@pytest.mark.parametrize("ruling,settled,steps", [
    ({"text": "no vault is needed", "waive": True},
     ("skipped", "waived"), ["iteration:worker", "signal:COMPLETE"]),
    ({"text": "the call shape is asserted by a mock", "reopen": True},
     ("completed", "replaced"), ["iteration:worker", "signal:COMPLETE"]),
], ids=["waived", "new criteria"])
def test_a_declared_petition_parks_the_run_until_it_is_ruled_on(
        engine_factory, ruling, settled, steps):
    run = _petition_run(engine_factory, "flow-petition")
    parked = run.wait_state(("awaiting_input",))
    assert parked["inputQuestion"]["kind"] == "petition_hold"
    assert_step_sequence(flow_steps(run), PARKED_STEPS, flow="flow petition")
    text = _petition_file_text(run)
    for field, value in (("Obligation", OBLIGATION),
                         ("Type", PETITION["type"]),
                         ("Evidence", PETITION["evidence"])):
        assert f"**{field}**: {value}" in text, (
            f"flow petition: the filing must carry the declared {field} "
            f"verbatim; filed text was:\n{text}")

    write_amendment(run.config_dir, "001", ruling.pop("text"), approach=1,
                  petition="P1", **ruling)
    code, _ = run.api("POST", "/reopen", {})
    assert code == 200
    assert wait_engine_exit(run, timeout=scaled(60)) == 0

    assert_step_sequence(flow_steps(run), [*PARKED_STEPS, *steps, *ENDED_STEPS],
                         flow="flow petition")
    plan = json.loads((run.run_dir / "tasks.json").read_text())
    assert ([t["status"] for t in plan["tasks"] if t["id"] == "001"][0],
            plan["petitions"][0]["state"]) == settled
    assert (status(run)["state"], status(run)["verdict"]) == (
        "succeeded", "verified")
