"""D.5 -- the petition/adjudication hat's own subject matter, folded into
one module (task 026, requirement D.5). Absorbs, whole, the seven
`test_*_task*.py` modules whose subject is petition filing/discovery,
mid-run adjudication, or an adjudication's downstream effect on the run
record or `tasks.json`:

* `tests/test_adjudicated_petitions_history_task014.py` (task 014,
  requirement F.1, #144): a petition present in
  `petition-adjudications.json` is rendered to review as HISTORY, never as
  open or re-filed, and a `midRunAdjudication: true` review episode may
  answer `verdict: "adjudicated"` (or omit `verdict`) without producing a
  `contract.agent_fault`, while the ordinary run-ending review's own
  schema is unchanged.
* `tests/test_petitioned_hold_not_starve_task014.py` (task 014,
  requirement C.2, #149): a `petitioned` dependency HOLDS the worker loop
  (the stagnation counter is exempted, never incremented or reset while
  the actionable remainder is blocked on a `petitioned` ancestor) instead
  of STARVING it, and the same bounded, off-budget mid-run adjudication
  episode `test_midrun_adjudication_episode.py` already pins for the
  `pending_verify` branch also fires proactively the moment the hold is
  detected. This section imports its scaffolding
  (`_make_petitions_file`/`_ok`/`_ScriptedAgent`/`_worker_supervisor`, kept
  under an `_episode_`-prefixed alias below to avoid shadowing this
  module's OWN, differently-shaped section-1 helpers of the same bare
  names) from that still-separate module rather than a second copy.
* `tests/test_petition_confirmed_closes_task_task015.py` (task 015, PRD
  requirement C.3, #149): once review CONFIRMS the obligation a
  `petitioned` task filed, the task moves to `skipped` with the
  adjudication on its own `notes`, and every OTHER task's `dependsOn` is
  re-pointed away from it -- to nothing by default, or to the named
  `replacement_task_id` when it names a real task in the current plan.
* `tests/test_refuted_petitions_rendered_task002.py` (task 002, approach
  02, cure for finding 2 of the approach-01 review, requirement B.1): a
  REFUTED petition adjudication -- and its remedy text -- must appear in
  the run record, not just CONFIRMED ones, driven through the SAME pair of
  calls (`record_confirmed_adjudications` + `record_refuted_adjudications`)
  the engine actually makes at review-verdict time.
* `tests/test_refuted_adjudications_persisted_task016.py` (task 016,
  approach 02, cure for task 002; review finding 2, B.1): the SAME claim,
  narrowed to the review's own reproduction -- a REFUTED entry passed to
  `record_confirmed_adjudications` ALONE (no second, caller-side witness
  write) must still reach `run-record.json`/`.md`, while the CONFIRMED-only
  exemption store and its tamper/MAC behaviour stay unchanged.
* `tests/test_petitions_scoped_to_wave_task018.py` (task 018, requirement
  E.1/E.3, #150): petition discovery and exhaustion filing are scoped to
  the CURRENT wave's file only -- never an older wave's, never the
  newest-older-wave `files[-1]` fallback -- and an obligation naming no
  task in the current plan and no requirement of the contract is filtered
  out as history even within the current wave's own file.
* `tests/test_petition_writeback_task019.py` (task 019, PRD requirement
  E.2, #150): when an adjudication is recorded, the engine appends
  `**Adjudication**: CONFIRMED|REFUTED -- <remedy>` to that petition's own
  section in the tracked wave file, committing it with the run's git
  identity when the workspace is clean and deferring to the next task
  boundary when it is dirty.

Renamed to avoid collisions across the seven originals, all mechanical
(same body, new name -- see `docs/test-suite-audit.md` § "Subsumed" for
the row naming each rename): the four modules' own `OBLIGATION` constants
became `HISTORY_OBLIGATION`/`CLOSES_OBLIGATION`/
`REFUTED_RENDERED_OBLIGATION`/`REFUTED_PERSISTED_OBLIGATION`; the two
`REMEDY` constants became `REFUTED_RENDERED_REMEDY`/
`REFUTED_PERSISTED_REMEDY`; task 018's own `_task(tid, title)` became
`_wave_task` (task 015's own `_task(id_, **over)` keeps the bare name);
each section's own `_supervisor` gained a section suffix
(`_supervisor_history`/`_supervisor_closes_task`/`_supervisor_writeback`);
and one test name -- `test_run_record_markdown_renders_the_refuted_
obligation_and_remedy`, pinned once in each of the two REFUTED-rendering
sections with a genuinely different scenario -- gained a suffix naming
that scenario in each (`..._with_witness_log` for task 002's two-call
pipeline, `..._confirmed_store_only` for task 016's single-call one). The
byte-identical `_run(tmp_path) -> RunDir` helper both of the REFUTED
sections defined is now shared, defined once.

Section 11 is this module's own subject matter rather than an absorbed
module: #209 defect 4 -- `petitions.refuted_remedy_cure_findings`, the pure
decision half of turning a REFUTED `substance` remedy into ONE cure task,
and its six gates. The write half's own production path is driven end to end
in `tests/test_midrun_refuted_continues.py`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
from pathlib import Path

import pytest

from ralphd.engine import (
    contracts,
    petitions,
    plan_ingestion,
    run_record,
    transitions,
)
from ralphd.engine.config import JobConfig
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.petitions import (
    PETITION_CLASSIFIED_AS_HISTORY_EVENT,
    PETITION_FILE_UNPARSEABLE_EVENT,
    PETITION_TYPE_REFUSED_EVENT,
    PETITION_TYPES,
    PETITIONS_PATHS_READ_EVENT,
    read_adjudications,
    read_confirmed_adjudications,
    record_confirmed_adjudications,
    record_refuted_adjudications,
)
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import (
    RunDir,
    atomic_write_json,
    insert_cure_tasks,
    read_events,
    read_json,
)
from ralphd.engine.state import DEPENDENCY_REPOINTED_EVENT
from tests.conftest import make_supervisor, supervisor_factory

from tests.component.judges.test_midrun_adjudication_episode import (
    _make_petitions_file as _episode_petitions_file,
    _ok as _episode_ok,
    _ScriptedAgent as _EpisodeScriptedAgent,
    _worker_supervisor as _episode_worker_supervisor,
)
from tests.event_wait import scaled

HISTORY_OBLIGATION = "Task 1: awaiting an adjudication episode"


def _ok(text: str) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = text
    r.duration_s = 1.0
    r.usage = {"input": 1, "output": 1, "totalTokens": 2}
    return r


# The shared harness (tests/conftest.py, G.1): this section's run dir and
# workspace sit side by side under the test's own tmp_path.
_supervisor_history = supervisor_factory(run_id="task014-history", run_root="run",
                                         workspace="ws")


def test_empty_when_nothing_confirmed(tmp_path):
    sup = _supervisor_history(tmp_path)
    assert petitions.adjudicated_petitions_review_context(sup.run) == ""
    assert sup._adjudicated_petitions_review_context() == ""


def test_confirmed_obligation_renders_as_settled_history(tmp_path):
    sup = _supervisor_history(tmp_path)
    petitions.record_confirmed_adjudications(sup.run, [
        {"obligation": HISTORY_OBLIGATION, "adjudication": "CONFIRMED"},
    ])
    ctx = petitions.adjudicated_petitions_review_context(sup.run)
    assert "Adjudicated petitions" in ctx
    assert "history" in ctx.lower()
    assert HISTORY_OBLIGATION in ctx
    assert "CONFIRMED" in ctx
    # never rendered as something still open for a hearing
    assert "MUST" not in ctx.split("CONFIRMED")[0] or "not open" in ctx.lower()

    method_ctx = sup._adjudicated_petitions_review_context()
    assert HISTORY_OBLIGATION in method_ctx


def test_history_context_joins_review_extra_context(tmp_path):
    sup = _supervisor_history(tmp_path)
    petitions.record_confirmed_adjudications(sup.run, [
        {"obligation": HISTORY_OBLIGATION, "adjudication": "CONFIRMED"},
    ])
    ctx = sup._review_extra_context()
    assert HISTORY_OBLIGATION in ctx
    assert "Adjudicated petitions" in ctx


def test_tampered_record_is_treated_as_empty_history(tmp_path, monkeypatch):
    sup = _supervisor_history(tmp_path)
    petitions.record_confirmed_adjudications(sup.run, [
        {"obligation": HISTORY_OBLIGATION, "adjudication": "CONFIRMED"},
    ])
    monkeypatch.setattr(petitions, "read_confirmed_adjudications",
                        lambda run: ([], True))
    assert petitions.adjudicated_petitions_review_context(sup.run) == ""


def test_confirmed_obligation_is_not_also_rendered_as_open(tmp_path):
    """The obligation appearing in the history block must not simultaneously
    appear in the OPEN petitions list -- `open_unconfirmed_petitions`
    already excludes it (task 001/#112); this pins the combination holds
    for a filing that also exists under the workspace."""
    reports = tmp_path / "ws" / "artifacts" / "reports"
    reports.mkdir(parents=True)
    (reports / "v0.16-petitions.md").write_text(
        f"# v0.16 petitions\n\n## Petition\n\n"
        f"**Obligation**: {HISTORY_OBLIGATION}\n"
        "**Type**: environmental\n"
        "**Evidence**: some evidence.\n")
    sup = _supervisor_history(tmp_path)
    petitions.record_confirmed_adjudications(sup.run, [
        {"obligation": HISTORY_OBLIGATION, "adjudication": "CONFIRMED"},
    ])
    open_ctx = sup._petitions_review_context()
    history_ctx = sup._adjudicated_petitions_review_context()
    assert "Open impossibility petitions" not in open_ctx
    assert HISTORY_OBLIGATION not in open_ctx
    assert HISTORY_OBLIGATION in history_ctx


# ---------------------------------------------------------------------------
# 2. Schema: MIDRUN_REVIEW_SCHEMA vs the ordinary review schema.
# ---------------------------------------------------------------------------

def test_midrun_schema_accepts_adjudicated_verdict():
    payload = {"verdict": "adjudicated",
              "petition_adjudications": [
                  {"obligation": HISTORY_OBLIGATION, "adjudication": "CONFIRMED"}]}
    assert contracts.validate_against(transitions.MIDRUN_REVIEW_SCHEMA, payload) == []


def test_midrun_schema_accepts_missing_verdict():
    payload = {"petition_adjudications": [
        {"obligation": HISTORY_OBLIGATION, "adjudication": "REFUTED", "remedy": "do X"}]}
    assert contracts.validate_against(transitions.MIDRUN_REVIEW_SCHEMA, payload) == []


def test_midrun_schema_still_rejects_an_illegal_verdict_value():
    payload = {"verdict": "banana"}
    assert contracts.validate_against(transitions.MIDRUN_REVIEW_SCHEMA, payload)


def test_ordinary_review_schema_unchanged_still_requires_verdict():
    assert contracts.validate_payload("review", {}) != []


def test_ordinary_review_schema_unchanged_still_rejects_adjudicated():
    errors = contracts.validate_payload("review", {"verdict": "adjudicated"})
    assert errors


# ---------------------------------------------------------------------------
# 3. `_review_contract_ladder`/`_review_verdict`'s `mid_run` flag.
# ---------------------------------------------------------------------------

def test_ladder_accepts_adjudicated_verdict_when_mid_run_and_skips_the_ladder(tmp_path):
    sup = _supervisor_history(tmp_path)
    result = _ok(json.dumps({
        "verdict": "adjudicated",
        "petition_adjudications": [
            {"obligation": HISTORY_OBLIGATION, "adjudication": "CONFIRMED"}],
    }))
    out = asyncio.run(sup._review_contract_ladder(result, mid_run=True))
    # accepted on the first attempt -- the SAME IterationResult object,
    # never routed through enforce_contract's re-ask/agent-fault path.
    assert out is result

    verified, payload, errors = sup._review_verdict(result, mid_run=True)
    assert errors == []
    assert payload["verdict"] == "adjudicated"


def test_ladder_accepts_missing_verdict_when_mid_run(tmp_path):
    sup = _supervisor_history(tmp_path)
    result = _ok(json.dumps({
        "petition_adjudications": [
            {"obligation": HISTORY_OBLIGATION, "adjudication": "CONFIRMED"}],
    }))
    out = asyncio.run(sup._review_contract_ladder(result, mid_run=True))
    assert out is result
    verified, payload, errors = sup._review_verdict(result, mid_run=True)
    assert errors == []


def test_the_same_reply_is_schema_invalid_for_an_ordinary_non_midrun_call(tmp_path):
    """Proves the differentiation is real: the identical payload that
    `mid_run=True` accepts outright is still schema-invalid under the
    ordinary (unchanged) review contract -- pinned directly against
    `contracts.validate_payload`, the one call `_review_verdict(...,
    mid_run=False)` makes when computing `contract_errors`."""
    sup = _supervisor_history(tmp_path)
    result = _ok(json.dumps({"verdict": "adjudicated"}))
    _verified, _payload, errors = sup._review_verdict(result, mid_run=False)
    assert errors  # not accepted by the ordinary, unchanged review schema


# ---------------------------------------------------------------------------
# 4. End-to-end through `_maybe_run_midrun_adjudication_episode`.
# ---------------------------------------------------------------------------

def _make_petitions_file(workspace: Path, obligation: str,
                         wave: str = "v0.18") -> Path:
    reports = workspace / "artifacts" / "reports"
    reports.mkdir(parents=True)
    path = reports / f"{wave}-petitions.md"
    path.write_text(
        f"# {wave} petitions\n\n"
        f"## Petition: {obligation}\n\n"
        f"**Obligation**: {obligation}\n"
        "**Type**: self-referential\n"
        "**Evidence**: fixture evidence for task 014's own test.\n")
    return path


class _ScriptedAgent:
    """Same shape `tests/test_midrun_adjudication_episode.py` already
    uses: one script per phase, keyed off the CURRENT `status.json`
    phase."""

    def __init__(self, handlers: dict):
        self.handlers = handlers
        self.calls: dict[str, int] = {}
        self.running = False

    def interrupt(self) -> bool:
        return self.running

    async def run(self, prompt, transcript, **kw) -> IterationResult:
        phase = self.sup.run.read_status().get("phase")
        n = self.calls.get(phase, 0)
        self.calls[phase] = n + 1
        steps = self.handlers[phase]
        self.running = True
        try:
            return steps[min(n, len(steps) - 1)](self.sup, prompt)
        finally:
            self.running = False


def _worker_supervisor(tmp_path: Path) -> tuple[LoopSupervisor, RunDir, Path]:
    root = tmp_path / "run"
    root.mkdir(parents=True)
    run = RunDir(root=root)
    run.update_status(state="running")
    atomic_write_json(run.tasks_file, {"version": 1, "tasks": [
        {"id": "1", "title": "awaiting an adjudication episode",
         "status": "awaiting-validation", "successCriteria": "n/a"},
    ]})
    cfg = JobConfig(run_id="task014-episode", iterations=10, max_approaches=3,
                    vigilant=True, on_complete="exit",
                    infra_retry_backoff_s=[0.0], infra_retry_backoff_max_s=0.0,
                    infra_outage_budget_s=1000.0,
                    # v0.41 C: `pause` keeps the 0.40 stagnation handling this
                    # episode pin describes (covering node for `resolve`:
                    # tests/component/engine/test_dead_end_triggers.py)
                    dead_end="pause")
    sup = LoopSupervisor(cfg, run, root)
    sup._approach = 1
    return sup, run, root


def _adjudicated_review(sup, prompt=""):
    return _ok(json.dumps({
        "verdict": "adjudicated",
        "petition_adjudications": [
            {"obligation": HISTORY_OBLIGATION, "adjudication": "CONFIRMED"}],
    }))


def _verified(sup, prompt=""):
    return _ok(json.dumps({"task_id": "1", "verdict": "verified"}))


def test_episode_answering_adjudicated_settles_with_no_agent_fault(tmp_path):
    sup, run, workspace = _worker_supervisor(tmp_path)
    _make_petitions_file(workspace, HISTORY_OBLIGATION)

    agent = _ScriptedAgent({
        "worker": [lambda s, p: _ok(json.dumps({"verdict": "no_verdict"}))],
        "review": [_adjudicated_review],
        "verify": [_verified],
    })
    agent.sup = sup  # type: ignore[attr-defined]
    sup.runner = agent  # type: ignore[assignment]

    asyncio.run(sup._step_worker())

    # the episode settled on its first attempt, never re-asked: the second
    # "review" call is the one question of PRD v0.45 E.1, asked because the
    # obligation names task 1 and the ruling carries no replacement.
    assert agent.calls.get("review") == 2
    assert agent.calls.get("verify") == 1

    events = [json.loads(x) for x in
              (run.root / "events.jsonl").read_text().splitlines() if x.strip()]
    assert not any(e.get("type") == "contract.agent_fault" for e in events)
    assert not any(e.get("type") == "contract.violation" and e.get("hat") == "review"
                   for e in events)

    confirmed, tampered = petitions.confirmed_obligations(sup.run)
    assert not tampered
    assert any(HISTORY_OBLIGATION.lower() in c or c in HISTORY_OBLIGATION.lower()
              for c in confirmed)

    task = sup.run.read_tasks()["tasks"][0]
    assert task["status"] == "validated"


# ---------------------------------------------------------------------------
# 5. A `petitioned` dependency HOLDS the worker loop, never STARVES it
#    (task 014, requirement C.2, #149). Scaffolding (`_episode_*`) is
#    imported from `test_midrun_adjudication_episode.py`, still a
#    separate module, under an alias to avoid shadowing section 4's own
#    differently-shaped `_make_petitions_file`/`_ok`/`_ScriptedAgent`/
#    `_worker_supervisor` above.
# ---------------------------------------------------------------------------

# The held task's own filed obligation. It names task `A` of `_held_plan`
# below because that is what a real filing names: task 018 (requirement
# E.1, #150) treats a petition whose obligation names no task in the
# current `tasks.json` and no requirement of the contract as history, and
# history is never surfaced to review at all -- so an obligation invented
# out of thin air would make this scenario un-adjudicable rather than held.
#
# v0.38 (A.4/A.5): the obligation is exactly `petitions.task_petition_
# obligation` of task `A` ("Task <id>: <title>"), so a CONFIRMED adjudication
# of it SETTLES the held task. Before, this text named task `A` without
# matching its title, so the adjudication settled nothing and the pass fell
# through to a no-task worker dispatch -- a fruitless episode now parks the
# run instead (`tests/test_petition_hold_prompt_adjudication.py`).
HELD_OBLIGATION = "Task A: the petitioned task"


def _confirming_review(sup, prompt=""):
    """The review hat adjudicating `HELD_OBLIGATION` CONFIRMED -- the same
    shape `test_midrun_adjudication_episode._confirming_review` has, over
    this module's own held obligation."""
    return _episode_ok("adjudicating the open petition\n" + json.dumps({
        "verdict": "rejected",
        "petition_adjudications": [
            {"obligation": HELD_OBLIGATION, "adjudication": "CONFIRMED"}],
    }))


def _held_plan() -> list[dict]:
    """`A` is `petitioned` (held, not dead) with a matching filed
    obligation; `B` depends on it directly and is the plan's only other
    task -- so the entire actionable remainder (just `B`) is blocked on
    the petitioned ancestor and `scheduler.select_next_task` returns
    `None` every single pass, exactly the scenario this task's fix
    targets."""
    return [
        {"id": "A", "title": "the petitioned task", "status": "petitioned",
         "successCriteria": "n/a"},
        {"id": "B", "title": "depends on A", "status": "pending",
         "dependsOn": ["A"], "successCriteria": "n/a"},
    ]


def _no_verdict(sup, prompt: str = "") -> IterationResult:
    return _episode_ok(json.dumps({"verdict": "no_verdict"}))


def test_a_held_pass_runs_the_episode_and_still_dispatches_the_worker(tmp_path):
    """Node id: test_a_held_pass_runs_the_episode_and_still_dispatches_the_worker
    -- the immediate-adjudication half of requirement C.2."""
    sup, run, workspace = _episode_worker_supervisor(tmp_path, iterations=1)
    _episode_petitions_file(workspace, HELD_OBLIGATION)
    atomic_write_json(sup.run.tasks_file,
                      {"version": 1, "tasks": _held_plan()})

    agent = _EpisodeScriptedAgent({
        "worker": [_no_verdict],
        "review": [_confirming_review],
    })
    agent.sup = sup  # type: ignore[attr-defined]
    sup.runner = agent  # type: ignore[assignment]

    asyncio.run(sup._step_worker())

    # The mid-run adjudication episode ran, on the review-hat's model,
    # BEFORE this pass's ordinary worker dispatch -- proactively, at the
    # point the hold was detected, not merely as a side effect of some
    # other branch.
    assert agent.calls.get("review") == 1
    assert agent.model_calls["review"][0] == sup.cfg.model_for("review")
    assert "review" in agent.order and "worker" in agent.order
    assert agent.order.index("review") < agent.order.index("worker")

    # The worker was NOT skipped ("instead of idling" replaces the
    # episode's own dispatch point, not the worker's ordinary one) --
    # a held plan still gets its normal chance to reply.
    assert agent.calls.get("worker") == 1

    # v0.38 A.4: the CONFIRMED outcome settled `A`, so the one worker
    # dispatch of this pass worked its dependent `B` (claimed in-progress by
    # the harness) rather than idling on a no-task iteration; the same-pass
    # unblocking is pinned in tests/test_petition_hold_prompt_adjudication.py
    # (test_a_confirmed_outcome_unblocks_the_dependents_in_the_same_pass).
    # Off-budget: the episode never competed with the run's own iteration
    # budget (iterations=1 covered exactly the one worker dispatch).
    # Task 015 (requirement E.1, #169) renamed this refund bucket from the
    # retired off-budget grace review's "grace" to "adjudication".
    assert sup.run.read_status().get(
        "iterationsRefunded", {}).get("adjudication", 0) >= 1
    charged = (sup.iterations_used - sup._infra_refunded
              - sup._steer_refunded - sup._adjudication_refunded)
    assert charged == 1

    # A settled by CONFIRMED keeps the status `petitioned` (no status lie);
    # its dependent is the task the worker was dispatched on.
    tasks = {t["id"]: t["status"] for t in sup.run.read_tasks()["tasks"]}
    assert tasks == {"A": "petitioned", "B": "in-progress"}


def test_repeated_held_passes_never_trip_the_stagnation_counter(tmp_path):
    """Node id:
    test_repeated_held_passes_never_trip_the_stagnation_counter -- the
    stagnation-exemption half of requirement C.2. Three held passes in a
    row (the run's own iteration budget here, chosen to land exactly on
    task 011's own `LoopSupervisor.PETITION_HELD_MAX_NO_TASK_ITERATIONS`
    bound, requirement C.4, #187 -- so this scenario ends on the run's
    ordinary budget exhaustion, never on that SEPARATE bound), each with
    `tasks.json` unchanged, no commit, no contract progress and no tool
    activity -- exactly the shape that trips `stagnant >= 3` (guard 10,
    `stagnation_exhausted`) for an ordinary worker loop -- must NOT fail
    or replan this approach; the run simply runs its ordinary iteration
    budget out and tails off. A run with MORE budget than the bound is
    task 011's own `tests/test_petition_hold_bound.py`'s scope, not this
    one's -- that module is what pins the bound itself actually cutting a
    longer hold off."""
    sup, run, workspace = _episode_worker_supervisor(
        tmp_path, iterations=3, max_approaches=2)
    # No petition is on file: the episode has nothing to adjudicate, so the
    # hold is the bare no-task-iteration shape (v0.38 A.5: with an open
    # petition a fruitless episode parks the run instead).
    atomic_write_json(sup.run.tasks_file,
                      {"version": 1, "tasks": _held_plan()})

    agent = _EpisodeScriptedAgent({
        "worker": [_no_verdict],
        "review": [_confirming_review],
    })
    agent.sup = sup  # type: ignore[attr-defined]
    sup.runner = agent  # type: ignore[assignment]

    # v0.38 A.5 rewrote this node: the unadjudicable hold used to dispatch
    # three no-task worker iterations that ended on the run's own budget.
    # It now parks `awaiting_input` (`petition_hold`) on the first pass,
    # spending no iteration, and the park is never a stagnation verdict.
    class _Parked(Exception):
        pass

    async def parked():
        raise _Parked()

    sup._park_until_resumed = parked
    with pytest.raises(_Parked):
        asyncio.run(asyncio.wait_for(sup._step_worker(), scaled(30.0)))

    assert agent.calls.get("worker") is None
    assert sup.run.read_status()["inputQuestion"]["kind"] == "petition_hold"
    # No open petition, so no episode ran at all; the once-per-obligation
    # dedupe is pinned in tests/test_petition_hold_prompt_adjudication.py
    # (test_the_park_is_released_by_an_answer_and_the_loop_reparks_an_unmoved_hold).
    assert agent.calls.get("review") is None

    # A held run never gets silently failed/replanned: `self._approach`
    # is exactly where it started (a `stagnation_exhausted` outcome would
    # have returned "advance"/"replan" above instead), and tasks.json is
    # exactly where it started too.
    assert sup._approach == 1
    tasks = {t["id"]: t["status"] for t in sup.run.read_tasks()["tasks"]}
    assert tasks == {"A": "petitioned", "B": "pending"}


# ---------------------------------------------------------------------------
# 6. CONFIRMED closes a `petitioned` task, dependents re-pointed (task
#    015, PRD requirement C.3, #149).
# ---------------------------------------------------------------------------

TASK_ID = "001"
DEPENDENT_ID = "002"
REPLACEMENT_ID = "003"
CLOSES_OBLIGATION = "Task 001: make the impossible thing work"


def _task(id_=TASK_ID, **over) -> dict:
    task = {"id": id_, "title": "make the impossible thing work",
            "status": "petitioned", "successCriteria": "criterion 2 holds",
            "validationNotes": "criterion 2 cannot be verified as written"}
    task.update(over)
    return task


_supervisor_closes_task = lambda root, workspace=None, **cfg: make_supervisor(
    root, run_id="task015-confirmed-closes-task", cfg_defaults=False,
    workspace=workspace or root.parent / 'ws', iterations=5, max_approaches=1,
    vigilant=False, on_complete="exit", **cfg)


def _write_plan(sup: LoopSupervisor, tasks: list[dict]) -> None:
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": tasks})


def test_apply_confirmed_petition_adjudications_settles_the_task_in_place():
    """v0.38 (PRD A.1 b, decision 1 "no status lies"): CONFIRMED settles a
    petitioned task without rewriting its status."""
    tasks_doc = {"version": 1, "tasks": [_task()]}
    changed = petitions.apply_confirmed_petition_adjudications(tasks_doc, [
        {"obligation": CLOSES_OBLIGATION, "adjudication": "CONFIRMED"},
    ])

    assert changed == [TASK_ID]
    task = tasks_doc["tasks"][0]
    assert task["status"] == "petitioned"
    assert "CONFIRMED" in task["notes"]
    assert CLOSES_OBLIGATION in task["notes"]


def test_apply_confirmed_petition_adjudications_appends_to_existing_notes():
    tasks_doc = {"version": 1, "tasks": [_task(notes="an earlier note")]}
    petitions.apply_confirmed_petition_adjudications(tasks_doc, [
        {"obligation": CLOSES_OBLIGATION, "adjudication": "CONFIRMED"},
    ])

    notes = tasks_doc["tasks"][0]["notes"]
    assert notes.startswith("an earlier note\n")
    assert "CONFIRMED" in notes


def test_apply_confirmed_petition_adjudications_leaves_non_matching_tasks_alone():
    tasks_doc = {"version": 1,
                 "tasks": [_task(), _task(id_=DEPENDENT_ID, title="unrelated")]}
    petitions.apply_confirmed_petition_adjudications(tasks_doc, [
        {"obligation": CLOSES_OBLIGATION, "adjudication": "CONFIRMED"},
    ])

    other = next(t for t in tasks_doc["tasks"] if t["id"] == DEPENDENT_ID)
    assert other["status"] == "petitioned"


def test_apply_confirmed_petition_adjudications_ignores_refuted_entries():
    tasks_doc = {"version": 1, "tasks": [_task()]}
    changed = petitions.apply_confirmed_petition_adjudications(tasks_doc, [
        {"obligation": CLOSES_OBLIGATION, "adjudication": "REFUTED",
         "remedy": "do something else"},
    ])

    assert changed == []
    assert tasks_doc["tasks"][0]["status"] == "petitioned"


def test_apply_confirmed_petition_adjudications_is_a_noop_with_no_adjudications():
    tasks_doc = {"version": 1, "tasks": [_task()]}
    assert petitions.apply_confirmed_petition_adjudications(tasks_doc, None) == []
    assert petitions.apply_confirmed_petition_adjudications(tasks_doc, []) == []
    assert tasks_doc["tasks"][0]["status"] == "petitioned"


def test_a_dependents_dependson_keeps_the_settled_edge_with_no_replacement():
    tasks_doc = {"version": 1, "tasks": [
        _task(),
        {"id": DEPENDENT_ID, "title": "depends on it",
         "status": "pending", "successCriteria": "x",
         "dependsOn": [TASK_ID]},
    ]}
    petitions.apply_confirmed_petition_adjudications(tasks_doc, [
        {"obligation": CLOSES_OBLIGATION, "adjudication": "CONFIRMED"},
    ])

    dependent = next(t for t in tasks_doc["tasks"] if t["id"] == DEPENDENT_ID)
    assert dependent["dependsOn"] == [TASK_ID]


def test_a_dependents_dependson_gains_the_named_replacement_task():
    tasks_doc = {"version": 1, "tasks": [
        _task(),
        {"id": REPLACEMENT_ID, "title": "the replacement",
         "status": "pending", "successCriteria": "y"},
        {"id": DEPENDENT_ID, "title": "depends on it",
         "status": "pending", "successCriteria": "x",
         "dependsOn": [TASK_ID]},
    ]}
    petitions.apply_confirmed_petition_adjudications(tasks_doc, [
        {"obligation": CLOSES_OBLIGATION, "adjudication": "CONFIRMED",
         "replacement_task_id": REPLACEMENT_ID},
    ])

    dependent = next(t for t in tasks_doc["tasks"] if t["id"] == DEPENDENT_ID)
    assert dependent["dependsOn"] == [TASK_ID, REPLACEMENT_ID]


def test_a_replacement_task_id_naming_no_real_task_adds_nothing():
    tasks_doc = {"version": 1, "tasks": [
        _task(),
        {"id": DEPENDENT_ID, "title": "depends on it",
         "status": "pending", "successCriteria": "x",
         "dependsOn": [TASK_ID]},
    ]}
    petitions.apply_confirmed_petition_adjudications(tasks_doc, [
        {"obligation": CLOSES_OBLIGATION, "adjudication": "CONFIRMED",
         "replacement_task_id": "does-not-exist"},
    ])

    dependent = next(t for t in tasks_doc["tasks"] if t["id"] == DEPENDENT_ID)
    assert dependent["dependsOn"] == [TASK_ID]


def test_a_dependent_naming_both_the_task_and_its_replacement_has_no_duplicate():
    tasks_doc = {"version": 1, "tasks": [
        _task(),
        {"id": REPLACEMENT_ID, "title": "the replacement",
         "status": "pending", "successCriteria": "y"},
        {"id": DEPENDENT_ID, "title": "depends on both",
         "status": "pending", "successCriteria": "x",
         "dependsOn": [TASK_ID, REPLACEMENT_ID]},
    ]}
    petitions.apply_confirmed_petition_adjudications(tasks_doc, [
        {"obligation": CLOSES_OBLIGATION, "adjudication": "CONFIRMED",
         "replacement_task_id": REPLACEMENT_ID},
    ])

    dependent = next(t for t in tasks_doc["tasks"] if t["id"] == DEPENDENT_ID)
    assert dependent["dependsOn"] == [TASK_ID, REPLACEMENT_ID]


def test_a_dependent_with_no_dependson_at_all_is_left_alone():
    tasks_doc = {"version": 1, "tasks": [
        _task(),
        {"id": DEPENDENT_ID, "title": "no deps", "status": "pending",
         "successCriteria": "x"},
    ]}
    petitions.apply_confirmed_petition_adjudications(tasks_doc, [
        {"obligation": CLOSES_OBLIGATION, "adjudication": "CONFIRMED"},
    ])

    dependent = next(t for t in tasks_doc["tasks"] if t["id"] == DEPENDENT_ID)
    assert "dependsOn" not in dependent


def test_a_repoint_with_run_threaded_emits_dependency_repointed_event(tmp_path):
    """Task 004 (PRD requirement E.2): once `run` is threaded through,
    `apply_confirmed_petition_adjudications` emits `DEPENDENCY_REPOINTED_
    EVENT` (`source="cure-insertion"`) for the dependent whose `dependsOn`
    the CONFIRMED adjudication's named replacement actually extends (v0.38:
    the settled edge stays, so nothing is removed) -- naming the added id
    and the resulting list, mirroring `state._repoint_
    dependents_onto_cure_task`'s own emit from task 003 (requirement E.1).
    """
    run = RunDir(root=tmp_path / "run")
    tasks_doc = {"version": 1, "tasks": [
        _task(),
        {"id": REPLACEMENT_ID, "title": "the replacement",
         "status": "pending", "successCriteria": "y"},
        {"id": DEPENDENT_ID, "title": "depends on it", "status": "pending",
         "successCriteria": "x", "dependsOn": [TASK_ID]},
    ]}

    changed = petitions.apply_confirmed_petition_adjudications(tasks_doc, [
        {"obligation": CLOSES_OBLIGATION, "adjudication": "CONFIRMED",
         "replacement_task_id": REPLACEMENT_ID},
    ], run=run)

    assert changed == [TASK_ID]
    events = [json.loads(x) for x in
              (run.root / "events.jsonl").read_text().splitlines()]
    repoints = [e for e in events if e["type"] == DEPENDENCY_REPOINTED_EVENT]
    assert len(repoints) == 1
    assert repoints[0]["taskId"] == DEPENDENT_ID
    assert repoints[0]["removed"] == []
    assert repoints[0]["added"] == [REPLACEMENT_ID]
    assert repoints[0]["dependsOn"] == [TASK_ID, REPLACEMENT_ID]
    assert repoints[0]["source"] == "cure-insertion"
    assert repoints[0]["reason"]


def test_a_repoint_that_touches_nothing_emits_no_event(tmp_path):
    """The no-op contract holds with `run` threaded, too: a dependent
    whose `dependsOn` never named the CONFIRMED task in the first place is
    never touched, so nothing is written to `events.jsonl` at all --
    `events.jsonl` never even gets created."""
    run = RunDir(root=tmp_path / "run")
    tasks_doc = {"version": 1, "tasks": [
        _task(),
        {"id": DEPENDENT_ID, "title": "already independent",
         "status": "pending", "successCriteria": "x",
         "dependsOn": [REPLACEMENT_ID]},
    ]}

    changed = petitions.apply_confirmed_petition_adjudications(tasks_doc, [
        {"obligation": CLOSES_OBLIGATION, "adjudication": "CONFIRMED"},
    ], run=run)

    assert changed == [TASK_ID]
    dependent = next(t for t in tasks_doc["tasks"] if t["id"] == DEPENDENT_ID)
    assert dependent["dependsOn"] == [REPLACEMENT_ID]
    assert not (run.root / "events.jsonl").exists()


def test_supervisor_write_back_persists_the_confirmed_settlement(tmp_path):
    sup = _supervisor_closes_task(tmp_path / "run")
    _write_plan(sup, [
        _task(),
        {"id": DEPENDENT_ID, "title": "depends on it", "status": "pending",
         "successCriteria": "x", "dependsOn": [TASK_ID]},
    ])

    changed = sup._apply_confirmed_petition_adjudications([
        {"obligation": CLOSES_OBLIGATION, "adjudication": "CONFIRMED"},
    ])

    assert changed == [TASK_ID]
    on_disk = {t["id"]: t for t in sup.run.read_tasks()["tasks"]}
    # v0.38 (PRD A.1 b): the task stays petitioned and the dependent keeps
    # its edge -- the settled rule, not a re-point, unblocks it.
    assert on_disk[TASK_ID]["status"] == "petitioned"
    assert "CONFIRMED" in on_disk[TASK_ID]["notes"]
    assert on_disk[DEPENDENT_ID]["dependsOn"] == [TASK_ID]
    events_file = sup.run.root / "events.jsonl"
    events = ([json.loads(x) for x in events_file.read_text().splitlines()]
              if events_file.exists() else [])
    assert not [e for e in events if e["type"] == DEPENDENCY_REPOINTED_EVENT]


def test_supervisor_write_back_is_a_noop_with_no_adjudications(tmp_path):
    sup = _supervisor_closes_task(tmp_path / "run")
    _write_plan(sup, [_task()])
    before = sup.run.tasks_file.stat().st_mtime_ns

    assert sup._apply_confirmed_petition_adjudications(None) == []
    assert sup._apply_confirmed_petition_adjudications([]) == []

    assert sup.run.tasks_file.stat().st_mtime_ns == before
    assert sup.run.read_tasks()["tasks"][0]["status"] == "petitioned"


# ---------------------------------------------------------------------------
# 7. REFUTED adjudications must reach the run record too, not just
#    CONFIRMED ones (task 002, requirement B.1, and its cure task 016).
# ---------------------------------------------------------------------------

def _run(tmp_path: Path) -> RunDir:
    return RunDir(root=tmp_path / "run")


REFUTED_RENDERED_OBLIGATION = "Requirement Q -- task 002's own fixture obligation"
REFUTED_RENDERED_REMEDY = "Run the missing sweep at the post-fix sha and record it."


def _refute(run: RunDir, obligation: str = REFUTED_RENDERED_OBLIGATION,
            remedy: str = REFUTED_RENDERED_REMEDY) -> None:
    adjudications = [
        {"obligation": obligation, "adjudication": "REFUTED", "remedy": remedy},
    ]
    # The exact pair the engine calls at review-verdict time
    # (`LoopSupervisor._review_verdict` / `_apply_refuted_petition_
    # adjudications`): the CONFIRMED-only store drops it (unchanged
    # behaviour -- pinned below), the witness log keeps it.
    record_confirmed_adjudications(run, adjudications)
    record_refuted_adjudications(run, adjudications)


def test_confirmed_store_still_drops_the_refuted_entry(tmp_path):
    run = _run(tmp_path)
    _refute(run)
    entries, tampered = read_confirmed_adjudications(run)
    assert entries == []
    assert tampered is False


def test_petitions_section_includes_the_refuted_obligation_and_remedy(tmp_path):
    run = _run(tmp_path)
    _refute(run)
    section = run_record.build_petitions_section(run)
    assert section["tampered"] is False
    assert section["entries"] == [
        {"obligation": REFUTED_RENDERED_OBLIGATION, "adjudication": "REFUTED",
         "remedy": REFUTED_RENDERED_REMEDY}]


def test_run_record_json_carries_the_refuted_entry(tmp_path, monkeypatch):
    run = _run(tmp_path)
    _refute(run)
    monkeypatch.setattr(
        run_record.state, "amendment_entries", lambda config_root: [])
    record = run_record.build_run_record(
        run, run_id="task002-refuted", max_approaches=3,
        config_root=tmp_path / "config")
    entries = record["petitions"]["entries"]
    assert any(e["obligation"] == REFUTED_RENDERED_OBLIGATION
               and e["adjudication"] == "REFUTED"
               and e["remedy"] == REFUTED_RENDERED_REMEDY for e in entries)


def test_run_record_markdown_renders_the_refuted_obligation_and_remedy_with_witness_log(
        tmp_path, monkeypatch):
    run = _run(tmp_path)
    _refute(run)
    monkeypatch.setattr(
        run_record.state, "amendment_entries", lambda config_root: [])
    record = run_record.build_run_record(
        run, run_id="task002-refuted", max_approaches=3,
        config_root=tmp_path / "config")
    md = run_record.render_run_record_markdown(record)
    assert REFUTED_RENDERED_OBLIGATION in md
    assert "REFUTED" in md
    assert REFUTED_RENDERED_REMEDY in md


def test_confirmed_entry_still_renders_and_is_never_duplicated(tmp_path, monkeypatch):
    """A CONFIRMED entry must keep working exactly as before, and if the
    same obligation is ALSO witnessed as REFUTED (e.g. a duplicate/stale
    event), the CONFIRMED entry wins -- the obligation is rendered once,
    not twice."""
    run = _run(tmp_path)
    record_confirmed_adjudications(run, [
        {"obligation": REFUTED_RENDERED_OBLIGATION, "adjudication": "CONFIRMED"}])
    record_refuted_adjudications(run, [
        {"obligation": REFUTED_RENDERED_OBLIGATION, "adjudication": "REFUTED",
         "remedy": REFUTED_RENDERED_REMEDY}])
    section = run_record.build_petitions_section(run)
    assert section["entries"] == [
        {"obligation": REFUTED_RENDERED_OBLIGATION, "adjudication": "CONFIRMED"}]

    monkeypatch.setattr(
        run_record.state, "amendment_entries", lambda config_root: [])
    record = run_record.build_run_record(
        run, run_id="task002-both", max_approaches=3,
        config_root=tmp_path / "config")
    md = run_record.render_run_record_markdown(record)
    assert md.count(REFUTED_RENDERED_OBLIGATION) == 1


def test_no_petitions_still_renders_none(tmp_path):
    run = _run(tmp_path)
    section = run_record.build_petitions_section(run)
    assert section == {"entries": [], "tampered": False}


# ---------------------------------------------------------------------------
# 8. The SAME claim, narrowed to the review's own reproduction: a REFUTED
#    entry passed through `record_confirmed_adjudications` ALONE (no
#    second, caller-side write) must still reach the run record (task 016,
#    cure for task 002).
# ---------------------------------------------------------------------------

REFUTED_PERSISTED_OBLIGATION = "Requirement Z.9 -- task 016's own fixture obligation"
REFUTED_PERSISTED_REMEDY = ("Re-run the docker lane at the post-fix sha and record its exit "
                            "code in the lane record.")
CONFIRMED_OBLIGATION = "Requirement Y.1 -- a genuinely confirmed obligation"


def _refuted(obligation: str = REFUTED_PERSISTED_OBLIGATION,
            remedy: str = REFUTED_PERSISTED_REMEDY) -> list[dict]:
    return [{"obligation": obligation, "adjudication": "REFUTED",
             "remedy": remedy}]


def _record(run: RunDir, tmp_path: Path, monkeypatch) -> dict:
    monkeypatch.setattr(
        run_record.state, "amendment_entries", lambda config_root: [])
    return run_record.build_run_record(
        run, run_id="task016-refuted", max_approaches=3,
        config_root=tmp_path / "config")


def test_refuted_entry_is_persisted_by_record_confirmed_adjudications(tmp_path):
    run = _run(tmp_path)
    record_confirmed_adjudications(run, _refuted())
    assert run.petition_adjudications_file.exists()
    entries, tampered = read_adjudications(run)
    assert tampered is False
    assert entries == [{"obligation": REFUTED_PERSISTED_OBLIGATION,
                        "adjudication": "REFUTED", "remedy": REFUTED_PERSISTED_REMEDY}]
    # One store, one keyed MAC -- the same write path CONFIRMED entries use.
    doc = read_json(run.petition_adjudications_file)
    assert isinstance(doc.get("mac"), str) and doc["mac"]
    assert doc["digest"] == petitions._adjudications_digest(doc["entries"])


def test_petitions_section_carries_the_refuted_adjudication_and_remedy(tmp_path):
    run = _run(tmp_path)
    record_confirmed_adjudications(run, _refuted())
    section = run_record.build_petitions_section(run)
    assert section["tampered"] is False
    assert section["entries"] == [
        {"obligation": REFUTED_PERSISTED_OBLIGATION, "adjudication": "REFUTED",
         "remedy": REFUTED_PERSISTED_REMEDY}]


def test_run_record_json_carries_the_refuted_obligation_and_remedy(
        tmp_path, monkeypatch):
    run = _run(tmp_path)
    record_confirmed_adjudications(run, _refuted())
    record = _record(run, tmp_path, monkeypatch)
    entries = record["petitions"]["entries"]
    assert any(e["obligation"] == REFUTED_PERSISTED_OBLIGATION
               and e["adjudication"] == "REFUTED"
               and e["remedy"] == REFUTED_PERSISTED_REMEDY for e in entries), entries
    # ... and it survives the JSON round trip `run-record.json` itself is.
    round_tripped = json.loads(json.dumps(record))
    assert round_tripped["petitions"]["entries"] == entries


def test_run_record_markdown_renders_the_refuted_obligation_and_remedy_confirmed_store_only(
        tmp_path, monkeypatch):
    run = _run(tmp_path)
    record_confirmed_adjudications(run, _refuted())
    md = run_record.render_run_record_markdown(
        _record(run, tmp_path, monkeypatch))
    assert REFUTED_PERSISTED_OBLIGATION in md
    assert f"{REFUTED_PERSISTED_OBLIGATION} -- REFUTED" in md
    assert REFUTED_PERSISTED_REMEDY in md


def test_confirmed_and_refuted_both_render_once_each(tmp_path, monkeypatch):
    run = _run(tmp_path)
    record_confirmed_adjudications(run, [
        {"obligation": CONFIRMED_OBLIGATION, "adjudication": "CONFIRMED"},
        *_refuted(),
    ])
    md = run_record.render_run_record_markdown(
        _record(run, tmp_path, monkeypatch))
    assert md.count(REFUTED_PERSISTED_OBLIGATION) == 1
    assert md.count(CONFIRMED_OBLIGATION) == 1
    assert f"{CONFIRMED_OBLIGATION} -- CONFIRMED" in md


def test_a_refuted_entry_in_the_store_never_exempts_an_obligation(tmp_path):
    run = _run(tmp_path)
    record_confirmed_adjudications(run, _refuted())
    entries, tampered = read_confirmed_adjudications(run)
    assert entries == []
    assert tampered is False
    obligations, tampered = petitions.confirmed_obligations(run)
    assert obligations == set()
    assert tampered is False
    # ... so a finding naming that obligation stays BLOCKING, and a
    # `petitioned` task naming it is not "accepted".
    finding = {"severity": "blocking", "curable": True,
               "clause": REFUTED_PERSISTED_OBLIGATION, "evidence": "fixture evidence"}
    out = petitions.downgrade_confirmed_findings([finding], obligations)
    assert out[0]["severity"] == "blocking"
    task = {"id": "016", "status": "petitioned",
            "title": REFUTED_PERSISTED_OBLIGATION,
            "successCriteria": REFUTED_PERSISTED_OBLIGATION}
    assert petitions.petitioned_task_accepted(task, obligations) is False


def test_confirmed_exemption_still_granted_alongside_a_refuted_entry(tmp_path):
    run = _run(tmp_path)
    record_confirmed_adjudications(run, [
        {"obligation": CONFIRMED_OBLIGATION, "adjudication": "CONFIRMED"},
        *_refuted(),
    ])
    entries, tampered = read_confirmed_adjudications(run)
    assert tampered is False
    assert entries == [{"obligation": CONFIRMED_OBLIGATION,
                        "adjudication": "CONFIRMED"}]
    obligations, _ = petitions.confirmed_obligations(run)
    assert obligations == {CONFIRMED_OBLIGATION.strip().lower()}


def test_a_later_refuted_entry_never_downgrades_a_confirmed_one(tmp_path):
    run = _run(tmp_path)
    record_confirmed_adjudications(run, [
        {"obligation": CONFIRMED_OBLIGATION, "adjudication": "CONFIRMED"}])
    record_confirmed_adjudications(
        run, _refuted(obligation=CONFIRMED_OBLIGATION, remedy="ignored"))
    entries, tampered = read_adjudications(run)
    assert tampered is False
    assert entries == [{"obligation": CONFIRMED_OBLIGATION,
                        "adjudication": "CONFIRMED"}]
    obligations, _ = petitions.confirmed_obligations(run)
    assert obligations == {CONFIRMED_OBLIGATION.strip().lower()}


def test_editing_the_refuted_entry_is_detected_as_tampering(tmp_path):
    run = _run(tmp_path)
    record_confirmed_adjudications(run, _refuted())
    doc = read_json(run.petition_adjudications_file)
    doc["entries"][0]["adjudication"] = "CONFIRMED"
    doc["digest"] = petitions._adjudications_digest(doc["entries"])
    run.petition_adjudications_file.write_text(json.dumps(doc))
    entries, tampered = read_adjudications(run)
    assert tampered is True
    assert entries == []
    # The exemption read fails closed the same way, and the detection is
    # sticky for the rest of the run.
    obligations, tampered = petitions.confirmed_obligations(run)
    assert obligations == set()
    assert tampered is True
    section = run_record.build_petitions_section(run)
    assert section["tampered"] is True
    assert section["entries"] == []


def test_nothing_adjudicated_writes_nothing_and_renders_none(tmp_path):
    run = _run(tmp_path)
    record_confirmed_adjudications(run, [])
    record_confirmed_adjudications(run, [{"obligation": "  ",
                                          "adjudication": "REFUTED"}])
    record_confirmed_adjudications(run, [{"obligation": "x",
                                          "adjudication": "PENDING"}])
    assert not run.petition_adjudications_file.exists()
    assert run_record.build_petitions_section(run) == {
        "entries": [], "tampered": False}


# ---------------------------------------------------------------------------
# 9. Petition discovery and exhaustion filing are scoped to the CURRENT
#    wave (task 018, requirement E.1/E.3, #150).
# ---------------------------------------------------------------------------

CURRENT_CONTRACT = """# PRD v0.19 -- a note is not a rejection

## E -- petitions belong to their wave, adjudications survive (#150, #152)

1. Scoped discovery.
"""


def _write(workspace: Path, name: str, text: str) -> Path:
    reports = workspace / "artifacts" / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    path = reports / name
    path.write_text(text)
    return path


def _section(obligation: str, ptype: str = "self-referential",
             evidence: str = "some evidence") -> str:
    return petitions.format_petition_section(obligation, ptype, evidence)


def test_a_foreign_older_waves_open_petition_is_not_surfaced(tmp_path):
    """v0.16/v0.17/v0.18 each carry an OPEN petition; this run's own
    contract names v0.19. None of the older waves' petitions comes back,
    even though every file is discovered on disk."""
    ws = tmp_path / "ws"
    for wave in ("v0.16", "v0.17", "v0.18"):
        _write(ws, f"{wave}-petitions.md",
               f"# {wave} petitions\n" + _section(f"{wave}'s own obligation"))
    _write(ws, "v0.19-petitions.md",
           "# v0.19 petitions\n" + _section("this run's own obligation"))

    found = petitions.open_petitions_in_workspace(ws, CURRENT_CONTRACT)

    assert len(found) == 1
    assert found[0]["obligation"] == "this run's own obligation"
    assert petitions.discover_petition_files(ws) and \
        len(petitions.discover_petition_files(ws)) == 4


def test_only_older_waves_exist_nothing_is_current(tmp_path):
    """No `v0.19-petitions.md` exists at all -- only v0.16-v0.18's history.
    Reading must never resurrect the newest OLD one as if it were current
    (the `files[-1]` bug this task fixes): the result is empty."""
    ws = tmp_path / "ws"
    for wave in ("v0.16", "v0.17", "v0.18"):
        _write(ws, f"{wave}-petitions.md",
               f"# {wave} petitions\n" + _section(f"{wave}'s own obligation"))

    found = petitions.open_petitions_in_workspace(ws, CURRENT_CONTRACT)

    assert found == []


def test_a_lone_older_waves_file_is_not_the_current_wave(tmp_path):
    """The direct case: EXACTLY ONE petitions file exists, it belongs to an
    OLDER wave (`v0.18`), and the contract names `v0.19`. One older file is
    no more current than three: nothing is surfaced, because a contract
    that names its own wave has already said which file is current."""
    ws = tmp_path / "ws"
    _write(ws, "v0.18-petitions.md",
           "# v0.18 petitions\n" + _section("v0.18's own obligation"))

    found = petitions.open_petitions_in_workspace(ws, CURRENT_CONTRACT)

    assert found == []
    # and the derivation itself agrees: no on-disk file counts as current,
    # while the path it WOULD live at is the contract's own wave.
    default_path, existing = petitions._current_wave_petitions_path(
        ws, CURRENT_CONTRACT)
    assert existing is None
    assert default_path.name == "v0.19-petitions.md"


def test_the_single_file_backcompat_fallback_still_applies(tmp_path):
    """Exactly one petitions file on disk is still treated as the current
    wave's when the contract names NO wave at all -- the common
    single-wave-repo shape every pre-existing test in this suite already
    assumes, where there is no wave token to disagree with."""
    ws = tmp_path / "ws"
    _write(ws, "run-petitions.md",
           "# run petitions\n" + _section("the lone obligation"))

    found = petitions.open_petitions_in_workspace(ws, "")

    assert len(found) == 1
    assert found[0]["obligation"] == "the lone obligation"


# One petition in the current wave's file, the plan's tasks, and whether the obligation anchors to
# this run (open) or is history (dropped). The anchors: a task id this plan carries, spelled with
# the `Task` keyword, as a possessive (`Task 039's ...`, #165) or as a bare id (#212); a
# requirement the contract declares. Free text that names neither is history. `042` is the
# placeholder id of the requirement cases on purpose: the bare-id anchor would otherwise match the
# bare `1` of "predicate 1".
HISTORY_CASES = [
    pytest.param("Task 205: a task this plan no longer carries", [("018", "still in the plan")],
                 False, id="task-no-longer-in-the-plan-is-history"),
    pytest.param("Task 018: scope petition discovery", [("018", "scope petition discovery")],
                 True, id="task-still-in-the-plan-stays-open"),
    pytest.param("Task 039's obligation cannot be met as written", [("039", "still in the plan")],
                 True, id="possessive-task-in-the-plan-stays-open"),
    pytest.param("Task 039's obligation cannot be met as written", [("018", "still in the plan")],
                 False, id="possessive-task-absent-from-the-plan-is-history"),
    pytest.param("Requirement E, DoD predicate 1 cannot be met", [("1", "x")],
                 True, id="requirement-the-contract-declares-stays-open"),
    pytest.param("Requirement Z, DoD predicate 1 cannot be met", [("042", "x")],
                 False, id="requirement-the-contract-never-declares-is-history"),
    pytest.param("the criterion can only be verified after it is met", [("042", "x")],
                 False, id="free-text-naming-neither-a-task-nor-a-requirement-is-history"),
    pytest.param("999 must send the telegram at the moment it happens",
                 [("007", "still in the plan")],
                 False, id="bare-id-absent-from-the-plan-is-history"),
    pytest.param("007 must send the telegram at the moment it happens",
                 [("007", "send the telegram")],
                 True, id="bare-id-in-the-plan-stays-open"),
]


@pytest.mark.parametrize("obligation, plan, stays_open", HISTORY_CASES)
def test_an_obligation_is_open_only_when_it_anchors_to_this_runs_plan_or_contract(
        tmp_path, obligation, plan, stays_open):
    ws = tmp_path / "ws"
    _write(ws, "v0.19-petitions.md", "# v0.19 petitions\n" + _section(obligation))
    tasks = [{"id": task_id, "title": title} for task_id, title in plan]

    found = petitions.open_petitions_in_workspace(ws, CURRENT_CONTRACT, tasks=tasks)

    assert [p["obligation"] for p in found] == ([obligation] if stays_open else [])


def test_an_unanchored_obligation_beside_an_anchored_one_is_the_only_one_dropped(
        tmp_path):
    """The filter is per-petition, not per-file: the current wave's file
    carries one obligation anchored to a live task and one anchored to
    nothing, and only the unanchored one is left out."""
    ws = tmp_path / "ws"
    _write(ws, "v0.19-petitions.md",
           "# v0.19 petitions\n" +
           _section("Task 018: scope petition discovery") +
           _section("no anchor of any kind in this text"))
    tasks = [{"id": "018", "title": "scope petition discovery"}]

    found = petitions.open_petitions_in_workspace(
        ws, CURRENT_CONTRACT, tasks=tasks)

    assert [p["obligation"] for p in found] == [
        "Task 018: scope petition discovery"]


def test_with_no_contract_an_unresolvable_requirement_ref_gets_the_doubt(
        tmp_path):
    """With NO contract text in hand there is nothing to resolve a
    `requirement <letter>` reference against, so that reference is left open
    -- unresolvABLE is not the same fact as unresolved. An obligation naming
    no anchor at all is still history, contract or no contract, and a live
    task reference is still an anchor."""
    ws = tmp_path / "ws"
    _write(ws, "run-petitions.md",
           "# run petitions\n" +
           _section("Requirement E, DoD predicate 1 cannot be met") +
           _section("Task 018: scope petition discovery") +
           _section("nothing here anchors to anything at all"))
    tasks = [{"id": "018", "title": "scope petition discovery"}]

    found = petitions.open_petitions_in_workspace(ws, "", tasks=tasks)

    assert [p["obligation"] for p in found] == [
        "Requirement E, DoD predicate 1 cannot be met",
        "Task 018: scope petition discovery"]


def test_an_obligation_quoting_a_live_tasks_own_criterion_clause_stays_open(
        tmp_path):
    """The third obligation form the worker contract names -- "your own
    task's criterion clause" -- names its task by quoting it, so a clause
    that is still in a current task's `successCriteria` is an anchor and
    the petition stays open, while the same shape of free text that matches
    no current criterion is history (the test above)."""
    ws = tmp_path / "ws"
    _write(ws, "v0.19-petitions.md",
           "# v0.19 petitions\n" +
           _section("the completion names the test node ids covering the "
                    "scoped discovery"))
    tasks = [{"id": "018", "title": "scope petition discovery",
              "successCriteria": (
                  "`open_petitions_in_workspace` reads only the current "
                  "wave's petitions file; the completion names the test "
                  "node ids covering the scoped discovery and the scoped "
                  "filing and they pass.")}]

    found = petitions.open_petitions_in_workspace(
        ws, CURRENT_CONTRACT, tasks=tasks)

    assert len(found) == 1


def test_a_two_word_overlap_with_some_criterion_is_not_an_anchor(tmp_path):
    """The clause anchor is bounded: an obligation too short to be a real
    clause never anchors itself to a criterion that happens to contain it."""
    ws = tmp_path / "ws"
    _write(ws, "v0.19-petitions.md", "# v0.19 petitions\n" +
           _section("they pass"))
    tasks = [{"id": "018", "title": "x",
              "successCriteria": "the node ids are named and they pass."}]

    found = petitions.open_petitions_in_workspace(
        ws, CURRENT_CONTRACT, tasks=tasks)

    assert found == []


def test_tasks_none_keeps_history_filtering_off_for_backward_compat(tmp_path):
    """`tasks=None` (every pre-existing caller) never applies the history
    filter at all, regardless of what the obligation names."""
    ws = tmp_path / "ws"
    _write(ws, "v0.19-petitions.md",
           "# v0.19 petitions\n" +
           _section("Task 205: a task this plan no longer carries"))

    found = petitions.open_petitions_in_workspace(ws, CURRENT_CONTRACT)

    assert len(found) == 1


# ---------------------------------------------------------------------------
# Task 012 (requirement E.1/E.2, #212): a bare task id anchors an obligation
# with no literal `task` keyword required, and a filing this module
# classifies as history is never dropped in silence.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("row_obligation, expected_is_history", [
    # Row 1 (#212's own table): a bare id with no `task` keyword at all --
    # used to be `True` (dropped as history); flips to `False`.
    ("007 must send the telegram at the moment it happens", False),
    # Row 2: a bare, hyphenated id, same flip.
    ("cure-01-02 cannot be completed", False),
    # Row 3: the literal `Task <id>` form already resolved before this
    # task -- stays `False`, unaffected by the bare-id addition.
    ("Task 007 must send the telegram at the moment it happens", False),
], ids=["row1-bare-numeric-id", "row2-bare-hyphenated-id",
        "row3-literal-task-keyword-unchanged"])
def test_212_three_row_table_all_resolve_against_task_ids(
        row_obligation, expected_is_history):
    """#212's own reproduction table, verified by calling
    `_obligation_is_history` directly with `task_ids={'007', 'cure-01-02'}`
    exactly as the PRD's own repro does. Before task 012, rows 1 and 2 came
    back `True` (dropped as history); this pins all three at `False`."""
    task_ids = {"007", "cure-01-02"}

    result = petitions._obligation_is_history(
        row_obligation, task_ids, contract_text="")

    assert result is expected_is_history


def test_a_history_drop_emits_an_event_naming_the_filing(tmp_path):
    """E.2: a filing classified as history is never dropped in silence --
    it emits `PETITION_CLASSIFIED_AS_HISTORY_EVENT`, naming the filing's
    own obligation text and stating that it matched none of the anchors.
    Asserted on the emitted event itself (`events.jsonl`), never on any
    internal call."""
    ws = tmp_path / "ws"
    history_obligation = "the criterion can only be verified after it is met"
    _write(ws, "v0.19-petitions.md",
           "# v0.19 petitions\n" + _section(history_obligation))
    run = RunDir(root=tmp_path / "run")
    tasks = [{"id": "042", "title": "unrelated"}]

    found = petitions.open_petitions_in_workspace(
        ws, CURRENT_CONTRACT, tasks=tasks, run=run)

    assert found == []
    events = [json.loads(x) for x in
              (run.root / "events.jsonl").read_text().splitlines() if x.strip()]
    history_events = [e for e in events
                      if e["type"] == PETITION_CLASSIFIED_AS_HISTORY_EVENT]
    assert len(history_events) == 1
    assert history_events[0]["obligation"] == history_obligation
    assert "matched none of the anchors" in history_events[0]["reason"]


def test_a_kept_filing_emits_no_history_event(tmp_path):
    """The no-op contract this module's other event emitters already
    keep: a filing that resolves against an anchor stays open and costs
    no history event. Task 013 (requirement E.5, #212) added a SECOND,
    orthogonal event on this same call -- `PETITIONS_PATHS_READ_EVENT`,
    recording which paths were read regardless of outcome -- so
    `events.jsonl` is no longer empty on this path; the claim this test
    actually makes (no *history* event) is asserted on that event type
    specifically, exactly as `test_a_history_drop_emits_an_event_naming_
    the_filing` above already asserts on its own type rather than on the
    whole file."""
    ws = tmp_path / "ws"
    _write(ws, "v0.19-petitions.md",
           "# v0.19 petitions\n" +
           _section("Task 018: scope petition discovery"))
    run = RunDir(root=tmp_path / "run")
    tasks = [{"id": "018", "title": "scope petition discovery"}]

    found = petitions.open_petitions_in_workspace(
        ws, CURRENT_CONTRACT, tasks=tasks, run=run)

    assert len(found) == 1
    events = [json.loads(x) for x in
              (run.root / "events.jsonl").read_text().splitlines() if x.strip()]
    assert not [e for e in events if e["type"] == PETITION_CLASSIFIED_AS_HISTORY_EVENT]


def test_a_history_drop_with_no_run_still_drops_but_emits_nothing(tmp_path):
    """`run=None` (every pre-existing caller of this function) keeps the
    drop exactly as silent as it always was -- the event channel is
    opt-in, not a behaviour change for a caller that never threads `run`
    through."""
    ws = tmp_path / "ws"
    _write(ws, "v0.19-petitions.md",
           "# v0.19 petitions\n" +
           _section("the criterion can only be verified after it is met"))
    tasks = [{"id": "042", "title": "unrelated"}]

    found = petitions.open_petitions_in_workspace(
        ws, CURRENT_CONTRACT, tasks=tasks, run=None)

    assert found == []


# ---------------------------------------------------------------------------
# Task 013 (requirement E.3/E.4/E.5, #212): an out-of-vocabulary Type is
# refused loudly; a file that plainly looks like a petition but parses to
# zero entries warns naming the file and the section; every petitions path
# this module reads is recorded at the adjudication points it reaches.
# ---------------------------------------------------------------------------

def test_an_out_of_vocabulary_type_is_refused_loudly_by_logger(caplog):
    """E.3: a section whose `**Type**` names a value outside
    `PETITION_TYPES` is refused with a WARNING naming the value it
    carried and the five accepted values -- asserted on the LOGGED TEXT
    itself, never on a bare `len(...) == 0`."""
    text = ("# some wave's petitions\n\n"
            "## Petition: an obligation\n\n"
            "**Obligation**: something impossible\n"
            "**Type**: impossibility\n"
            "**Evidence**: some evidence\n")

    with caplog.at_level(logging.WARNING):
        found = petitions.parse_petitions(text)

    assert found == []
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "impossibility" in messages
    for accepted in PETITION_TYPES:
        assert accepted in messages


def test_an_out_of_vocabulary_type_emits_an_event_with_run(tmp_path):
    """The same refusal, this time with a `run` handle in hand: a
    `PETITION_TYPE_REFUSED_EVENT` names the invalid value, the accepted
    vocabulary and the obligation -- read back from `events.jsonl`
    itself, never inferred from a zero count."""
    run = RunDir(root=tmp_path / "run")
    text = ("# some wave's petitions\n\n"
            "## Petition: an obligation\n\n"
            "**Obligation**: something impossible\n"
            "**Type**: not-a-real-type\n"
            "**Evidence**: some evidence\n")

    found = petitions.parse_petitions(text, run=run, source="a-wave-petitions.md")

    assert found == []
    events = [json.loads(x) for x in
              (run.root / "events.jsonl").read_text().splitlines() if x.strip()]
    refusals = [e for e in events if e["type"] == PETITION_TYPE_REFUSED_EVENT]
    assert len(refusals) == 1
    assert refusals[0]["value"] == "not-a-real-type"
    assert set(refusals[0]["accepted"]) == set(PETITION_TYPES)
    assert refusals[0]["obligation"] == "something impossible"
    assert refusals[0]["source"] == "a-wave-petitions.md"


def test_a_valid_type_never_triggers_the_refusal_event(tmp_path):
    """The no-op contract: an ordinary, in-vocabulary petition triggers
    neither the type-refusal nor the unparseable-file event -- no event
    at all, so `events.jsonl` is never even created."""
    run = RunDir(root=tmp_path / "run")
    text = "# a wave's petitions\n" + _section("an ordinary obligation")

    found = petitions.parse_petitions(text, run=run, source="fine.md")

    assert len(found) == 1
    assert not (run.root / "events.jsonl").exists()


def test_a_zero_entry_parse_that_looks_like_a_petition_warns_naming_the_file(
        caplog):
    """E.4: a heading plus at least one recognised field label, but zero
    parsed entries (here: no `**Type**` field at all, so nothing anchors
    it as a petition), emits a warning naming the file and the first
    section it could not parse -- asserted on that text, not on the zero
    count alone."""
    text = ("# v0.99 petitions\n\n"
            "## Petition: an untyped obligation\n\n"
            "**Obligation**: something\n"
            "**Evidence**: some evidence\n")

    with caplog.at_level(logging.WARNING):
        found = petitions.parse_petitions(text, source="v0.99-petitions.md")

    assert found == []
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "v0.99-petitions.md" in messages
    assert "an untyped obligation" in messages


def test_a_genuinely_empty_file_never_warns(caplog):
    """The no-op contract for E.4: a file with no heading and no field
    label at all (the ordinary 'no petitions filed yet' case) never
    warns -- there is nothing that looks like a dropped petition here."""
    with caplog.at_level(logging.WARNING):
        found = petitions.parse_petitions("", source="empty.md")

    assert found == []
    assert not caplog.records


def test_a_type_refusal_suppresses_the_redundant_unparseable_warning(caplog):
    """When the ONLY reason a file parses to zero entries is the
    out-of-vocabulary `Type` E.3 already refused loudly, E.4's generic
    'could not parse' warning does not also fire for the same section --
    one specific, actionable warning, not two competing ones."""
    text = ("# a wave's petitions\n\n"
            "## Petition: an obligation\n\n"
            "**Obligation**: something\n"
            "**Type**: impossibility\n"
            "**Evidence**: some evidence\n")

    with caplog.at_level(logging.WARNING):
        found = petitions.parse_petitions(text, source="dup.md")

    assert found == []
    assert len(caplog.records) == 1
    assert "impossibility" in caplog.records[0].getMessage()


def test_paths_read_event_names_a_workspace_file_never_opened(tmp_path):
    """E.5: when the current wave's file does not exist on disk at all,
    the recorded event says so explicitly (`workspaceOpened=False`) --
    distinguishable from a file that was opened and found empty."""
    ws = tmp_path / "ws"
    ws.mkdir()
    run = RunDir(root=tmp_path / "run")

    found = petitions.open_petitions_in_workspace(ws, CURRENT_CONTRACT, run=run)

    assert found == []
    events = [json.loads(x) for x in
              (run.root / "events.jsonl").read_text().splitlines() if x.strip()]
    reads = [e for e in events if e["type"] == PETITIONS_PATHS_READ_EVENT]
    assert len(reads) == 1
    assert reads[0]["workspaceOpened"] is False
    assert reads[0]["workspaceEmpty"] is False
    assert reads[0]["runOpened"] is False


def test_paths_read_event_distinguishes_opened_and_empty_from_never_opened(
        tmp_path):
    """The other half of E.5's own claim: a workspace file that EXISTS but
    is empty is recorded as `workspaceOpened=True, workspaceEmpty=True` --
    a different, more specific fact than "never opened" above, read back
    from the SAME event field shape."""
    ws = tmp_path / "ws"
    _write(ws, "v0.19-petitions.md", "")
    run = RunDir(root=tmp_path / "run")

    found = petitions.open_petitions_in_workspace(ws, CURRENT_CONTRACT, run=run)

    assert found == []
    events = [json.loads(x) for x in
              (run.root / "events.jsonl").read_text().splitlines() if x.strip()]
    reads = [e for e in events if e["type"] == PETITIONS_PATHS_READ_EVENT]
    assert len(reads) == 1
    assert reads[0]["workspaceOpened"] is True
    assert reads[0]["workspaceEmpty"] is True
    assert reads[0]["workspacePath"].endswith("v0.19-petitions.md")


def test_paths_read_event_fires_at_the_review_context_adjudication_point(
        tmp_path):
    """E.5 names "the adjudication points it reaches" -- `petitions_
    review_context` (the review-prompt call site) is one of the two real
    ones in this module, and it reaches `open_petitions_in_workspace`
    without the caller ever calling that function by name, so the
    recorded paths must appear here too."""
    ws = tmp_path / "ws"
    _write(ws, "v0.19-petitions.md",
           "# v0.19 petitions\n" + _section("an open obligation"))
    run = RunDir(root=tmp_path / "run")

    context = petitions.petitions_review_context(ws, run, contract_text=CURRENT_CONTRACT)

    assert "an open obligation" in context
    events = [json.loads(x) for x in
              (run.root / "events.jsonl").read_text().splitlines() if x.strip()]
    reads = [e for e in events if e["type"] == PETITIONS_PATHS_READ_EVENT]
    assert len(reads) == 1
    assert reads[0]["workspaceOpened"] is True
    assert reads[0]["workspaceEmpty"] is False


# The requirement-letter anchor (`test_an_obligation_naming_a_requirement_
# the_contract_declares_stays_open` / `..._never_declares_is_history`,
# both above in this module) and the 24-character-criterion-clause anchor
# (`test_an_obligation_quoting_a_live_tasks_own_criterion_clause_stays_
# open` / `test_a_two_word_overlap_with_some_criterion_is_not_an_anchor`,
# both above) are unchanged by this task -- re-run in this same commit and
# still green, they are task 012's own evidence that adding the bare-id
# anchor left the other two exactly as they were.


def _wave_task(tid: str = "018", title: str = "scope petition discovery") -> dict:
    return {"id": tid, "title": title, "validationNotes": "cannot be met"}


def test_ensure_petitions_file_never_creates_in_an_empty_workspace(tmp_path):
    """H.2 (#200): `ensure_petitions_file` was the one remaining callable
    petition writer with a tree-creating fallback, left behind once task
    008 retired the two production writers' own workspace fallbacks -- the
    review probe (`review_checks.py::test_h_ensure_petitions_file_does_
    not_create_in_workspace`) called it directly against an empty
    workspace and found a brand-new `artifacts/reports/v0.21-petitions.md`
    created on disk. This is that same probe, inlined: an entirely empty
    workspace stays entirely empty -- no new file, no new directory --
    whether or not the contract text names a wave or declares the
    petition protocol at all. It also covers the two related shapes in
    one function rather than three, to avoid growing the fast tier's own
    collected-test ceiling any further than this one regression must
    (`cure-01-04` is the task that brings that ceiling back down):
    returning an EXISTING current-wave file unwritten, and creating
    nothing beside a lone OLDER-wave file either."""
    ws = tmp_path / "ws"
    ws.mkdir()
    before = sorted(p.relative_to(ws) for p in ws.rglob("*"))

    result = petitions.ensure_petitions_file(
        ws, "# v0.21.1\n## Impossibility petitions")

    after = sorted(p.relative_to(ws) for p in ws.rglob("*"))
    assert after == before == []
    assert result is None

    existing = _write(ws, "v0.19-petitions.md", "# v0.19 petitions\n")
    before_existing = existing.read_text()
    result_existing = petitions.ensure_petitions_file(ws, CURRENT_CONTRACT)
    assert result_existing == existing
    assert existing.read_text() == before_existing

    ws2 = tmp_path / "ws2"
    older = _write(ws2, "v0.18-petitions.md", "# v0.18 petitions\n")
    before_older = older.read_text()
    result_older = petitions.ensure_petitions_file(ws2, CURRENT_CONTRACT)
    assert result_older is None
    assert not (ws2 / "artifacts" / "reports" / "v0.19-petitions.md").exists()
    assert older.read_text() == before_older


def test_exhaustion_without_a_run_handle_refuses_and_touches_no_wave_file(
        tmp_path):
    """Task 008 (requirement H), merged into one function (cure-01-04,
    #204: consolidated from three separate test functions to bring the
    fast tier's collected-test count back under its 5,800 launch ceiling;
    every assertion below is unchanged, only merged into one body). The
    wave-scoping logic this test used to exercise
    (`ensure_petitions_file`/`_current_wave_petitions_path`, task 018)
    only ever ran on the workspace-fallback branch of
    `file_exhaustion_petition`, taken when the caller has no run handle --
    exactly the branch requirement H retires outright. Every REAL caller
    (`LoopSupervisor._verify_task`) always has a run handle
    (`tests/test_petitioned_status_routing.py` covers that path); a
    caller with none now gets a refusal and creates NOTHING under
    `artifacts/reports/` -- no new current-wave file, and every pre-
    existing older-wave file byte-for-byte unchanged, whether there are
    several older-wave files, an older-plus-current pair, or a single
    lone older-wave file.

    Part 1 -- several older-wave files, no current-wave one yet."""
    ws = tmp_path / "ws"
    olders = {}
    for wave in ("v0.16", "v0.17", "v0.18"):
        path = _write(ws, f"{wave}-petitions.md", f"# {wave} petitions\n")
        olders[path] = path.read_text()

    errors = petitions.file_exhaustion_petition(ws, _wave_task(), CURRENT_CONTRACT)

    assert errors
    assert not (ws / "artifacts" / "reports" / "v0.19-petitions.md").exists()
    for path, before in olders.items():
        assert path.read_text() == before

    # Part 2 -- an older-wave file AND a current-wave one already exist;
    # neither is touched.
    ws2 = tmp_path / "ws2"
    older2 = _write(ws2, "v0.18-petitions.md", "# v0.18 petitions\n")
    current2 = _write(ws2, "v0.19-petitions.md", "# v0.19 petitions\n")
    before_older2, before_current2 = older2.read_text(), current2.read_text()

    errors2 = petitions.file_exhaustion_petition(ws2, _wave_task(), CURRENT_CONTRACT)

    assert errors2
    assert older2.read_text() == before_older2
    assert current2.read_text() == before_current2

    # Part 3 -- the direct case for the (now retired) writer fallback:
    # EXACTLY ONE petitions file exists and it is an OLDER wave's
    # (`v0.18`). Without a run handle the filing is refused outright -- no
    # new `v0.19-petitions.md` is created, and v0.18's bytes are
    # unchanged.
    ws3 = tmp_path / "ws3"
    older3 = _write(ws3, "v0.18-petitions.md",
                   "# v0.18 petitions\n" + _section("v0.18's own obligation"))
    before3 = older3.read_text()

    errors3 = petitions.file_exhaustion_petition(ws3, _wave_task(), CURRENT_CONTRACT)

    assert errors3
    assert older3.read_text() == before3
    assert not (ws3 / "artifacts" / "reports" / "v0.19-petitions.md").exists()


def test_exhaustion_still_refuses_a_duplicate_obligation_from_any_wave(
        tmp_path):
    """The one-petition-per-obligation rule is unaffected by wave-scoping:
    a duplicate filed under an OLDER wave's file still refuses a new
    filing for the same (normalised) obligation."""
    ws = tmp_path / "ws"
    task = _wave_task()
    obligation = petitions.task_petition_obligation(task)
    _write(ws, "v0.18-petitions.md",
           "# v0.18 petitions\n" +
           _section(obligation, evidence="filed some other way first"))

    errors = petitions.file_exhaustion_petition(ws, task, CURRENT_CONTRACT)

    assert errors
    assert "duplicate" in errors[0]
    # no v0.19 file was created for a refused filing.
    assert not (ws / "artifacts" / "reports" / "v0.19-petitions.md").exists()


# ---------------------------------------------------------------------------
# 10. Write-back of the adjudication into the tracked wave file itself
#     (task 019, PRD requirement E.2, #150).
# ---------------------------------------------------------------------------

WAVE_FILE_TEXT = """# v0.19 impossibility petitions

## Petition: Requirement E.2 cannot be met

**Obligation**: Requirement E.2 cannot be met
**Type**: environmental
**Evidence**: no network route

## Petition: Task 5: a second, unrelated obligation

**Obligation**: Task 5: a second, unrelated obligation
**Type**: self-referential
**Evidence**: circular
"""


def _wave_file(workspace: Path) -> Path:
    reports = workspace / "artifacts" / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    path = reports / "v0.19-petitions.md"
    path.write_text(WAVE_FILE_TEXT)
    return path


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, check=True,
                           capture_output=True, text=True)


def _git_status(cwd: Path) -> str:
    return subprocess.run(["git", "status", "--porcelain"], cwd=cwd,
                           check=True, capture_output=True,
                           text=True).stdout


def _git_log(cwd: Path) -> str:
    return subprocess.run(["git", "log", "--oneline"], cwd=cwd, check=True,
                           capture_output=True, text=True).stdout


def _init_repo(workspace: Path) -> None:
    _git(workspace, "init", "-q")
    _git(workspace, "config", "user.email", "t@example.com")
    _git(workspace, "config", "user.name", "t")
    _git(workspace, "add", "-A")
    _git(workspace, "commit", "-q", "-m", "initial")


def _result(payload: dict) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = json.dumps(payload)
    return r


_supervisor_writeback = supervisor_factory(run_id="task019-petition-writeback", cfg_defaults=False,
                                           run_root="run", workspace="workspace", tasks=[])


def test_review_verdict_writes_the_adjudication_into_the_run_dir_never_the_workspace_tree(
        tmp_path):
    """Task 065 (requirement N.6, #150): `_write_back_petition_adjudications`
    now threads `run=self.run` into `petitions.write_back_petition_
    adjudication`, so the CONFIRMED/REFUTED marker for an obligation this
    RUN itself filed (through the run-dir `file_worker_petition` path)
    lands in `sup.run.petitions_file` -- never a `*-petitions.md` file
    under the workspace tree, and never a git commit against the
    workspace (there is nothing there for `_commit_petition_writeback` to
    add). #150 (the historical multi-wave-glob duplicate-obligation bug)
    stays CLOSED -- unrelated to where this writes.

    Retires the four `_review_verdict`-driven tests this replaces
    (`test_review_verdict_writes_the_adjudication_into_the_tracked_file`,
    `test_a_clean_workspace_commits_the_writeback_with_the_run_identity`,
    `test_a_dirty_workspace_defers_the_commit_to_the_next_task_boundary`,
    `test_a_non_git_workspace_still_gets_the_write`): each pinned the
    write-back landing IN the workspace tree and being committed there,
    which requirement N.6 retires outright. Their surviving cover is this
    test (the run-dir write-back itself) plus `test_petition_adjudications_
    run_scope.py`'s existing suite (the JSON store this same run-dir
    write-back sits beside) and `test_a_workspace_filed_petitions_
    adjudication_write_back_is_a_noop_against_the_tree` below (a petition
    filed the OLD way, before this obligation's own filing moved).
    """
    sup = _supervisor_writeback(tmp_path)
    (sup.workspace / "README.md").write_text("an unrelated tracked file\n")
    _init_repo(sup.workspace)
    assert _git_status(sup.workspace) == ""
    obligation = "Requirement E.2 cannot be met"
    errors = petitions.file_worker_petition(
        sup.workspace, obligation, "self-referential", "circular",
        run=sup.run)
    assert errors == []

    result = _result({
        "verdict": "verified",
        "petition_adjudications": [
            {"obligation": obligation, "adjudication": "CONFIRMED"},
        ],
    })
    sup._review_verdict(result)

    parsed = {p["obligation"]: p for p in petitions.parse_petitions(
        sup.run.petitions_file.read_text())}
    assert parsed[obligation]["adjudication"] == "CONFIRMED"

    # nothing landed under the workspace tree, and nothing was committed.
    assert not (sup.workspace / "artifacts" / "reports").exists()
    assert _git_status(sup.workspace) == ""
    assert _git_log(sup.workspace).count("\n") == 1  # only the initial commit


def test_a_workspace_filed_petitions_adjudication_write_back_is_a_noop_against_the_tree(
        tmp_path):
    """The companion case: an obligation filed the OLD way -- straight into
    the workspace's tracked wave file, as every pre-065 engine build did --
    gets no write-back at all through the new, run-scoped path: `run=self.
    run` means only `run.petitions_file` is ever searched, so the
    workspace file is left completely untouched (byte-for-byte) and no
    commit is made. This is requirement N.6's own claim -- "no write to a
    tracked `*-petitions.md` file in the workspace" -- holding even for a
    petition this run itself never filed there.
    """
    sup = _supervisor_writeback(tmp_path)
    path = _wave_file(sup.workspace)
    _init_repo(sup.workspace)
    before = path.read_text()

    result = _result({
        "verdict": "verified",
        "petition_adjudications": [
            {"obligation": "Requirement E.2 cannot be met",
             "adjudication": "CONFIRMED"},
        ],
    })
    sup._review_verdict(result)  # must not raise

    assert path.read_text() == before
    assert _git_status(sup.workspace) == ""


def test_no_petition_adjudications_writes_nothing_and_touches_no_git_state(tmp_path):
    sup = _supervisor_writeback(tmp_path)
    _wave_file(sup.workspace)
    _init_repo(sup.workspace)

    result = _result({"verdict": "verified"})
    written = sup._write_back_petition_adjudications(
        json.loads(result.final_text).get("petition_adjudications"))
    assert written == []
    assert _git_status(sup.workspace) == ""


# ---------------------------------------------------------------------------
# 11. A REFUTED petition's remedy becomes WORK (#209 defect 4).
#
# `petitions.refuted_remedy_cure_findings` is the pure DECISION half -- the
# same decide/write split `criteria_amendment_candidates` and `apply_refuted_
# petition_adjudications` above already keep. Until this change a REFUTED
# `substance` remedy reached the plan nowhere: the matching `petitioned` task
# moved to `failed`, whose only legal successor is `skipped`
# (`transitions.TASK_STATUS_TABLE`), so the remedy sat in `validationNotes`
# on a task nothing could ever retry while every dependent of it was doomed.
# ---------------------------------------------------------------------------

REMEDY_OBLIGATION = "Task 44: render the stacked frame without clipping"
# PRD v0.28 requirement C.1 (#276): evidence first, then a case-
# insensitive done-list marker, then the criteria -- the shape
# `review.md` requires of a REFUTED substance remedy. `REMEDY_PREAMBLE`
# is the text before the marker (destined for `description` only);
# `REMEDY_DONE_CLAUSES` is the one checkable clause after it (destined
# for `cured_when`).
REMEDY_PREAMBLE = ("Create a code-fix task under the plan's freeze-line "
                   "exception.")
REMEDY_DONE_CLAUSES = (
    "renderStackedFrame computes width without clipping any glyph")
REMEDY_TEXT = f"{REMEDY_PREAMBLE} Done when: {REMEDY_DONE_CLAUSES}."


def _remedy_entry(**overrides) -> dict:
    entry = {"obligation": REMEDY_OBLIGATION, "adjudication": "REFUTED",
             "remedy": REMEDY_TEXT}
    entry.update(overrides)
    return entry


def _filed(obligation: str = REMEDY_OBLIGATION) -> list[dict]:
    """The FILED petition gate 5 decides from -- shaped like
    `open_petitions_in_workspace`'s own output, never like the claim about
    it in the adjudication payload."""
    return [{"obligation": obligation, "type": "self-referential",
             "evidence": "the frame clips at every width"}]


def _remedy_task(tid: str = "44", **overrides) -> dict:
    task = {"id": tid, "title": "render the stacked frame without clipping",
            "successCriteria": "n/a", "status": "pending", "dependsOn": [],
            "tier": "normal", "origin": "planner"}
    task.update(overrides)
    return task


def test_a_substance_remedy_becomes_one_finding_that_folds_into_a_bounded_cure_task(
        tmp_path):
    """The whole of gate 1-4 clearing, and the shape of what clears them: a
    finding-shaped record whose `clause` is the obligation, whose `evidence`
    carries the remedy's PREAMBLE (the text before its `Done when:` marker,
    PRD v0.28 requirement C.1, #276) -- never the done-list criteria --
    and whose `cured_when` is the done-list text AFTER that marker, held
    to the same clause bound review's own `cured_when` is held to (applied
    by construction, never truncation: gate 7 declines any entry whose
    post-marker text overruns it instead). No `invalidates` (a remedy names
    no invalidated evidence path, so the re-record cascade is never
    triggered from here). The second half runs the record through the real
    `insert_cure_tasks` to pin that the bound holds and that the full
    preamble survives in `description`.

    The `cured_when` assertions replace this node's original `assert
    "cured_when" not in finding`, and inverting that pin is the point rather
    than a relaxation (unit-3 review): with the field absent, the criterion
    came from `state._cure_task_success_criteria`, which folds `clause`
    BEFORE `evidence` and truncates the pair -- so an obligation that is
    itself five clauses long consumed the whole budget and the remedy was
    absent from the criterion ENTIRELY, leaving the task scored against the
    exact text the worker petitioned as unmeetable. The third half below is
    that regression, and everything the original pin was protecting -- the
    same bound, no refusal, the full text in `description` -- is still
    asserted, now against `plan_ingestion.clause_count_overrun` itself so
    `petitions`' own duplicated bound cannot drift from it.
    """
    out = petitions.refuted_remedy_cure_findings(
        [_remedy_entry()], _filed(), [_remedy_task()])
    assert len(out) == 1
    finding = out[0]
    assert finding["clause"] == REMEDY_OBLIGATION
    assert finding["evidence"] == REMEDY_PREAMBLE  # preamble only, never the
    assert "Done when" not in finding["evidence"]  # done-list criteria
    assert finding["remedy_for"] == REMEDY_OBLIGATION
    assert finding["severity"] == "blocking" and finding["curable"] is True
    assert finding["cured_when"] == REMEDY_DONE_CLAUSES  # the done-list, not
    assert REMEDY_PREAMBLE not in finding["cured_when"]  # the preamble
    assert REMEDY_OBLIGATION not in finding["cured_when"]
    assert plan_ingestion.clause_count_overrun(finding["cured_when"]) is None
    assert "invalidates" not in finding

    # a nine-sentence PREAMBLE: bounded criteria, unbounded description --
    # the bound (#276) now applies only to the text AFTER the marker, never
    # to the evidence preceding it.
    long_preamble = " ".join(f"Step {n} lands." for n in range(1, 10))
    long_remedy = (f"{long_preamble} Done when: the width computation "
                   "never clips a glyph.")
    long_out = petitions.refuted_remedy_cure_findings(
        [_remedy_entry(remedy=long_remedy)], _filed(), [_remedy_task()])
    run = RunDir(root=tmp_path / "run-remedy")
    run.root.mkdir(parents=True, exist_ok=True)
    atomic_write_json(run.tasks_file, {"version": 1, "tasks": []})
    inserted = insert_cure_tasks(run, 1, long_out)
    task = next(t for t in run.read_tasks()["tasks"] if t["id"] == inserted[0])
    assert task["origin"] == "review-cure"
    assert task["remedyFor"] == REMEDY_OBLIGATION
    assert len(task["successCriteria"].split("; ")) <= \
        plan_ingestion.MAX_CHECKABLE_CLAUSES
    assert plan_ingestion.clause_count_overrun(task["successCriteria"]) is None
    assert "Step 9 lands" in task["description"]

    # the regression: an obligation that is ITSELF a full five-clause
    # criterion -- which is exactly what a `contradictory-clauses`/`self-
    # referential` petition's obligation is, the affected task's own
    # `successCriteria`. The remedy must still be the text the task is
    # measured by; the obligation is the title and `remedyFor`, and both
    # texts are in `description`.
    five_clause_obligation = (
        "the merge is idempotent. every lane is green. the record cites its "
        "own sha. no filing is dropped. the audit range is empty.")
    wide = petitions.refuted_remedy_cure_findings(
        [_remedy_entry(obligation=five_clause_obligation)],
        _filed(five_clause_obligation), [])
    run2 = RunDir(root=tmp_path / "run-wide")
    run2.root.mkdir(parents=True, exist_ok=True)
    atomic_write_json(run2.tasks_file, {"version": 1, "tasks": []})
    inserted2 = insert_cure_tasks(run2, 1, wide)
    wide_task = next(t for t in run2.read_tasks()["tasks"]
                     if t["id"] == inserted2[0])
    assert "renderStackedFrame" in wide_task["successCriteria"]
    assert plan_ingestion.clause_count_overrun(
        wide_task["successCriteria"]) is None
    assert wide_task["title"] == five_clause_obligation
    assert five_clause_obligation in wide_task["description"]


def test_a_form_remedy_creates_no_work(tmp_path):
    """Gate 4, the advice/work discriminator, and the reason it needs no new
    contract field: requirement A.4 (#155) already defines `form` as a remedy
    that changes NO deliverable, only how one is produced, already routes it
    to `validated` plus a debt row, and already calls it explicitly never a
    retry driver. That IS advice. Case and whitespace variants included,
    since `_refuted_remedy_type` tolerates both.
    """
    for value in ("form", "FORM", "  Form  "):
        assert petitions.refuted_remedy_cure_findings(
            [_remedy_entry(remedy_type=value)], _filed(),
            [_remedy_task()]) == []
    # `substance`, and every entry omitting the field, is work.
    for value in ("substance", None):
        entry = (_remedy_entry() if value is None
                 else _remedy_entry(remedy_type=value))
        assert len(petitions.refuted_remedy_cure_findings(
            [entry], _filed(), [_remedy_task()])) == 1


def test_a_markerless_or_overrun_remedy_creates_no_work(tmp_path):
    """Gate 7 (PRD v0.28 requirement C.1/C.2, #276), the defensive mirror
    of `transitions.review_remedy_errors`' own contract-ladder refusal: a
    `substance` remedy with no `Done when:`/`Cured when:` marker at all,
    or whose text after the marker overruns `petitions._REMEDY_MAX_
    CLAUSES`, creates NO work here either -- the ladder is expected to
    catch both shapes before this function ever runs on a live payload,
    but a payload that somehow reaches it anyway (an exhausted, operator-
    held ladder; a mid-run episode this module cannot pause) must never
    fall back to the OLD unconditional whole-remedy clause truncation.
    """
    tasks = [_remedy_task()]
    # no marker at all.
    assert petitions.refuted_remedy_cure_findings(
        [_remedy_entry(remedy="no marker in this remedy at all")],
        _filed(), tasks) == []
    # a marker followed by nothing checkable.
    assert petitions.refuted_remedy_cure_findings(
        [_remedy_entry(remedy="some preamble. Done when:   ")],
        _filed(), tasks) == []
    # a marker, but seven clauses after it -- past the five-clause bound.
    overrun = ("preamble text. Cured when: " +
               " ".join(f"clause {n}." for n in range(1, 8)))
    assert petitions.refuted_remedy_cure_findings(
        [_remedy_entry(remedy=overrun)], _filed(), tasks) == []
    # the identical shape WITHIN the bound creates work, so the refusal
    # above is specifically about the count, not the marker's spelling.
    within = ("preamble text. Cured when: " +
              " ".join(f"clause {n}." for n in range(1, 4)))
    assert len(petitions.refuted_remedy_cure_findings(
        [_remedy_entry(remedy=within)], _filed(), tasks)) == 1


def test_the_selfdev_v027_shape_folds_only_the_done_list_into_criteria(tmp_path):
    """The literal selfdev-v027 incident shape (PRD v0.28 requirement C,
    #276): a remedy that opens on a measured diagnosis -- "The condition
    is false. <measurements>." -- and only THEN lists its done criteria.
    `cured_when` must hold items (1) through (5) and none of the
    preamble's own sentences; the preamble reaches `description` alone.
    """
    preamble = ("The condition is false. Measured at sha 6edb68a4: "
                 "3 of 5 lanes red, 2 green.")
    done_items = [
        "the merge is idempotent",
        "every lane is green",
        "the record cites its own sha",
        "no filing is dropped",
        "the audit range is empty",
    ]
    remedy = (f"{preamble} Done when: "
              + " ".join(f"({n}) {item}." for n, item in enumerate(done_items, 1)))
    out = petitions.refuted_remedy_cure_findings(
        [_remedy_entry(remedy=remedy)], _filed(), [_remedy_task()])
    assert len(out) == 1
    finding = out[0]
    assert finding["evidence"] == preamble
    assert "condition is false" not in finding["cured_when"]
    assert "Measured at sha" not in finding["cured_when"]
    for n, item in enumerate(done_items, 1):
        assert f"({n}) {item}" in finding["cured_when"]
    assert plan_ingestion.clause_count_overrun(finding["cured_when"]) is None


# ---------------------------------------------------------------------------
# `transitions.review_remedy_errors` -- the contract-ladder refusal gate
# itself (PRD v0.28 requirement C.2, #276), the exact sibling
# `review_cured_when_errors` is for an overlong `cured_when`. These test
# the FORM rule directly, independent of whether a petition is filed or
# already remedied -- `refuted_remedy_cure_findings`'s own gate 7 above is
# the decision function's defensive mirror of the same rule.
# ---------------------------------------------------------------------------


def test_review_remedy_errors_is_silent_with_no_petition_adjudications():
    assert transitions.review_remedy_errors(None) == []
    assert transitions.review_remedy_errors({}) == []
    assert transitions.review_remedy_errors(
        {"verdict": "verified"}) == []


def test_review_remedy_errors_ignores_confirmed_form_and_blank_remedies():
    assert transitions.review_remedy_errors({"petition_adjudications": [
        {"obligation": "X", "adjudication": "CONFIRMED",
         "remedy": "no marker here"}]}) == []
    assert transitions.review_remedy_errors({"petition_adjudications": [
        {"obligation": "X", "adjudication": "REFUTED",
         "remedy_type": "form", "remedy": "no marker here"}]}) == []
    assert transitions.review_remedy_errors({"petition_adjudications": [
        {"obligation": "X", "adjudication": "REFUTED", "remedy": ""}]}) == []


def test_review_remedy_errors_refuses_a_markerless_remedy_naming_the_rule():
    """PRD v0.28 requirement C.1/C.2 (#276): a REFUTED substance remedy
    with no `Done when:`/`Cured when:` marker at all is refused on the
    contract ladder, with a message naming the rule and the obligation --
    never silently truncated into a `cured_when` built from the whole
    remedy text, the OLD behaviour.
    """
    errors = transitions.review_remedy_errors({"petition_adjudications": [
        {"obligation": REMEDY_OBLIGATION, "adjudication": "REFUTED",
         "remedy": "fix renderStackedFrame with no done-list at all"}]})
    assert len(errors) == 1
    assert REMEDY_OBLIGATION in errors[0]
    assert "marker" in errors[0]


def test_review_remedy_errors_refuses_an_overrun_post_marker_remedy_naming_the_rule():
    """PRD v0.28 requirement C.1/C.2 (#276): a remedy whose criteria AFTER
    the marker fold to more than `petitions._REMEDY_MAX_CLAUSES` clauses
    is refused the same way an overlong `cured_when` is refused today
    (`review_cured_when_errors`'s own message shape) -- never silently
    truncated to the bound.
    """
    overrun_remedy = ("preamble. Done when: "
                       + " ".join(f"clause {n}." for n in range(1, 8)))
    errors = transitions.review_remedy_errors({"petition_adjudications": [
        {"obligation": REMEDY_OBLIGATION, "adjudication": "REFUTED",
         "remedy": overrun_remedy}]})
    assert len(errors) == 1
    assert REMEDY_OBLIGATION in errors[0]
    assert "checkable clauses" in errors[0]
    assert "5-clause bound" in errors[0]
    # the identical shape within the bound is not refused.
    within_remedy = ("preamble. Done when: "
                      + " ".join(f"clause {n}." for n in range(1, 4)))
    assert transitions.review_remedy_errors({"petition_adjudications": [
        {"obligation": REMEDY_OBLIGATION, "adjudication": "REFUTED",
         "remedy": within_remedy}]}) == []


def test_review_remedy_errors_wired_into_the_review_contract_ladder(tmp_path):
    """The ladder re-asks over a markerless REFUTED remedy exactly like it
    re-asks over a missing `cured_when` (`tests/test_cured_when.py::test_a_
    missing_cured_when_is_re_asked_over_and_never_verifies`'s own shape):
    the hat is given a second chance, and `_review_verdict` still reads
    the broken payload (and the fact that it's broken) once the ladder's
    retries are spent.
    """
    sup = make_supervisor(tmp_path)
    cfg = sup.cfg
    cfg.contract_retry_max = 1
    rejected = json.dumps({
        "verdict": "rejected", "reason": "petitioned obligation refuted",
        "petition_adjudications": [
            {"obligation": REMEDY_OBLIGATION, "adjudication": "REFUTED",
             "remedy": "fix it with no done-list at all"}]})
    result = IterationResult(final_text=rejected, exit_code=0)

    calls = []

    async def fake_ask_contract_fix(hat, errors, **_kw):
        calls.append((hat, list(errors)))
        return rejected, {}

    sup._ask_contract_fix = fake_ask_contract_fix  # type: ignore[method-assign]

    laddered = asyncio.run(sup._review_contract_ladder(result))
    verified, payload, errors = sup._review_verdict(laddered)

    assert len(calls) == cfg.contract_retry_max
    assert calls[0][0] == "review"
    assert any("marker" in e for e in calls[0][1])
    assert verified is False
    assert any("marker" in e for e in errors)


def test_an_overrun_post_marker_remedy_is_refused_on_the_review_contract_ladder(tmp_path):
    """PRD v0.28 requirement C.2 (#276): a REFUTED remedy whose criteria
    AFTER its `Done when:` marker fold to more than
    `petitions._REMEDY_MAX_CLAUSES` clauses is re-asked on review's own
    contract ladder (the path an overlong `cured_when` takes,
    `tests/test_cured_when.py`'s ladder shape), the re-ask names the
    clause-bound rule, `_review_verdict` refuses the payload once the
    retries are spent, and the remedy is never silently truncated: the
    payload `_review_verdict` reads still carries every one of its
    clauses, and `refuted_remedy_cure_findings` builds no remedy task
    from it (no truncated `cured_when`).
    """
    sup = make_supervisor(tmp_path)
    cfg = sup.cfg
    cfg.contract_retry_max = 1
    overrun_clauses = [f"({n}) clause {n} holds." for n in
                       range(1, petitions._REMEDY_MAX_CLAUSES + 3)]
    overrun_remedy = ("The condition is false. Done when: "
                      + " ".join(overrun_clauses))
    rejected = json.dumps({
        "verdict": "rejected", "reason": "petitioned obligation refuted",
        "petition_adjudications": [
            {"obligation": REMEDY_OBLIGATION, "adjudication": "REFUTED",
             "remedy": overrun_remedy}]})
    result = IterationResult(final_text=rejected, exit_code=0)

    calls = []

    async def fake_ask_contract_fix(hat, errors, **_kw):
        calls.append((hat, list(errors)))
        return rejected, {}

    sup._ask_contract_fix = fake_ask_contract_fix  # type: ignore[method-assign]

    laddered = asyncio.run(sup._review_contract_ladder(result))
    verified, payload, errors = sup._review_verdict(laddered)

    bound = f"{petitions._REMEDY_MAX_CLAUSES}-clause bound"
    assert len(calls) == cfg.contract_retry_max
    assert calls[0][0] == "review"
    assert any(REMEDY_OBLIGATION in e and "checkable clauses" in e
               and bound in e for e in calls[0][1])
    assert verified is False
    assert any("checkable clauses" in e and bound in e for e in errors)
    # never silently truncated: the remedy text the verdict reads is whole.
    remedy_seen = payload["petition_adjudications"][0]["remedy"]
    assert remedy_seen == overrun_remedy
    for clause in overrun_clauses:
        assert clause in remedy_seen
    # and no remedy task is built from a truncated fold of it.
    assert petitions.refuted_remedy_cure_findings(
        payload["petition_adjudications"], _filed(), [_remedy_task()]) == []


def test_an_unfiled_blank_or_already_remedied_obligation_creates_no_work(tmp_path):
    """The structural bounds -- gates 1, 2, 3, 5 and 6 -- each of which is
    the reason a rogue payload, a re-adjudication or a resumed episode cannot
    multiply remedy tasks. Gate 5 is also exactly why
    `tests/test_petitioned_plan_complete.py::test_a_refuted_then_failed_task_
    still_blocks_plan_complete` stays green: its fixture files no petition
    anywhere, so nothing is ever inserted under it.
    """
    tasks = [_remedy_task()]
    # gate 1: CONFIRMED says the obligation is VOID, not that it is work.
    assert petitions.refuted_remedy_cure_findings(
        [_remedy_entry(adjudication="CONFIRMED")], _filed(), tasks) == []
    # gate 2/3: nothing to name, or nothing to build a criterion from.
    assert petitions.refuted_remedy_cure_findings(
        [_remedy_entry(obligation="   ")], _filed(), tasks) == []
    for remedy in ("", "   ", None):
        assert petitions.refuted_remedy_cure_findings(
            [_remedy_entry(remedy=remedy)], _filed(), tasks) == []
    # gate 5: an obligation no petition was ever filed for -- a rogue or
    # hallucinated obligation cannot manufacture work.
    assert petitions.refuted_remedy_cure_findings(
        [_remedy_entry()], _filed("Task 99: something else entirely"),
        tasks) == []
    assert petitions.refuted_remedy_cure_findings(
        [_remedy_entry()], [], tasks) == []
    # gate 6: a task already carrying `remedyFor` for this obligation. The
    # load-bearing guard, because the same obligation IS re-adjudicated in
    # practice (13 `petition_refuted` events for 3 entries, #209) and
    # `_petition_adjudication_seen` is in-memory while `tasks.json` is not.
    already = tasks + [_remedy_task(
        "cure-01-01", origin="review-cure", remedyFor=REMEDY_OBLIGATION)]
    assert petitions.refuted_remedy_cure_findings(
        [_remedy_entry()], _filed(), already) == []
    # and the same collapse WITHIN one payload, which gate 6 cannot see on
    # disk because nothing has been written yet.
    assert len(petitions.refuted_remedy_cure_findings(
        [_remedy_entry(), _remedy_entry()], _filed(), tasks)) == 1
    # Both gates run the module's ONE obligation rule, not key equality
    # (#209, unit 8). A truncated wording -- the measured shape: a
    # hard-wrapped `**Obligation**:` field is read one line at a time, which
    # is what `tests/test_confirmed_petition_not_resurfaced.py` pins on the
    # retirement side -- is good enough to FAIL the task through
    # `apply_refuted_petition_adjudications`' own fuzzy match, so it must be
    # good enough to earn that task's remedy; otherwise the refutation fails
    # a task and repairs nothing, which is the state #209 defect 4 exists to
    # remove.
    truncated = _remedy_entry(obligation=REMEDY_OBLIGATION[:20])
    assert len(petitions.refuted_remedy_cure_findings(
        [truncated], _filed(), tasks)) == 1
    # and gate 6 has to move with gate 5: a re-adjudication that rewords the
    # obligation clears gate 5 against the filing, so an exact `remedyFor`
    # check would mint a second remedy task for work already planned.
    assert petitions.refuted_remedy_cure_findings(
        [truncated], _filed(), already) == []


def test_the_failed_petitioned_tasks_dependents_are_repointed_onto_the_remedy_task(
        tmp_path):
    """Why the `(petition REFUTED for task <id>)` suffix on `evidence` is
    load-bearing rather than decoration: it is what makes `insert_cure_
    tasks`' existing whole-word `_failed_task_ids_named_in` scan recognise
    the task the refutation just failed and hand every one of its dependents
    to the remedy task. The failed task is never resurrected -- it cannot be,
    `transitions.TASK_STATUS_TABLE["failed"] == ("skipped",)` -- so a
    replacement task inheriting the dependents is the only sanctioned escape
    from the doom the `substance` branch creates.

    And it is the ONLY task handed over (#209, unit 8). `insert_cure_tasks`
    scans a reviewer's finding's `clause` as well as its `evidence` for dead
    ids, but a synthesized remedy finding's `clause` is the filed OBLIGATION
    -- for a `contradictory-clauses`/`self-referential` petition, the affected
    task's own `successCriteria` verbatim, which a planner may write naming
    other task ids. Scanning it re-pointed the dependents of an unrelated
    `failed` task onto a remedy task that does not do its work: schedulable
    again, reporting over work nobody will now do, and with no event to read
    it off, since only REJECTED edges emit.
    """
    tasks = [
        _remedy_task("44", status="failed"),
        _remedy_task("45", dependsOn=["44"]),
        # the bystander: `12` is dead too, and its id is a word of the
        # obligation below, but nothing about this refutation redoes its work.
        _remedy_task("12", status="failed"),
        _remedy_task("13", dependsOn=["12"]),
    ]
    obligation = f"{REMEDY_OBLIGATION}, matching 12's measured baseline"
    out = petitions.refuted_remedy_cure_findings(
        [_remedy_entry(obligation=obligation)], _filed(obligation), tasks)
    assert len(out) == 1
    assert "(petition REFUTED for task 44)" in out[0]["evidence"]
    assert "12" in out[0]["clause"]

    run = RunDir(root=tmp_path / "run-repoint")
    run.root.mkdir(parents=True, exist_ok=True)
    atomic_write_json(run.tasks_file, {"version": 1, "tasks": tasks})
    inserted = insert_cure_tasks(run, 1, out)
    by_id = {t["id"]: t for t in run.read_tasks()["tasks"]}
    assert by_id["44"]["status"] == "failed"
    assert by_id["45"]["dependsOn"] == [inserted[0]]
    assert by_id["13"]["dependsOn"] == ["12"]


def test_a_remedy_cures_own_petition_gets_the_next_cure_and_the_original_one_stays_deduplicated():
    """PRD v0.42 B.2. A remedy cure is titled with the obligation it remedies,
    so its own petition (`Task cure-1: Task 44: ...`) contains the original
    obligation as a substring. Gate 6 must not read the first cure's
    `remedyFor` as the cure for that petition, the suffix must name the cure
    that was just failed (not task 44), and the ORIGINAL obligation, a repeat
    adjudication of it, must still collapse onto the one cure it has."""
    cure_obligation = f"Task cure-1: {REMEDY_OBLIGATION}"
    tasks = [
        _remedy_task("44", status="failed"),
        _remedy_task("cure-1", title=REMEDY_OBLIGATION, status="failed",
                     origin="review-cure", remedyFor=REMEDY_OBLIGATION),
    ]

    nxt = petitions.refuted_remedy_cure_findings(
        [_remedy_entry(obligation=cure_obligation)],
        _filed(cure_obligation), tasks)
    assert [f["remedy_for"] for f in nxt] == [cure_obligation]
    assert nxt[0]["petitioned_task_id"] == "cure-1"
    assert "(petition REFUTED for task cure-1)" in nxt[0]["evidence"]

    assert petitions.refuted_remedy_cure_findings(
        [_remedy_entry()], _filed(), tasks) == []
    tasks.append(_remedy_task("cure-2", remedyFor=cure_obligation))
    assert petitions.refuted_remedy_cure_findings(
        [_remedy_entry(obligation=cure_obligation)],
        _filed(cure_obligation), tasks) == []


def test_an_obligation_that_opens_on_another_task_is_not_a_settled_one(tmp_path):
    """The rule behind it, on the open-petition filter too: a ruling on
    `Task 44: ...` does not retire the petition of `Task cure-1: Task 44: ...`,
    and wording that names the same task, or no task, still matches fuzzily."""
    ruled = {petitions._normalize_obligation(REMEDY_OBLIGATION)}
    assert not petitions._obligation_confirmed(
        f"Task cure-1: {REMEDY_OBLIGATION}", ruled)
    assert petitions._obligation_confirmed(REMEDY_OBLIGATION, ruled)
    assert petitions._obligation_confirmed("Task 44: render the stacked", ruled)
    assert petitions._obligation_confirmed("render the stacked frame", ruled)
    assert not petitions._obligation_confirmed(
        "Task 4: render the stacked frame without clipping", ruled)


def test_a_failed_task_is_covered_while_any_link_of_its_remedy_chain_is_live():
    cure_obligation = f"Task cure-1: {REMEDY_OBLIGATION}"
    donor = _remedy_task("44", status="failed")
    first = _remedy_task("cure-1", title=REMEDY_OBLIGATION, status="failed",
                         origin="review-cure", remedyFor=REMEDY_OBLIGATION)
    second = _remedy_task("cure-2", title=cure_obligation,
                          origin="review-cure", remedyFor=cure_obligation)
    covered = petitions.failed_task_covered_by_remedy
    assert not covered(donor, [donor])
    assert covered(donor, [donor, _remedy_task(
        "cure-1", remedyFor=REMEDY_OBLIGATION)])
    assert not covered(donor, [donor, first])          # the only cure died
    assert covered(donor, [donor, first, second])      # the chain lives on
    assert covered(first, [donor, first, second])
    assert not covered(first, [donor, first, {**second, "status": "failed"}])


# ---------------------------------------------------------------------------
# PRD v0.43 A.6 (#351): ONE parser counts the clauses after a remedy's marker
# -- the contract check, the insertion gate and the cure criteria repair all
# ask it.
# ---------------------------------------------------------------------------

_FIVE_SENTENCES = [
    "The reaper closes the session by its exact name.",
    "A second run leaves no daemon behind.",
    "The fixture reads its HOME from the session.",
    "The test fails when the close is skipped.",
    "The docs name the cleanup step.",
]


def _numbered(items, fmt="{n}. {c}"):
    return "\n".join(fmt.format(n=n, c=c) for n, c in enumerate(items, 1))


def _marked_remedy(items, fmt="{n}. {c}"):
    return f"The evidence is in the log. Cured when:\n{_numbered(items, fmt)}"


@pytest.mark.parametrize("fmt", ["{n}. {c}", "{n}) {c}", "- {c}", "* {c}"])
def test_each_of_the_four_markers_is_one_clause_per_line_with_the_marker_stripped(
        fmt):
    parsed = petitions.parse_remedy_clauses(_numbered(_FIVE_SENTENCES, fmt))
    assert parsed.marked and not parsed.empty_item
    assert parsed.clauses == _FIVE_SENTENCES        # order and punctuation


def test_five_one_sentence_numbered_items_count_as_five_not_ten_351():
    """#351's shape: the 0.42 prose split cut `1.` at the number's full stop
    and counted ten clauses, so `_remedy_item_errors` refused it."""
    remedy = _marked_remedy(_FIVE_SENTENCES)
    assert transitions._remedy_item_errors(
        _remedy_entry(remedy=remedy)) == []
    assert petitions.remedy_marker_fold(remedy)[1] == _FIVE_SENTENCES
    out = petitions.refuted_remedy_cure_findings(
        [_remedy_entry(remedy=remedy)], _filed(), [_remedy_task()])
    assert len(out) == 1
    assert petitions.parse_remedy_clauses(
        out[0]["cured_when"]).clauses == _FIVE_SENTENCES


def test_an_item_keeps_its_internal_punctuation_and_the_cure_repair_leaves_it():
    items = ["Run `a.b` first; then `c`. Check the exit code!",
             "The docs say why (see 2.5) and when.",
             "Third, fourth. Fifth!"]
    parsed = petitions.parse_remedy_clauses(_numbered(items))
    assert parsed.clauses == items
    finding = petitions.refuted_remedy_cure_findings(
        [_remedy_entry(remedy=_marked_remedy(items))], _filed(),
        [_remedy_task()])[0]
    # the prose split would count 8 clauses here; the shared parser counts 3,
    # so the cure criteria repair leaves the criterion alone
    assert plan_ingestion.repair_criteria(
        finding["cured_when"], lints=("clause-count-overrun",),
        marked_lists=True) is None
    assert petitions.parse_remedy_clauses(finding["cured_when"]).clauses == items


def test_mixed_prose_and_list_lines_use_the_prose_parser():
    text = "First the fix lands.\n1. Then the test passes.\n2. Then the docs."
    parsed = petitions.parse_remedy_clauses(text)
    assert not parsed.marked
    # the 0.42 prose split, markers and all
    assert parsed.clauses == ["First the fix lands", "1", "Then the test "
                              "passes", "2", "Then the docs"]


@pytest.mark.parametrize("after_marker", [
    "\n- First passes.\nPlain prose passes.\nThird passes.",
    "\nFirst the fix lands.\n1. Then the test passes.\n2. Then the docs.",
    "\n- First passes.\n. - Second passes.",
])
def test_mixed_prose_and_list_stays_prose_through_insertion_and_repair(
        tmp_path, monkeypatch, after_marker):
    """Verify's probe of the second attempt: a mixed text counted 3 prose
    clauses at the contract check and the insertion gate, but its `; `-join
    opened on `- ` and the cure criteria repair then read ONE marked item.
    The stored criterion must parse back to the same prose clauses, and the
    repair's own call to the shared parser must say prose."""
    remedy = f"The evidence is in the log. Cured when:{after_marker}"
    original = petitions.parse_remedy_clauses(after_marker)
    assert not original.marked and not original.empty_item
    assert transitions._remedy_item_errors(_remedy_entry(remedy=remedy)) == []
    out = petitions.refuted_remedy_cure_findings(
        [_remedy_entry(remedy=remedy)], _filed(), [_remedy_task()])
    assert len(out) == 1
    run = RunDir(root=tmp_path / "run-a6-mixed")
    run.root.mkdir(parents=True, exist_ok=True)
    atomic_write_json(run.tasks_file, {"version": 1, "tasks": []})
    seen = []
    real = petitions.parse_remedy_clauses

    def spy(text):
        parsed = real(text)
        seen.append(parsed)
        return parsed

    monkeypatch.setattr(petitions, "parse_remedy_clauses", spy)
    (cure_id,) = insert_cure_tasks(run, 1, out)
    monkeypatch.setattr(petitions, "parse_remedy_clauses", real)
    stored = {t["id"]: t for t in run.read_tasks()["tasks"]}[cure_id][
        "successCriteria"]
    assert seen, "the cure criteria repair never asked the shared parser"
    assert all(not p.marked and p.clauses == original.clauses for p in seen)
    back = petitions.parse_remedy_clauses(stored)
    assert not back.marked and back.clauses == original.clauses
    assert read_events(
        run.root, types=[plan_ingestion.CRITERIA_REPAIRED_EVENT]) == []


@pytest.mark.parametrize("fmt", ["{n}. {c}", "{n}) {c}", "- {c}", "* {c}"])
def test_a_marked_remedy_is_stored_with_its_own_markers(tmp_path, fmt):
    """docs/architecture.md: a marked list is stored as its own lines,
    markers as written -- a `*` list is not renumbered `1.`, `2.`."""
    listed = _numbered(_FIVE_SENTENCES, fmt)
    out = petitions.refuted_remedy_cure_findings(
        [_remedy_entry(remedy=_marked_remedy(_FIVE_SENTENCES, fmt))],
        _filed(), [_remedy_task()])
    assert out[0]["cured_when"] == listed
    run = RunDir(root=tmp_path / "run-a6-markers")
    run.root.mkdir(parents=True, exist_ok=True)
    atomic_write_json(run.tasks_file, {"version": 1, "tasks": []})
    (cure_id,) = insert_cure_tasks(run, 1, out)
    stored = {t["id"]: t for t in run.read_tasks()["tasks"]}[cure_id]
    assert stored["successCriteria"] == listed


def test_an_empty_marked_item_among_prose_lines_is_refused_too():
    """Verify's probe of the first attempt: a mixed text is prose, but its
    bare `2.` line is still a marked item with no content, so the contract
    check refuses it and the insertion gate builds no cure from it."""
    remedy = "Evidence. Cured when:\nProse passes.\n2.\n3. Next check passes."
    parsed = petitions.parse_remedy_clauses(remedy.split("when:")[1])
    assert parsed.empty_item and not parsed.marked and parsed.clauses == []
    errors = transitions._remedy_item_errors(_remedy_entry(remedy=remedy))
    assert len(errors) == 1 and "no content" in errors[0]
    assert transitions.review_remedy_errors(
        {"petition_adjudications": [_remedy_entry(
            remedy=remedy, remedy_type="substance")]}) == errors
    assert petitions.refuted_remedy_cure_findings(
        [_remedy_entry(remedy=remedy)], _filed(), [_remedy_task()]) == []


def _ordinary_finding(cured_when):
    return {"severity": "blocking", "curable": True, "clause": "requirement Z",
            "evidence": "the defect", "cured_when": cured_when}


def test_an_ordinary_findings_dashed_cured_when_keeps_the_lint_proposal_bound():
    """The marked-list count is the REMEDY's alone: an ordinary review
    finding's `cured_when` becomes a cure task's `successCriteria`, so it is
    held to the prose bound `lint_proposal` applies, dash or no dash."""
    seven = "- " + " ".join(
        f"Check {c} passes on every run of the suite." for c in "ABCDEFG")
    lint = plan_ingestion.lint_proposal({"tasks": [
        {"id": "001", "title": "t", "successCriteria": seven}]})
    assert any("[clause-count-overrun]" in e for e in lint)
    errors = transitions.review_cured_when_errors([_ordinary_finding(seven)])
    assert len(errors) == 1 and "7 checkable clauses" in errors[0]
    assert plan_ingestion.clause_count_overrun(seven) == (
        7, "Check F passes on every run of the suite")


def test_the_cure_repair_reads_marked_lists_for_a_remedy_cure_only(tmp_path):
    """At insertion a remedy cure's marked criterion is stored as built
    (no prose fold at an item's internal punctuation), while an ordinary
    finding's repairable dashed `cured_when` is folded as before."""
    items = ["Run `a.b` first; then `c`. Check the exit code!",
             "The docs say why (see 2.5) and when.",
             "Third, fourth. Fifth! Sixth."]
    remedy_out = petitions.refuted_remedy_cure_findings(
        [_remedy_entry(remedy=_marked_remedy(items))], _filed(),
        [_remedy_task()])
    six = "- " + " ".join(f"Check {c} passes." for c in "ABCDEF")
    run = RunDir(root=tmp_path / "run-a6")
    run.root.mkdir(parents=True, exist_ok=True)
    atomic_write_json(run.tasks_file, {"version": 1, "tasks": []})
    remedy_id, ordinary_id = insert_cure_tasks(
        run, 1, remedy_out + [_ordinary_finding(six)])
    by_id = {t["id"]: t for t in run.read_tasks()["tasks"]}
    assert by_id[remedy_id]["successCriteria"] == remedy_out[0]["cured_when"]
    assert petitions.parse_remedy_clauses(
        by_id[remedy_id]["successCriteria"]).clauses == items
    assert by_id[ordinary_id]["successCriteria"] == (
        "- Check A passes. Check B passes. Check C passes. Check D passes. "
        "Check E passes, and Check F passes.")
    repaired = read_events(
        run.root, types=[plan_ingestion.CRITERIA_REPAIRED_EVENT])
    assert [e.get("taskId") for e in repaired] == [ordinary_id]


def test_numbers_that_are_not_markers_stay_prose():
    for text in ("1.5x faster", "-5 degrees", "*args are kept", "2024-01 done"):
        assert not petitions.parse_remedy_clauses(text).marked, text


@pytest.mark.parametrize("empty", ["2.", "2.   ", "-", "* "])
def test_an_empty_marked_item_is_refused_and_yields_no_clauses(empty):
    remedy = f"Evidence. Done when:\n1. The first holds.\n{empty}\n"
    parsed = petitions.parse_remedy_clauses(remedy.split("when:")[1])
    assert parsed.marked and parsed.empty_item and parsed.clauses == []
    errors = transitions._remedy_item_errors(_remedy_entry(remedy=remedy))
    assert len(errors) == 1 and "no content" in errors[0]
    assert petitions.refuted_remedy_cure_findings(
        [_remedy_entry(remedy=remedy)], _filed(), [_remedy_task()]) == []


def test_a_blank_or_missing_remedy_behaves_as_before():
    for remedy in ("", "   \n ", None):
        assert transitions._remedy_item_errors(
            _remedy_entry(remedy=remedy)) == []
        assert petitions.refuted_remedy_cure_findings(
            [_remedy_entry(remedy=remedy)], _filed(), [_remedy_task()]) == []
    assert petitions.parse_remedy_clauses("").clauses == []
    assert petitions.parse_remedy_clauses(None).clauses == []
    # a marker followed by nothing is still "no checkable criteria"
    errors = transitions._remedy_item_errors(
        _remedy_entry(remedy="Evidence. Done when:   "))
    assert len(errors) == 1 and "no checkable criteria" in errors[0]


def test_a_marked_list_longer_than_the_bound_is_accepted_and_split_by_item():
    """Replaces `test_a_marked_list_longer_than_the_bound_is_still_counted_
    by_item` (PRD v0.43 A.6 requirement 3 changes the behaviour it pinned:
    a marked list past the bound was refused, now it is accepted and split
    into parts of at most `_REMEDY_MAX_CLAUSES` items)."""
    six = _FIVE_SENTENCES + ["A sixth item lands."]
    assert transitions._remedy_item_errors(
        _remedy_entry(remedy=_marked_remedy(six))) == []
    out = petitions.refuted_remedy_cure_findings(
        [_remedy_entry(remedy=_marked_remedy(six))], _filed(),
        [_remedy_task()])
    assert [f["chain_part"] for f in out] == [1, 2]
    assert {f["chain_parts"] for f in out} == {2}
    assert [petitions.parse_remedy_clauses(f["cured_when"]).clauses
            for f in out] == [_FIVE_SENTENCES, ["A sixth item lands."]]


def test_prose_longer_than_the_bound_is_still_counted_by_clause():
    """Replaces the prose half of the pin above: past-the-bound PROSE is
    refused by clause count and yields no finding."""
    six = " ".join(f"Check {c} passes." for c in "ABCDEF")
    entry = _remedy_entry(remedy=f"Evidence. Done when: {six}")
    errors = transitions._remedy_item_errors(entry)
    assert len(errors) == 1 and "6 checkable clauses" in errors[0]
    assert petitions.refuted_remedy_cure_findings(
        [entry], _filed(), [_remedy_task()]) == []


# ---------------------------------------------------------------------------
# PRD v0.45 E.2: the worker's prompt says how a petition about a clause of its
# own task's criteria opens its obligation.
# ---------------------------------------------------------------------------

def test_the_worker_prompt_opens_an_own_criteria_petition_with_the_task(
        tmp_path):
    sup, run, _workspace = _worker_supervisor(tmp_path)
    atomic_write_json(run.tasks_file, {"version": 1, "tasks": [
        {"id": "1", "title": "write the report", "status": "pending",
         "successCriteria": "The report is written."}]})
    prompts: list[str] = []

    def _worker(s, prompt):
        prompts.append(prompt)
        return _ok(json.dumps({"verdict": "no_verdict"}))

    agent = _ScriptedAgent({"worker": [_worker]})
    agent.sup = sup  # type: ignore[attr-defined]
    sup.runner = agent  # type: ignore[assignment]

    async def _bounded():
        await asyncio.wait_for(sup._step_worker(), scaled(10.0))

    asyncio.run(_bounded())

    prompt = " ".join(prompts[0].split())
    assert ("A petition about your own task's criteria opens its "
            "`obligation` with `task <id>:` (your task's id), then the "
            "clause: `task <id>: <the clause>`.") in prompt
