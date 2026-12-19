"""v0.41 B.1 / B.2: the `resolver` hat -- registration, lineup fallback,
provisioning, caps, the prompt and its inputs, and the one contract.

Pure resolution tests on a `JobConfig`, plus a real `LoopSupervisor` on a real
`RunDir` for the nodes that build the prompt or count spend. No hat runs, no
sleep, no git: the prompt is assembled from the plan, the event log, the
petitions and the budgets alone.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from ralphd.cli import main as cli_main
from ralphd.engine import (contract_enforcement, petitions, resolver, spend_caps,
                           state, tiers, transitions)
from ralphd.engine.config import MODEL_HATS, JobConfig
from ralphd.engine.loop import _SpendCapSpent
from ralphd.engine.runner import IterationResult
from tests.conftest import ScriptedRunner, attach_runner, make_supervisor
from tests.covers import covers

pytestmark = covers("SPEC §4.6", reference=True)

REVIEW = "prov/review-model"
WORKER = "prov/worker-model"
OWN = "prov/resolver-model"


def _cfg(**over) -> JobConfig:
    base = dict(model="prov/base-model",
                model_overrides={"worker": WORKER, "review": REVIEW},
                harnesses={"worker": "claude-code", "review": "codex"})
    base.update(over)
    return JobConfig(**base)


# -- B.1: registration and lineup resolution -----------------------------------

def test_resolver_is_a_model_hat():
    assert "resolver" in MODEL_HATS


def test_an_explicit_lineup_entry_wins_for_model_harness_and_thinking():
    cfg = _cfg(model_overrides={"worker": WORKER, "review": REVIEW,
                                "resolver": OWN},
               harnesses={"worker": "claude-code", "review": "codex",
                          "resolver": "pi"},
               thinking_overrides={"review": "low", "resolver": "high"})
    assert cfg.model_for("resolver") == OWN
    assert cfg.harness_for("resolver") == "pi"
    bundle = cfg.bundle_for("resolver")
    assert (bundle.model, bundle.thinking, bundle.harness) == (OWN, "high", "pi")


def test_the_models_alias_names_the_resolver_too():
    cfg = _cfg(model_overrides={}, models={"review": REVIEW, "resolver": OWN})
    assert cfg.model_for("resolver") == OWN


def test_without_an_entry_the_resolver_runs_where_review_runs_never_the_worker():
    cfg = _cfg(thinking_overrides={"review": "low", "worker": "high"})
    assert cfg.model_for("resolver") == REVIEW != WORKER
    assert cfg.harness_for("resolver") == "codex"
    bundle = cfg.bundle_for("resolver")
    assert bundle.harness == "codex"
    assert bundle == cfg.bundle_for("review")
    assert bundle.model != cfg.model_for("worker")


def test_without_an_entry_and_with_no_review_entry_it_follows_review_to_the_bare_model():
    cfg = JobConfig(model="prov/base-model",
                    model_overrides={"worker": WORKER})
    assert cfg.model_for("resolver") == cfg.model_for("review") == "prov/base-model"
    assert cfg.harness_for("resolver") == cfg.harness_for("review") == "pi"


def test_every_tier_of_the_host_map_resolves_the_resolver_like_review():
    cfg = _cfg()
    host_map = tiers.default_host_map(cfg)
    for tier in tiers.TIERS:
        assert (tiers.resolve_bundle("resolver", tier, host_map)
                == tiers.resolve_bundle("review", tier, host_map))


TIERED_REVIEW = "prov/tiered-review-model"


def _tiered_cfg(**over) -> JobConfig:
    """The shape the first rejection named: a bare worker-ish `model`, no
    per-hat model for review, and a review tier override."""
    base = dict(model=WORKER, harnesses={"review": "codex"},
                model_tiers={"review": {"normal": TIERED_REVIEW}})
    base.update(over)
    return JobConfig(**base)


def test_without_an_entry_a_review_tier_override_carries_to_the_resolver():
    cfg = _tiered_cfg()
    host_map = tiers.default_host_map(cfg)
    bundle = tiers.resolve_bundle("resolver", "normal", host_map)
    assert bundle == tiers.resolve_bundle("review", "normal", host_map)
    assert (bundle.model, bundle.harness) == (TIERED_REVIEW, "codex")
    assert bundle.model != tiers.resolve_bundle("worker", "normal", host_map).model
    for tier in tiers.TIERS:
        assert (tiers.resolve_bundle("resolver", tier, host_map)
                == tiers.resolve_bundle("review", tier, host_map))
    rows = {r["hat"]: r for r in cfg.provisioning_table()}
    assert rows["resolver"] == {**rows["review"], "hat": "resolver"}
    assert TIERED_REVIEW in spend_caps.hat_models(cfg, "resolver")


def test_an_explicit_resolver_entry_ignores_review_s_tier_table():
    cfg = _tiered_cfg(model_overrides={"resolver": OWN})
    host_map = tiers.default_host_map(cfg)
    for tier in tiers.TIERS:
        assert tiers.resolve_bundle("resolver", tier, host_map).model == OWN
    own_tiers = _tiered_cfg(model_tiers={
        "review": {"normal": TIERED_REVIEW}, "resolver": {"normal": OWN}})
    assert tiers.resolve_bundle("resolver", "normal",
                                tiers.default_host_map(own_tiers)).model == OWN


class _MetaRunner:
    def __init__(self):
        self.calls: list[dict] = []
        self.running = False

    def interrupt(self) -> bool:
        return self.running

    async def run(self, prompt, transcript, **kw) -> IterationResult:
        self.calls.append(kw)
        r = IterationResult(exit_code=0)
        r.final_text = "not json"
        r.duration_s = 0.01
        r.usage = {}
        return r


def test_the_live_dispatch_runs_the_resolver_on_review_s_tiered_model(tmp_path):
    sup = make_supervisor(
        tmp_path / "run", run_id="resolver-dispatch", iterations=5,
        max_approaches=1, vigilant=False, on_complete="exit",
        infra_retry_backoff_s=[0.0], infra_retry_backoff_max_s=0.0,
        infra_outage_budget_s=1000.0, model=WORKER,
        harnesses={"review": "codex"},
        model_tiers={"review": {"normal": TIERED_REVIEW}})
    pi, codex = _MetaRunner(), _MetaRunner()
    sup.runner = pi
    sup._runners = {"pi": pi, "codex": codex}
    asyncio.run(sup.run_iteration("review"))
    asyncio.run(sup.run_iteration("resolver", prompt_name="resolver"))
    asyncio.run(sup.run_iteration("worker"))
    metas = [json.loads((sup.run.iteration_dir(n) / "meta.json").read_text())
             for n in (1, 2, 3)]
    review, resolver_meta, worker = metas
    assert (review["model"], review["harness"]) == (TIERED_REVIEW, "codex")
    assert (resolver_meta["model"], resolver_meta["harness"]) \
        == (TIERED_REVIEW, "codex")
    assert worker["model"] == WORKER != resolver_meta["model"]
    assert len(codex.calls) == 2 and len(pi.calls) == 1
    assert codex.calls[1]["model"] == TIERED_REVIEW


def _harness_table(*flags: str, template: dict | None = None) -> dict:
    args = SimpleNamespace(harness_for=list(flags))
    return cli_main._resolve_harness_table(args, template or {}, {})


def test_start_writes_the_resolver_on_the_review_harness_unless_a_layer_names_it():
    assert _harness_table("review=codex")["resolver"] == "codex"
    assert _harness_table("review=codex", "resolver=claude-code")["resolver"] \
        == "claude-code"
    assert _harness_table(template={"harnesses": {"review": "claude-code"}}
                          )["resolver"] == "claude-code"
    assert _harness_table()["resolver"] == _harness_table()["review"] == "pi"


# -- B.1: provisioning and caps ------------------------------------------------

def test_the_provisioning_table_lists_the_resolver_on_review_s_model():
    rows = {r["hat"]: r for r in _cfg().provisioning_table()}
    assert "resolver" in rows
    assert rows["resolver"]["model"] == REVIEW
    lines = state.format_provisioning_lines(_cfg().provisioning_table())
    assert any(line.startswith("resolver") and REVIEW in line for line in lines)


def test_resolver_is_a_valid_hat_cap_key():
    assert "resolver" in spend_caps.CAP_KEYS
    assert spend_caps.check_key("--spend-cap", "resolver") == "resolver"
    assert spend_caps.parse_flag("--spend-cap", "resolver=4") == ("resolver", 4.0)


def _supervisor(tmp_path: Path, **cfg):
    return make_supervisor(
        tmp_path / "run", run_id="resolver-hat", workspace="workspace",
        approach=1, **cfg)


_USAGE = {"input": 1_000_000, "output": 1_000_000, "totalTokens": 2_000_000,
          "costUSD": 3.0}


def test_resolver_iterations_are_counted_under_the_resolver_hat_and_total(tmp_path):
    sup = _supervisor(tmp_path)
    sup._record_iteration_spend(1, "resolver", REVIEW, dict(_USAGE), 1)
    spend = sup.run.read_spend()
    assert spend["overall"]["resolver"] == 3.0
    assert spend["overall"]["total"] == 3.0
    assert spend["byApproach"]["1"]["resolver"] == 3.0


def test_a_spent_resolver_cap_refuses_the_next_resolver_dispatch(tmp_path):
    sup = _supervisor(tmp_path, spend_caps={
        "overall": {"resolver": {"usd": 2.0, "source": "flag"}},
        "per_approach": {}})
    sup._enforce_spend_caps("resolver")      # nothing spent yet: allowed
    sup._record_iteration_spend(1, "resolver", REVIEW, dict(_USAGE), 1)
    with pytest.raises(_SpendCapSpent):
        sup._enforce_spend_caps("resolver")
    # another hat's dispatch is not held against the resolver's cap
    sup._enforce_spend_caps("worker")


def test_an_unpriced_resolver_iteration_on_a_capped_hat_counts_at_the_dearest_rate(
        tmp_path):
    pricing = {"models": {"prov/review-model": {"input": 2.0, "output": 8.0}}}
    sup = _supervisor(tmp_path, pricing=pricing, spend_caps={
        "overall": {"resolver": {"usd": 500.0, "source": "flag"}},
        "per_approach": {}})
    unpriced = {"input": 1_000_000, "output": 1_000_000,
                "totalTokens": 2_000_000, "costPriced": False}
    sup._record_iteration_spend(1, "resolver", REVIEW, unpriced, 1)
    assert sup.run.read_spend()["overall"]["resolver"] == 10.0
    events = [json.loads(x) for x in
              (sup.run.root / "events.jsonl").read_text().splitlines() if x.strip()]
    assert [e["hat"] for e in events if e["type"] == "spend.unpriced"] == ["resolver"]


# -- B.2: the prompt -----------------------------------------------------------

PROMPT = Path(resolver.__file__).resolve().parent.parent / "prompts" / "resolver.md"


def _prompt_text() -> str:
    return PROMPT.read_text()


@pytest.mark.parametrize("kind,action", [
    ("validation_exhausted", "plan_edit"), ("unreachable", "plan_edit"),
    ("no_selectable", "plan_edit"), ("stagnation", "plan_edit"),
])
def test_the_prompt_names_each_kind_and_the_action_that_fits_it(kind, action):
    rows = [ln for ln in _prompt_text().splitlines()
            if ln.startswith("|") and f"`{kind}`" in ln]
    assert len(rows) == 1, kind
    assert f"`{action}`" in rows[0]


def test_the_table_names_petition_and_escalate_where_they_fit():
    rows = {k: ln for k in ("validation_exhausted", "unreachable", "stagnation")
            for ln in _prompt_text().splitlines()
            if ln.startswith("|") and f"`{k}`" in ln}
    assert "`petition`" in rows["validation_exhausted"]
    assert "`escalate`" in rows["validation_exhausted"]
    assert "`petition`" in rows["unreachable"]
    assert "`escalate`" in rows["stagnation"]


def test_the_prompt_states_the_four_limits_in_full():
    text = _prompt_text()
    limits = [" ".join(m.split()) for m in
              re.findall(r"^\d\. \*\*(.+?)\*\*", text, re.MULTILINE | re.DOTALL)]
    assert limits[:4] == [
        "You may not change an existing task's `successCriteria`.",
        "You may not set any task to `validated`, `done` or `in-progress`.",
        "You may `skip` only a task that a task inserted in the same edit names "
        "in its `supersedes` list.",
        "Every dependent of a task you skip must be re-pointed in the same edit.",
    ]
    assert "refused **as a whole**" in text
    assert "contract break" in text
    assert "ladder is exhausted" in text and "escalates" in text


def test_the_prompt_names_the_three_actions_and_only_those():
    text = _prompt_text()
    for action in ("plan_edit", "petition", "escalate"):
        assert f"`{action}`" in text
    for op in transitions.RESOLVER_OPS:
        assert f"`{op}`" in text or f'"op": "{op}"' in text


def _plan() -> list[dict]:
    return [
        {"id": "001", "title": "foundation", "status": "validated",
         "successCriteria": "the foundation exists"},
        {"id": "002", "title": "the hard one", "status": "failed",
         "failureKind": "validation-exhausted", "validationAttempts": 3,
         "tierLadderExhausted": True, "tier": "hard",
         "dependsOn": ["001"],
         "successCriteria": "(1) the hard thing works under load",
         "validationNotes": "attempt three: load test still red"},
        {"id": "014", "title": "sweep", "status": "pending",
         "dependsOn": ["002"], "successCriteria": "the sweep is green"},
        {"id": "015", "title": "docs", "status": "pending",
         "dependsOn": ["001"], "successCriteria": "docs match"},
    ]


def _exhausted_supervisor(tmp_path: Path, **cfg):
    sup = _supervisor(tmp_path, tasks=_plan(), **cfg)
    for attempt, reason in ((1, "first rejection: no test"),
                            (2, "second rejection: flaky"),
                            (3, "attempt three: load test still red")):
        sup.run.emit(resolver.REJECTED_EVENT, taskId="002", attempt=attempt,
                     reason=reason)
    sup.run.emit("task", taskId="002", oldStatus="validation-failed",
                 newStatus="failed")
    petitions.file_worker_petition(
        sup.workspace, "task 014 criterion (1): the sweep is green",
        "external", "the build service is down", run=sup.run)
    return sup


def _section(prompt: str, heading: str) -> str:
    start = prompt.index(heading)
    nxt = re.search(r"^#{2,3} ", prompt[start + len(heading):], re.MULTILINE)
    return prompt[start:start + len(heading) + (nxt.start() if nxt else len(prompt))]


def test_a_validation_exhausted_prompt_carries_every_input_section(tmp_path):
    sup = _exhausted_supervisor(tmp_path)
    prompt = sup._resolver_prompt("validation_exhausted", ["002"])
    # the prompt's own text, then the dead-end block, then the job context
    assert prompt.index("# Role: Dead-end resolver") < prompt.index("## Dead end") \
        < prompt.index("## Job context")
    assert "- kind: validation_exhausted" in prompt
    task = _section(prompt, "### Task 002")
    assert "(1) the hard thing works under load" in task          # successCriteria
    assert "- dependsOn: 001" in task
    assert "- dependents: 014" in task
    assert "validation-failed -> failed" in task                  # status history
    for reason in ("first rejection: no test", "second rejection: flaky",
                   "attempt three: load test still red"):
        assert reason in task                                      # every rejection
    assert task.index("first rejection") < task.index("second rejection") \
        < task.index("attempt three")
    assert "- tierLadderExhausted: True" in task
    petitions_block = _section(prompt, "### Open petitions")
    assert "task 014 criterion (1): the sweep is green" in petitions_block
    assert "external" in petitions_block
    numbering = _section(prompt, "### Plan numbering")
    assert "highest numeric task id: 015" in numbering
    assert "takes id `016`" in numbering
    budgets = _section(prompt, "### Budgets left")
    assert "left in this run: 6 (of 6)" in budgets
    assert "left for task 002: 2 (of 2)" in budgets


def test_the_budgets_left_shrink_with_the_recorded_counters(tmp_path):
    sup = _exhausted_supervisor(tmp_path, dead_end_resolutions=4,
                                dead_end_resolutions_per_task=3)
    sup.run.update_status(**{resolver.BUDGET_STATUS_KEY:
                             {"run": 1, "tasks": {"002": 2}}})
    budgets = _section(sup._resolver_prompt("validation_exhausted", ["002"]),
                       "### Budgets left")
    assert "left in this run: 3 (of 4)" in budgets
    assert "left for task 002: 1 (of 3)" in budgets


def _ok(payload: dict) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = json.dumps(payload)
    r.duration_s = 1.0
    r.usage = {"input": 1, "output": 1, "totalTokens": 2}
    return r


def test_every_real_verify_rejection_reaches_the_prompt_in_order(tmp_path):
    """The rejections come from the real verify path, not from the fixture:
    each one is an event, and the dead end's prompt lists them all."""
    sup = _supervisor(tmp_path, vigilant=True, max_approaches=2, iterations=30,
                      on_complete="exit", route_task_selection=False,
                      tasks=[{"id": "001", "title": "t1",
                              "status": "validation-failed",
                              "validationAttempts": 0,
                              "successCriteria": "task 001 works"},
                             {"id": "002", "title": "t2", "status": "pending",
                              "dependsOn": ["001"],
                              "successCriteria": "task 002 works"}])
    rejections = iter(["rejection one: no test", "rejection two: flaky",
                       "rejection three: still red"])

    def worker(sup, prompt):
        doc = sup.run.read_tasks()
        claimed = [t["id"] for t in doc["tasks"] if t["status"] == "in-progress"]
        for t in doc["tasks"]:
            if t["id"] in claimed:
                t["status"] = "awaiting-validation"
        sup.run.write_tasks(doc)
        return _ok({"verdict": "complete", "task_id": claimed[0]})

    def verify(sup, prompt):
        tid = next(t["id"] for t in sup.run.read_tasks()["tasks"]
                   if t["status"] == "awaiting-validation")
        return _ok({"task_id": tid, "verdict": "rejected",
                    "reason": next(rejections)})

    attach_runner(sup, ScriptedRunner({
        "worker": [worker, worker, worker, lambda s, p: _ok({"verdict": "no_verdict"})],
        "verify": [verify]}))
    prompts: list[str] = []

    async def spy(kind, task_ids):
        prompts.append(sup._resolver_prompt(kind, task_ids))
        return None

    sup._dispatch_dead_end_resolver = spy

    class _Parked(Exception):
        """The plan is unreachable once 001 failed: the run parks."""

    async def park(*args, **kwargs):
        raise _Parked

    sup._park_until_resumed = park
    with pytest.raises(_Parked):
        asyncio.run(sup._step_worker())

    events = state.read_events(sup.run.root, types=[resolver.REJECTED_EVENT])
    assert [(e["taskId"], e["attempt"], e["reason"]) for e in events] == [
        ("001", 1, "rejection one: no test"),
        ("001", 2, "rejection two: flaky"),
        ("001", 3, "rejection three: still red")]
    assert prompts, "the dead end never reached the resolver seam"
    task = _section(prompts[0], "### Task 001")
    assert task.index("rejection one") < task.index("rejection two") \
        < task.index("rejection three")
    assert "- dependents: 002" in task
    assert "validation-failed -> in-progress" in task       # the retries
    assert "awaiting-validation -> failed" in task


def test_a_run_dir_with_no_rejection_events_still_shows_the_latest_reason(tmp_path):
    sup = _supervisor(tmp_path, tasks=_plan())
    task = _section(sup._resolver_prompt("validation_exhausted", ["002"]),
                    "### Task 002")
    assert "attempt three: load test still red" in task


def test_the_prompt_assembles_in_a_workspace_with_no_git_repository(tmp_path):
    sup = _exhausted_supervisor(tmp_path)
    assert not (sup.workspace / ".git").exists()
    prompt = sup._resolver_prompt("validation_exhausted", ["002"])
    for heading in ("### Task 002", "### Open petitions", "### Plan numbering",
                    "### Budgets left"):
        assert heading in prompt
    assert len(re.findall(r"^## Dead end$", prompt, re.MULTILINE)) == 1


@pytest.mark.parametrize("kind", ["unreachable", "no_selectable", "stagnation"])
def test_every_kind_assembles_with_its_tasks(tmp_path, kind):
    sup = _supervisor(tmp_path, tasks=_plan())
    prompt = sup._resolver_prompt(kind, ["002", "014"])
    assert f"- kind: {kind}" in prompt
    assert "### Task 002" in prompt and "### Task 014" in prompt
    assert "- dependents: (none)" in _section(prompt, "### Task 014")


def test_an_unknown_kind_is_refused():
    with pytest.raises(ValueError):
        resolver.build_context(kind="other", task_ids=[], tasks_doc={}, events=[],
                               open_petitions=[], approach=1, run_limit=6,
                               task_limit=2)


def test_numbering_continues_from_the_highest_numeric_id():
    tasks = _plan() + [{"id": "cure-01-01"}, {"id": "pre"}]
    assert resolver.next_task_id(tasks) == "016"
    assert resolver.next_task_id([{"id": "7"}]) == "8"
    assert resolver.next_task_id([]) == "001"
    assert resolver.next_task_id([{"id": "0099"}]) == "0100"


# -- B.1: the contract ---------------------------------------------------------

_INSERT = {"op": "task-insert",
           "task": {"id": "016", "title": "replacement",
                    "successCriteria": "the hard thing works under load",
                    "dependsOn": ["001"], "supersedes": ["002"]}}
_REPOINT = {"op": "task-update", "taskId": "014",
            "changes": {"dependsOn": ["016"]}}
_SKIP = {"op": "skip", "taskId": "002", "justification": "replaced by 016"}

GOOD = {
    "plan_edit": {"plan_edit": {"operations": [_INSERT, _REPOINT, _SKIP],
                                "reason": "split the blocker out"}},
    "petition": {"petition": {"obligation": "task 002 criterion (1)",
                              "type": "environmental",
                              "evidence": "no network route from the sandbox"}},
    "escalate": {"escalate": {"question": "which of the two builds is canonical?"}},
}


@pytest.mark.parametrize("action", sorted(GOOD))
def test_each_of_the_three_actions_is_accepted(action):
    payload, errors = resolver.parse_reply(json.dumps(GOOD[action]))
    assert errors == []
    assert resolver.action_of(payload) == action


BAD = {
    "no action": {},
    "two actions": {**GOOD["escalate"], **GOOD["petition"]},
    "all three": {**GOOD["escalate"], **GOOD["petition"], **GOOD["plan_edit"]},
    "an unknown action": {"verdict": "complete"},
    "an extra top-level key": {**GOOD["escalate"], "notes": "x"},
    "an empty batch": {"plan_edit": {"operations": []}},
    "a batch that is not a list": {"plan_edit": {"operations": "skip 002"}},
    "an operation outside the three": {"plan_edit": {"operations": [
        {"op": "task-delete", "taskId": "002"}]}},
    "an operation with no op": {"plan_edit": {"operations": [{"taskId": "002"}]}},
    "an insert with no criteria": {"plan_edit": {"operations": [
        {"op": "task-insert", "task": {"id": "016", "title": "t"}}]}},
    "a skip with no justification": {"plan_edit": {"operations": [
        {"op": "skip", "taskId": "002"}]}},
    "an update with no changes": {"plan_edit": {"operations": [
        {"op": "task-update", "taskId": "014", "changes": {}}]}},
    "a petition of an unknown type": {"petition": {
        "obligation": "x", "type": "inconvenient", "evidence": "y"}},
    "a petition with a blank obligation": {"petition": {
        "obligation": " ", "type": "external", "evidence": "y"}},
    "an escalation with no question": {"escalate": {}},
    "an escalation with a blank question": {"escalate": {"question": "  "}},
    "an action that is not an object": {"escalate": "why"},
    "a plan edit with an empty reason": {"plan_edit": {
        "operations": [_REPOINT], "reason": ""}},
    "a plan edit with a whitespace reason": {"plan_edit": {
        "operations": [_REPOINT], "reason": "  \t"}},
    "an update with a blank optional justification": {"plan_edit": {
        "operations": [{**_REPOINT, "justification": " "}]}},
    "an update with a blank change value": {"plan_edit": {"operations": [
        {"op": "task-update", "taskId": "014", "changes": {"title": ""}}]}},
    "an insert with a blank dependsOn entry": {"plan_edit": {"operations": [
        {**_INSERT, "task": {**_INSERT["task"], "dependsOn": [" "]}}]}},
    "a petition with blank evidence": {"petition": {
        "obligation": "x", "type": "external", "evidence": ""}},
}


@pytest.mark.parametrize("name", sorted(BAD))
def test_any_other_shape_is_a_contract_break(name):
    payload, errors = resolver.parse_reply(json.dumps(BAD[name]))
    assert payload is None
    assert errors, name


def test_an_omitted_reason_is_valid_but_a_blank_one_names_its_field():
    edit = {"plan_edit": {"operations": [_REPOINT]}}
    assert resolver.parse_reply(json.dumps(edit))[1] == []
    for blank in ("", "   "):
        edit["plan_edit"]["reason"] = blank
        payload, errors = resolver.parse_reply(json.dumps(edit))
        assert payload is None
        assert any("plan_edit.reason" in e and "blank" in e for e in errors)


@pytest.mark.parametrize("raw", [None, "", "not json", "[1]"])
def test_an_absent_malformed_or_non_object_reply_is_a_contract_break(raw):
    payload, errors = resolver.parse_reply(raw)
    assert payload is None and errors


def test_a_contract_break_runs_the_existing_ladder_and_a_valid_retry_recovers():
    replies = [json.dumps(BAD["two actions"]), json.dumps(GOOD["escalate"])]
    seen: list[list[str] | None] = []

    def respond(attempt, prior):
        seen.append(prior)
        return replies[attempt]

    result = contract_enforcement.enforce_contract(
        "resolver", respond, max_retries=2,
        extra_validate=transitions.resolver_report_errors,
        schema=transitions.RESOLVER_SCHEMA)
    assert result.ok and result.attempts == 2
    assert seen[0] is None and "exactly one action" in seen[1][0]


def test_an_exhausted_ladder_is_an_agent_fault():
    result = contract_enforcement.enforce_contract(
        "resolver", lambda attempt, prior: json.dumps(BAD["no action"]),
        max_retries=1, extra_validate=transitions.resolver_report_errors,
        schema=transitions.RESOLVER_SCHEMA)
    assert not result.ok and result.agent_fault and result.attempts == 2


# -- v0.42 B.6: the amendment that covers a dead-end task -----------------------

def _stamp_amendment(sup, task_id: str, text: str, *, ts: str,
                     approach: int | None = 1, **kw) -> str:
    """Record one ruling under the run's config dir with a fixed header `ts`
    (the fake clock: no real time decides which side of the failure it falls)."""
    from ralphd.engine import loop as loop_mod
    name = state.write_amendment(loop_mod.CONFIG_DIR, task_id, text,
                                 approach=approach, **kw)
    path = state.amendments_dir(loop_mod.CONFIG_DIR) / name
    path.write_text(re.sub(r"^ts: .*$", f"ts: {ts}", path.read_text(),
                           flags=re.MULTILINE))
    return name


def _failure_at(sup, ts: str, task_id: str = "002") -> None:
    line = {"id": 9000, "ts": ts, "type": "task", "taskId": task_id,
            "oldStatus": "validation-failed", "newStatus": "failed"}
    with open(sup.run.root / "events.jsonl", "a") as f:
        f.write(json.dumps(line) + "\n")


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    from ralphd.engine import loop as loop_mod
    cfg = tmp_path / "config"
    cfg.mkdir()
    monkeypatch.setattr(loop_mod, "CONFIG_DIR", cfg)
    return cfg


def _covered(sup) -> str:
    return _section(sup._resolver_prompt("validation_exhausted", ["002"]),
                    "### Task 002")


def test_the_prompt_carries_the_replacement_ruling_recorded_after_the_failure(
        tmp_path, config_dir):
    sup = _supervisor(tmp_path, tasks=_plan())
    _failure_at(sup, "2026-01-01T10:00:00Z")
    _stamp_amendment(sup, "002", "OLD ruling text", ts="2026-01-01T10:05:00Z")
    name = _stamp_amendment(sup, "002", "the hard thing works under load, staged",
                            ts="2026-01-01T10:10:00Z")
    task = _covered(sup)
    assert "operator ruling covering this task" in task
    assert name in task
    assert "the hard thing works under load, staged" in task       # the latest
    assert "OLD ruling text" not in task
    assert "is authority, not a question" in task


def test_an_amendment_of_another_approach_is_not_carried(tmp_path, config_dir):
    sup = _supervisor(tmp_path, tasks=_plan())
    _failure_at(sup, "2026-01-01T10:00:00Z")
    _stamp_amendment(sup, "002", "ruling of approach two", approach=2,
                     ts="2026-01-01T10:10:00Z")
    task = _covered(sup)
    assert "ruling of approach two" not in task
    assert "operator ruling covering" not in task


def test_an_amendment_recorded_before_the_failure_is_not_carried(
        tmp_path, config_dir):
    sup = _supervisor(tmp_path, tasks=_plan())
    _stamp_amendment(sup, "002", "ruling from before", ts="2026-01-01T09:59:59Z")
    _failure_at(sup, "2026-01-01T10:00:00Z")
    task = _covered(sup)
    assert "ruling from before" not in task
    assert "operator ruling covering" not in task


def _event_line(sup, ts: str, task_id: str, old, new: str, **kw) -> None:
    sup.run.emit("task", ts=ts, taskId=task_id, oldStatus=old, newStatus=new, **kw)


def _reused_id_supervisor(tmp_path):
    """Approach 2 plans a NEW pending task 002 behind the failed prerequisite
    001, under an id that failed in the prior approach (the review probe)."""
    sup = _supervisor(tmp_path, tasks=[
        {"id": "001", "title": "failed prerequisite", "successCriteria": "one",
         "status": "failed", "dependsOn": []},
        {"id": "002", "title": "new dependent", "successCriteria": "two",
         "status": "pending", "dependsOn": ["001"]}])
    sup._approach = 2
    sup.run.update_status(approach=2)
    return sup


def _authority_and_prompt(sup, config_dir_):
    blocked, dead = sup._unreachable_task_ids(sup.run.read_tasks())
    assert blocked == ["002"] and dead == ["001"], (blocked, dead)
    prompt = sup._resolver_prompt("unreachable", blocked + dead)
    return (_section(prompt, "### Task 002"),
            sorted(sup._covering_amendments(blocked + dead)))


def test_amendment_does_not_inherit_failure_of_reused_id(tmp_path, config_dir):
    """A prior plan's failure of the same id gives a ruling no authority: task
    002 of this plan never failed, so a ruling recorded after the old failure
    (and after this instance was created) covers nothing, in the prompt and in
    the engine's own check."""
    sup = _reused_id_supervisor(tmp_path)
    _event_line(sup, "2026-01-01T10:00:00Z", "002", "validation-failed", "failed")
    _event_line(sup, "2026-01-01T11:00:00Z", "002", None, "pending")
    _stamp_amendment(sup, "002", "Draft replacement, provided before it failed.",
                     approach=2, ts="2026-01-01T11:10:00Z")
    text, authority = _authority_and_prompt(sup, config_dir)
    assert "Draft replacement" not in text and "operator ruling covering" not in text
    assert authority == []


def test_task_events_are_stamped_with_the_approach_that_recorded_them(tmp_path):
    sup = _reused_id_supervisor(tmp_path)
    sup._emit_task_status("002", "pending", "in-progress")
    sup._emit_task_changes()
    stamps = [e.get("approach") for e in
              state.read_events(sup.run.root, types=("task",))]
    assert stamps and set(stamps) == {2}


def test_a_prior_approachs_stamped_failure_gives_no_authority(tmp_path, config_dir):
    """The same rule when the old failure is told apart by its approach stamp
    and not by a creation event: the failure is approach 1's, this is 2."""
    sup = _reused_id_supervisor(tmp_path)
    _event_line(sup, "2026-01-01T10:00:00Z", "002", "validation-failed", "failed",
                approach=1)
    _stamp_amendment(sup, "002", "ruling after a prior approach's failure",
                     approach=2, ts="2026-01-01T11:10:00Z")
    text, authority = _authority_and_prompt(sup, config_dir)
    assert "ruling after a prior approach" not in text
    assert authority == []
    assert resolver.failure_ts(
        state.read_events(sup.run.root, types=("task",)), "002", 2) is None
    assert resolver.failure_ts(
        state.read_events(sup.run.root, types=("task",)), "002", 1) \
        == "2026-01-01T10:00:00Z"


def test_a_current_approach_failure_of_a_reused_id_still_covers(tmp_path, config_dir):
    """Positive control: the id failed in approach 1, was planned again in
    approach 2 and failed there; the LATEST ruling recorded after THAT failure
    covers it, in the prompt and in the engine's check, while a ruling that
    sits between the two failures does not."""
    sup = _reused_id_supervisor(tmp_path)
    _event_line(sup, "2026-01-01T10:00:00Z", "002", "validation-failed", "failed",
                approach=1)
    _event_line(sup, "2026-01-01T11:00:00Z", "002", None, "pending", approach=2)
    _stamp_amendment(sup, "002", "ruled before the current failure", approach=2,
                     ts="2026-01-01T11:05:00Z")
    _event_line(sup, "2026-01-01T12:00:00Z", "002", "validation-failed", "failed",
                approach=2)
    _stamp_amendment(sup, "002", "older ruling after the failure", approach=2,
                     ts="2026-01-01T12:05:00Z")
    name = _stamp_amendment(sup, "002", "latest ruling after the failure",
                            approach=2, ts="2026-01-01T12:10:00Z")
    sup.run.write_tasks({"tasks": [
        {"id": "001", "title": "p", "successCriteria": "one", "status": "failed"},
        {"id": "002", "title": "d", "successCriteria": "two", "status": "failed",
         "dependsOn": ["001"]}]})
    prompt = sup._resolver_prompt("unreachable", ["001", "002"])
    text = _section(prompt, "### Task 002")
    assert "latest ruling after the failure" in text and name in text
    assert "older ruling" not in text and "ruled before the current failure" not in text
    covering = sup._covering_amendments(["001", "002"])
    assert sorted(covering) == ["002"] and covering["002"]["file"] == name


def test_a_successor_is_held_to_a_covering_ruling_only_for_this_instance(
        tmp_path, config_dir):
    """The engine's check is only as wide as authority: a successor that drops
    the ruling is refused when the ruling covers the failed instance, and
    nothing is demanded of it when the ruling only post-dates a prior plan's
    failure of the id."""
    edit = {"operations": [{"op": "task-insert", "task": {
        "id": "002b", "title": "successor", "successCriteria": "my own words",
        "supersedes": ["002"]}}]}
    sup = _reused_id_supervisor(tmp_path)
    _event_line(sup, "2026-01-01T10:00:00Z", "002", "validation-failed", "failed")
    _event_line(sup, "2026-01-01T11:00:00Z", "002", None, "pending")
    _stamp_amendment(sup, "002", "ruled text for the new dependent", approach=2,
                     ts="2026-01-01T11:10:00Z")
    assert resolver.amendment_backing(
        edit, sup._covering_amendments(["001", "002"]), sup.run.read_tasks())[1] == []
    _event_line(sup, "2026-01-01T12:00:00Z", "002", "validation-failed", "failed")
    _stamp_amendment(sup, "002", "ruled text after this failure", approach=2,
                     ts="2026-01-01T12:10:00Z")
    covering = sup._covering_amendments(["001", "002"])
    errors = resolver.amendment_backing(edit, covering, sup.run.read_tasks())[1]
    assert errors and "002" in errors[0]


def test_a_ruling_on_another_task_or_a_waiver_does_not_cover(tmp_path, config_dir):
    sup = _supervisor(tmp_path, tasks=_plan())
    _failure_at(sup, "2026-01-01T10:00:00Z")
    _stamp_amendment(sup, "014", "ruling on fourteen", ts="2026-01-01T10:10:00Z")
    _stamp_amendment(sup, "002", "a waiver text", waive=True,
                     ts="2026-01-01T10:11:00Z")
    task = _covered(sup)
    assert "ruling on fourteen" not in task and "a waiver text" not in task
    assert "operator ruling covering" not in task


def test_an_unruled_dead_end_prompt_is_unchanged(tmp_path, config_dir):
    sup = _exhausted_supervisor(tmp_path)
    with_dir = sup._resolver_prompt("validation_exhausted", ["002"])
    assert "operator ruling covering" not in _section(with_dir, "### Task 002")
    direct = resolver.build_context(
        kind="validation_exhausted", task_ids=["002"], tasks_doc=sup.run.read_tasks(),
        events=state.read_events(sup.run.root, types=("task", resolver.REJECTED_EVENT)),
        open_petitions=[], approach=sup._approach, run_limit=6, task_limit=2)
    assert "operator ruling covering" not in direct


class _SubSecondClock:
    """A fake wall clock that drives both of `state`'s readers: `utcnow` (the
    second-resolution `ts`) and `epoch_now` (the sub-second `tsEpoch`)."""

    def __init__(self, start: str):
        self.base = self.now = state.parse_utc(start)

    def at(self, offset: float) -> None:
        self.now = self.base + offset

    def utcnow(self) -> str:
        return state.utc_from_epoch(self.now)

    def epoch_now(self) -> float:
        return self.now


@pytest.fixture
def sub_second_clock(monkeypatch):
    clock = _SubSecondClock("2026-01-01T10:00:00Z")
    monkeypatch.setattr("ralphd.engine.state.utcnow", clock.utcnow)
    monkeypatch.setattr("ralphd.engine.state.epoch_now", clock.epoch_now)
    return clock


def _validation_failed_plan() -> list[dict]:
    plan = _plan()
    plan[1]["status"] = "validation-failed"
    return plan


def _same_second_stamps(sup, name: str) -> tuple[dict, dict]:
    from ralphd.engine import loop as loop_mod
    entry = next(e for e in state.amendment_entries(loop_mod.CONFIG_DIR)
                 if e["file"] == name)
    failure = [e for e in state.read_events(sup.run.root, types=("task",))
               if e.get("newStatus") == "failed"][-1]
    assert entry["ts"] == failure["ts"] == "2026-01-01T10:00:00Z"   # one second
    return entry, failure


def test_an_amendment_recorded_earlier_in_the_failure_second_is_not_carried(
        tmp_path, config_dir, sub_second_clock):
    """The verify probe: the ruling is written at +0.1 s while the task is still
    validation-failed, the task fails at +0.9 s, and both persisted `ts` read
    the same second. The ruling predates the failure, so it is not authority."""
    from ralphd.engine import loop as loop_mod
    sup = _supervisor(tmp_path, tasks=_validation_failed_plan())
    sub_second_clock.at(0.1)
    name = state.write_amendment(loop_mod.CONFIG_DIR, "002",
                                 "ruled while still validation-failed", approach=1)
    sub_second_clock.at(0.9)
    sup._emit_task_status("002", "validation-failed", "failed")
    entry, failure = _same_second_stamps(sup, name)
    assert entry["tsEpoch"] < failure["tsEpoch"]
    task = _covered(sup)
    assert "ruled while still validation-failed" not in task
    assert "operator ruling covering" not in task


def test_an_amendment_recorded_later_in_the_failure_second_is_carried(
        tmp_path, config_dir, sub_second_clock):
    from ralphd.engine import loop as loop_mod
    sup = _supervisor(tmp_path, tasks=_validation_failed_plan())
    sub_second_clock.at(0.1)
    sup._emit_task_status("002", "validation-failed", "failed")
    sub_second_clock.at(0.9)
    name = state.write_amendment(loop_mod.CONFIG_DIR, "002",
                                 "ruled just after the failure", approach=1)
    _same_second_stamps(sup, name)
    task = _covered(sup)
    assert "ruled just after the failure" in task and name in task
    assert "is authority, not a question" in task


def test_a_same_second_ruling_without_sub_second_stamps_is_not_carried(
        tmp_path, config_dir):
    """A 0.41 event and a header with no usable `tsEpoch` (none at all, or one
    from another clock than its own `ts`) cannot show which came first inside
    one second, so the ruling is not carried; a later second still is."""
    sup = _supervisor(tmp_path, tasks=_plan())
    _failure_at(sup, "2026-01-01T10:00:00Z")                 # no tsEpoch
    _stamp_amendment(sup, "002", "same-second ruling", ts="2026-01-01T10:00:00Z")
    from ralphd.engine import loop as loop_mod
    entry = state.amendment_entries(loop_mod.CONFIG_DIR)[0]
    assert entry["tsEpoch"] is None          # the real-clock stamp disagrees with ts
    assert "same-second ruling" not in _covered(sup)
    _stamp_amendment(sup, "002", "next-second ruling", ts="2026-01-01T10:00:01Z")
    assert "next-second ruling" in _covered(sup)


def test_the_resolver_prompt_text_says_a_ruling_is_authority():
    text = _prompt_text()
    assert "operator ruling is authority, not a question" in text.lower()


# -- B.6: a same-approach replan starts new task instances ----------------------
#
# The uncharged graph-fault replan keeps the approach number, and the engine's
# own diff logs a reused id's move into the new plan as `failed -> pending`,
# never as a creation. These nodes drive that real path -- the engine's task
# diff, `_step_replan` and `_step_planning` with a scripted planning hat --
# on a fake clock, so the events read are the ones the engine writes.

def _plan_ok(text: str) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = text
    r.duration_s = 5.0
    r.usage = {"input": 10, "output": 5, "totalTokens": 15}
    return r


def _replanning_hat(sup, prompt=""):
    """The replacement plan: 001 again, and a DIFFERENT task under the reused
    id 003, which waits on 001."""
    state.atomic_write_json(sup.run.root / "plan-proposal.json", {
        "version": 1, "tasks": [
            {"id": "001", "title": "prerequisite, replanned",
             "successCriteria": "the prerequisite holds"},
            {"id": "003", "title": "a different task under a reused id",
             "successCriteria": "the new dependent works",
             "dependsOn": ["001"]}]})
    return _plan_ok("planned\n" + json.dumps(
        {"proposal_path": "plan-proposal.json", "summary": "replanned"}))


def _set_statuses(sup, **statuses) -> None:
    """Move tasks the way any writer does -- write the plan -- and let the
    engine's own end-of-iteration diff log the moves."""
    doc = sup.run.read_tasks()
    for task in doc["tasks"]:
        if task["id"] in statuses:
            task["status"] = statuses[task["id"]]
    sup.run.write_tasks(doc)
    sup._emit_task_changes()


def _replanned_supervisor(tmp_path, clock):
    """Approach 1's first plan fails 003, then a graph fault replans approach 1
    uncharged and the new plan reuses id 003 for a task that is pending behind
    a failed 001 (the verify probe)."""
    sup = make_supervisor(
        tmp_path / "run", run_id="resolver-hat", workspace="workspace",
        approach=1, iterations_used=1, iterations=40, vigilant=False,
        status={"state": "running"},
        tasks=[{"id": "001", "title": "prerequisite", "status": "pending",
                "successCriteria": "the prerequisite holds"},
               {"id": "003", "title": "the first plan's 003", "status": "pending",
                "successCriteria": "the old task works"},
               {"id": "004", "title": "broken edge", "status": "pending",
                "successCriteria": "x", "dependsOn": ["ghost"]}])
    attach_runner(sup, ScriptedRunner({"planning": [_replanning_hat]}))
    clock.at(0)
    sup._emit_task_changes()
    clock.at(60)
    _set_statuses(sup, **{"003": "failed"})          # the OLD instance fails
    return sup


def _replan_same_approach(sup, clock) -> None:
    clock.at(600)
    sup._advance("worker", "replan", "unschedulable_task_graph")
    assert sup._step_replan() == (
        "advance", "planning", "graph_fault_excluded_from_charge")
    asyncio.run(sup._step_planning(skip_planning=False))
    assert sup._approach == 1
    clock.at(660)
    sup._emit_task_changes()                         # the next finalisation's diff
    moves = [(e.get("oldStatus"), e.get("newStatus"), e.get("approach"))
             for e in state.read_events(sup.run.root, types=("task",))
             if e.get("taskId") == "003"]
    # the engine's own record of the reused id: no creation event, one approach
    assert moves[-1] == ("failed", "pending", 1), moves


def _ruling(clock, at: float, task_id: str, text: str, approach: int = 1) -> str:
    from ralphd.engine import loop as loop_mod
    clock.at(at)
    return state.write_amendment(loop_mod.CONFIG_DIR, task_id, text,
                                 approach=approach)


_SUCCESSOR_EDIT = {"operations": [{"op": "task-insert", "task": {
    "id": "003b", "title": "successor", "successCriteria": "my own words",
    "supersedes": ["003"]}}]}


def test_a_same_approach_replan_gives_a_reused_ids_old_failure_no_authority(
        tmp_path, config_dir, sub_second_clock):
    """The verify probe, on the engine's own events: the new 003 never failed,
    so neither a ruling recorded after the old 003's failure before the replan
    nor one recorded after the replan is authority -- not in the prompt and
    not in the engine's check, which demands nothing of a successor."""
    clock = sub_second_clock
    sup = _replanned_supervisor(tmp_path, clock)
    _ruling(clock, 120, "003", "ruled on the old 003, before the replan")
    _replan_same_approach(sup, clock)
    clock.at(700)
    _set_statuses(sup, **{"001": "failed"})
    _ruling(clock, 760, "003", "ruled after the replan, nothing failed since")
    blocked, dead = sup._unreachable_task_ids(sup.run.read_tasks())
    assert (blocked, dead) == (["003"], ["001"])
    events = state.read_events(sup.run.root, types=resolver.CONTEXT_EVENT_TYPES)
    assert resolver.failure_ts(events, "003", 1) is None
    prompt = sup._resolver_prompt("unreachable", blocked + dead)
    text = _section(prompt, "### Task 003")
    assert "operator ruling covering" not in text
    assert "ruled on the old 003" not in text and "ruled after the replan" not in text
    covering = sup._covering_amendments(blocked + dead)
    assert covering == {}
    assert resolver.amendment_backing(
        _SUCCESSOR_EDIT, covering, sup.run.read_tasks())[1] == []


def test_a_resumed_process_reads_the_same_plan_boundary_from_the_log(
        tmp_path, config_dir, sub_second_clock):
    """The boundary is the logged planning pass, not process memory: a fresh
    supervisor over the same run dir gives the stale ruling no authority."""
    clock = sub_second_clock
    sup = _replanned_supervisor(tmp_path, clock)
    _ruling(clock, 120, "003", "ruled on the old 003")
    _replan_same_approach(sup, clock)
    _set_statuses(sup, **{"001": "failed"})
    again = make_supervisor(sup.run.root, run_id="resolver-hat",
                            workspace="workspace", approach=1)
    assert again._covering_amendments(["001", "003"]) == {}
    text = _section(again._resolver_prompt("unreachable", ["001", "003"]),
                    "### Task 003")
    assert "ruled on the old 003" not in text


def test_a_reused_id_that_fails_after_the_replan_is_covered_by_the_latest_later_ruling(
        tmp_path, config_dir, sub_second_clock):
    """Positive control in the same approach: the new 003 fails after the
    replan; of the rulings on it, only those recorded after THAT failure are
    eligible, the latest of them is the one shown and enforced, and the ones
    recorded after the old instance's failure (before and after the replan)
    are not."""
    clock = sub_second_clock
    sup = _replanned_supervisor(tmp_path, clock)
    _ruling(clock, 120, "003", "ruled on the old 003, before the replan")
    _replan_same_approach(sup, clock)
    _ruling(clock, 700, "003", "ruled after the replan, before the failure")
    clock.at(800)
    _set_statuses(sup, **{"001": "failed", "003": "failed"})
    _ruling(clock, 860, "003", "older ruling after the new failure")
    latest = _ruling(clock, 900, "003", "latest ruling after the new failure")
    prompt = sup._resolver_prompt("validation_exhausted", ["001", "003"])
    text = _section(prompt, "### Task 003")
    assert "latest ruling after the new failure" in text and latest in text
    for stale in ("ruled on the old 003", "before the failure", "older ruling"):
        assert stale not in text
    covering = sup._covering_amendments(["001", "003"])
    assert sorted(covering) == ["003"] and covering["003"]["file"] == latest
    errors = resolver.amendment_backing(
        _SUCCESSOR_EDIT, covering, sup.run.read_tasks())[1]
    assert errors and "003" in errors[0]
    carried = {"operations": [{"op": "task-insert", "task": {
        **_SUCCESSOR_EDIT["operations"][0]["task"],
        "successCriteria": "latest ruling after the new failure"}}]}
    assert resolver.amendment_backing(
        carried, covering, sup.run.read_tasks())[1] == []


def test_an_unstamped_log_still_ends_an_instance_at_the_planning_pass():
    """A 0.41 log carries no approach stamp on its `task` events; the planning
    pass between the two plans still ends the old instance, and a failure
    after it is still found."""
    events = [
        {"type": "task", "taskId": "003", "oldStatus": "pending",
         "newStatus": "failed", "ts": "2026-01-01T10:00:00Z"},
        {"type": "phase", "phase": "planning", "approach": 1,
         "ts": "2026-01-01T10:05:00Z"},
        {"type": "task", "taskId": "003", "oldStatus": "failed",
         "newStatus": "pending", "ts": "2026-01-01T10:06:00Z"}]
    assert resolver.failure_ts(events, "003", 1) is None
    events.append({"type": "phase", "phase": "worker", "approach": 1,
                   "ts": "2026-01-01T10:07:00Z"})
    events.append({"type": "task", "taskId": "003", "oldStatus": "pending",
                   "newStatus": "failed", "ts": "2026-01-01T10:08:00Z"})
    assert resolver.failure_ts(events, "003", 1) == "2026-01-01T10:08:00Z"


# -- B.6: a resumed process re-logs nothing -------------------------------------
#
# A process that starts over an existing run dir diffs the plan against what
# the log last recorded (`state.logged_task_statuses`). It used to start from
# an empty diff, so its first finalisation logged every task, unchanged, as a
# creation -- the old plan's failed task included, after the planning pass,
# when it resumed into the next approach's planning. These nodes drive the real
# `_step_planning` of a resumed supervisor on a fake clock.

def _resume(sup, approach: int, runner=None):
    again = make_supervisor(sup.run.root, run_id="resolver-hat",
                            workspace="workspace", approach=approach,
                            iterations_used=1, iterations=40, vigilant=False)
    if runner is not None:
        attach_runner(again, runner)
    return again


def _id_moves(sup, task_id: str) -> list[tuple]:
    return [(e.get("oldStatus"), e.get("newStatus"), e.get("approach"))
            for e in state.read_events(sup.run.root, types=("task",))
            if e.get("taskId") == task_id]


def test_a_resumed_planning_pass_gives_the_prior_approachs_failure_no_authority(
        tmp_path, config_dir, sub_second_clock):
    """The verify probe: approach 1 failed 003 and was archived; a resumed
    process plans approach 2, which reuses id 003 for a task that never
    fails. The planning iteration's own diff runs before the new plan is
    written, and logs nothing for the old 003 -- so a ruling recorded in
    approach 2 is no authority over the new 003: not in the prompt, not in
    the engine's check, and a successor that leaves it out is accepted."""
    clock = sub_second_clock
    first = _replanned_supervisor(tmp_path, clock)
    sup = _resume(first, 2, ScriptedRunner({"planning": [_replanning_hat]}))
    clock.at(600)
    asyncio.run(sup._step_planning(skip_planning=False))
    clock.at(660)
    sup._emit_task_changes()
    assert _id_moves(sup, "003") == [(None, "pending", 1), ("pending", "failed", 1),
                                     ("failed", "pending", 2)]
    _ruling(clock, 700, "003", "ruled in approach 2, nothing failed since",
            approach=2)
    clock.at(760)
    _set_statuses(sup, **{"001": "failed"})
    blocked, dead = sup._unreachable_task_ids(sup.run.read_tasks())
    assert (blocked, dead) == (["003"], ["001"])
    events = state.read_events(sup.run.root, types=resolver.CONTEXT_EVENT_TYPES)
    assert resolver.failure_ts(events, "003", 2) is None
    text = _section(sup._resolver_prompt("unreachable", blocked + dead),
                    "### Task 003")
    assert "operator ruling covering" not in text and "ruled in approach 2" not in text
    covering = sup._covering_amendments(blocked + dead)
    assert covering == {}
    assert resolver.amendment_backing(
        _SUCCESSOR_EDIT, covering, sup.run.read_tasks())[1] == []


def test_a_resume_after_the_ruling_keeps_the_current_failures_latest_ruling(
        tmp_path, config_dir, sub_second_clock):
    """Positive control across a resume, in the current approach: 003 fails,
    two rulings follow, the process restarts and runs a finalisation. The
    restart logs no creation, the failure stays where it was, and the latest
    ruling is still shown, enforced on a successor and accepted once carried."""
    clock = sub_second_clock
    sup = _replanned_supervisor(tmp_path, clock)            # 003 failed at 60
    _ruling(clock, 120, "003", "older ruling after the failure")
    latest = _ruling(clock, 180, "003", "latest ruling after the failure")
    clock.at(240)
    again = _resume(sup, 1)
    again._emit_task_changes()                              # the resumed diff
    assert [m for m in _id_moves(again, "003") if m[0] is None] == [
        (None, "pending", 1)]
    events = state.read_events(again.run.root,
                               types=resolver.CONTEXT_EVENT_TYPES)
    assert resolver.failure_ts(events, "003", 1) == "2026-01-01T10:01:00Z"
    text = _section(again._resolver_prompt("validation_exhausted", ["003"]),
                    "### Task 003")
    assert "latest ruling after the failure" in text and latest in text
    assert "older ruling" not in text
    covering = again._covering_amendments(["003"])
    assert sorted(covering) == ["003"] and covering["003"]["file"] == latest
    errors = resolver.amendment_backing(
        _SUCCESSOR_EDIT, covering, again.run.read_tasks())[1]
    assert errors and "003" in errors[0]
    carried = {"operations": [{"op": "task-insert", "task": {
        **_SUCCESSOR_EDIT["operations"][0]["task"],
        "successCriteria": "latest ruling after the failure"}}]}
    assert resolver.amendment_backing(
        carried, covering, again.run.read_tasks())[1] == []


def test_a_resumed_process_logs_real_moves_with_their_old_status(tmp_path):
    """The resumed diff's baseline is the log: an unchanged task logs nothing,
    a task the plan moved while no process ran logs the move from the status
    the log last recorded, and a new run's empty log is an empty baseline."""
    sup = make_supervisor(tmp_path / "run", run_id="resolver-hat", approach=1,
                          tasks=[{"id": "001", "status": "pending", "title": "a",
                                  "successCriteria": "x"},
                                 {"id": "002", "status": "pending", "title": "b",
                                  "successCriteria": "y"}])
    assert sup._last_task_snapshot == {}
    sup._emit_task_changes()
    _set_statuses(sup, **{"002": "failed"})
    doc = sup.run.read_tasks()
    doc["tasks"][0]["status"] = "in-progress"
    sup.run.write_tasks(doc)                    # moved while no process ran
    again = make_supervisor(sup.run.root, run_id="resolver-hat", approach=1)
    assert again._last_task_snapshot == {"001": "pending", "002": "failed"}
    before = len(state.read_events(sup.run.root, types=("task",)))
    again._emit_task_changes()
    new = state.read_events(sup.run.root, types=("task",))[before:]
    assert [(e["taskId"], e["oldStatus"], e["newStatus"]) for e in new] == [
        ("001", "pending", "in-progress")]


def test_an_older_engines_resume_re_log_is_not_a_new_instance():
    """Logs an engine wrote before the diff was seeded: a resume re-logged
    every task as a creation of its unchanged status. Mid-plan, the re-log of
    a failed task does not move its failure past the rulings on it; after a
    planning pass, the re-log of the old plan's failed task does not bring
    that failure back for the reused id; a real creation still starts anew."""
    fail = {"type": "task", "taskId": "003", "oldStatus": "pending",
            "newStatus": "failed", "approach": 1, "ts": "2026-01-01T10:00:00Z"}
    relog = {"type": "task", "taskId": "003", "newStatus": "failed",
             "approach": 1, "ts": "2026-01-01T10:30:00Z"}
    assert resolver.failure_ts([fail, relog], "003", 1) == "2026-01-01T10:00:00Z"
    after_plan = [
        fail,
        {"type": "phase", "phase": "planning", "approach": 2,
         "ts": "2026-01-01T11:00:00Z"},
        {**relog, "approach": 2, "ts": "2026-01-01T11:00:01Z"},
        {"type": "task", "taskId": "003", "oldStatus": "failed",
         "newStatus": "pending", "approach": 2, "ts": "2026-01-01T11:01:00Z"}]
    assert resolver.failure_ts(after_plan, "003", 2) is None
    created = [fail, {"type": "task", "taskId": "003", "newStatus": "pending",
                      "approach": 1, "ts": "2026-01-01T10:40:00Z"}]
    assert resolver.failure_ts(created, "003", 1) is None


# -- a steer pass that deletes a task and inserts another under its id -------------

def _steer_supervisor(tmp_path):
    """001 and 003, both pending; 003 is about to fail (the OLD instance)."""
    return make_supervisor(
        tmp_path / "run", run_id="resolver-hat", workspace="workspace",
        approach=1, iterations_used=1, iterations=40, vigilant=False,
        status={"state": "running"},
        tasks=[{"id": "001", "title": "prerequisite", "status": "pending",
                "successCriteria": "the prerequisite holds"},
               {"id": "003", "title": "the first 003", "status": "pending",
                "successCriteria": "the old task works"}])


def _steer_replace_003(sup) -> None:
    """One steer pass, through the steer hat's own tools: delete 003, then
    insert a different task under the same id waiting on 001. The engine's
    own end-of-iteration diff runs after it, as in a live iteration."""
    tools = state.STEER_HAT_TOOLS
    assert tools["task-delete"](sup.run, "003") == {
        "deleted": True, "taskId": "003"}
    assert tools["task-insert"](sup.run, {
        "id": "003", "title": "a different task under the reused id",
        "successCriteria": "the new dependent works",
        "dependsOn": ["001"]})["inserted"] is True
    sup._emit_task_changes()


def _old_003_failed_and_ruled(sup, clock) -> None:
    clock.at(0)
    sup._emit_task_changes()
    clock.at(60)
    _set_statuses(sup, **{"003": "failed"})
    _ruling(clock, 120, "003", "ruled on the old 003, after its failure")


def test_a_steer_delete_and_reinsert_under_one_id_is_a_new_instance_in_one_pass(
        tmp_path, config_dir, sub_second_clock):
    """The verify probe: the delete and the insert land in ONE steer pass, so
    the plan diff logs only `failed -> pending`. The insert itself records the
    new instance, so the new 003 -- which never failed -- gets neither the
    ruling on the old one in the prompt nor in the engine's check, and a
    successor of it is accepted without an amendment identity."""
    clock = sub_second_clock
    sup = _steer_supervisor(tmp_path)
    _old_003_failed_and_ruled(sup, clock)
    clock.at(300)
    _steer_replace_003(sup)
    clock.at(400)
    _set_statuses(sup, **{"001": "failed"})
    moves = [(e.get("oldStatus"), e.get("newStatus"), bool(e.get("newInstance")))
             for e in state.read_events(sup.run.root, types=("task",))
             if e.get("taskId") == "003"]
    assert (None, "pending", True) in moves, moves   # the durable boundary
    blocked, dead = sup._unreachable_task_ids(sup.run.read_tasks())
    assert (blocked, dead) == (["003"], ["001"])
    events = state.read_events(sup.run.root, types=resolver.CONTEXT_EVENT_TYPES)
    assert resolver.failure_ts(events, "003", 1) is None
    text = _section(sup._resolver_prompt("unreachable", blocked + dead),
                    "### Task 003")
    assert "operator ruling covering" not in text
    assert "ruled on the old 003" not in text
    covering = sup._covering_amendments(blocked + dead)
    assert covering == {}
    backed, errors = resolver.amendment_backing(
        _SUCCESSOR_EDIT, covering, sup.run.read_tasks())
    assert (backed, errors) == ([], [])


def test_a_reinserted_ids_later_failure_enables_its_latest_ruling_only(
        tmp_path, config_dir, sub_second_clock):
    """Positive control: the new 003 fails after the reinsert; of the rulings
    on 003 only those after THAT failure are eligible, the latest is shown,
    enforced on a successor and the one recorded."""
    clock = sub_second_clock
    sup = _steer_supervisor(tmp_path)
    _old_003_failed_and_ruled(sup, clock)
    clock.at(300)
    _steer_replace_003(sup)
    _ruling(clock, 340, "003", "ruled after the reinsert, before any failure")
    clock.at(400)
    _set_statuses(sup, **{"001": "failed", "003": "failed"})
    _ruling(clock, 460, "003", "older ruling after the new failure")
    latest = _ruling(clock, 500, "003", "latest ruling after the new failure")
    text = _section(sup._resolver_prompt("validation_exhausted", ["001", "003"]),
                    "### Task 003")
    assert "latest ruling after the new failure" in text and latest in text
    for stale in ("ruled on the old 003", "before any failure", "older ruling"):
        assert stale not in text
    covering = sup._covering_amendments(["001", "003"])
    assert sorted(covering) == ["003"] and covering["003"]["file"] == latest
    errors = resolver.amendment_backing(
        _SUCCESSOR_EDIT, covering, sup.run.read_tasks())[1]
    assert errors and "003" in errors[0]
    carried = {"operations": [{"op": "task-insert", "task": {
        **_SUCCESSOR_EDIT["operations"][0]["task"],
        "successCriteria": "latest ruling after the new failure"}}]}
    backed, errors = resolver.amendment_backing(
        carried, covering, sup.run.read_tasks())
    assert errors == [] and [(b["taskId"], b["file"]) for b in backed] == [
        ("003", latest)]


def test_a_reinsert_after_the_old_instance_was_set_pending_is_still_a_new_instance(
        tmp_path, config_dir, sub_second_clock):
    """The creation event names `pending`, the status the log last recorded
    for 003 after an edit put the failed task back to pending: the insert is
    a creation all the same, not a resume's re-log of an unchanged status."""
    clock = sub_second_clock
    sup = _steer_supervisor(tmp_path)
    _old_003_failed_and_ruled(sup, clock)
    clock.at(200)
    _set_statuses(sup, **{"003": "pending"})
    clock.at(300)
    _steer_replace_003(sup)
    clock.at(400)
    _set_statuses(sup, **{"001": "failed"})
    events = state.read_events(sup.run.root, types=resolver.CONTEXT_EVENT_TYPES)
    assert resolver.failure_ts(events, "003", 1) is None
    assert sup._covering_amendments(["001", "003"]) == {}


def test_a_resumed_process_reads_a_steer_reinsert_boundary_from_the_log(
        tmp_path, config_dir, sub_second_clock):
    """The boundary is in the log, not in process memory: a fresh supervisor
    over the same run dir gives the old instance's ruling no authority, and a
    task that was reinserted does not shield an UNRELATED task's failure."""
    clock = sub_second_clock
    sup = _steer_supervisor(tmp_path)
    _old_003_failed_and_ruled(sup, clock)
    clock.at(300)
    _steer_replace_003(sup)
    clock.at(400)
    _set_statuses(sup, **{"001": "failed"})
    _ruling(clock, 450, "001", "ruled on 001 after its failure")
    again = make_supervisor(sup.run.root, run_id="resolver-hat",
                            workspace="workspace", approach=1)
    covering = again._covering_amendments(["001", "003"])
    assert sorted(covering) == ["001"]


def test_a_creation_marked_as_a_new_instance_is_never_a_re_log():
    """Log-level: the same creation event WITHOUT the marker is the old
    engine's re-log and keeps the failure; WITH it, the instance starts there.
    A plain id-reuse insert of a never-failed id changes nothing."""
    fail = {"type": "task", "taskId": "003", "oldStatus": "pending",
            "newStatus": "failed", "approach": 1, "ts": "2026-01-01T10:00:00Z"}
    again = {"type": "task", "taskId": "003", "newStatus": "failed",
             "approach": 1, "ts": "2026-01-01T10:30:00Z"}
    assert resolver.failure_ts([fail, again], "003", 1) == "2026-01-01T10:00:00Z"
    assert resolver.failure_ts([fail, {**again, "newStatus": "pending"}],
                               "003", 1) is None       # pending is a creation
    relog_pending = [{**fail, "newStatus": "pending", "oldStatus": "failed"},
                     {**again, "newStatus": "pending"}]
    assert resolver.failure_ts(relog_pending, "003", 1) is None
    prior = [fail, {"type": "task", "taskId": "003", "oldStatus": "failed",
                    "newStatus": "pending", "approach": 1,
                    "ts": "2026-01-01T10:10:00Z"}]
    unmarked = {**again, "newStatus": "pending"}
    assert resolver.failure_ts(prior + [unmarked], "003", 1) == (
        "2026-01-01T10:00:00Z")                  # a re-log of the same status
    marked = {**unmarked, "newInstance": True}
    assert resolver.failure_ts(prior + [marked], "003", 1) is None
    later = {"type": "task", "taskId": "003", "oldStatus": "pending",
             "newStatus": "failed", "approach": 1, "ts": "2026-01-01T11:00:00Z"}
    assert resolver.failure_ts(prior + [marked, later], "003", 1) == (
        "2026-01-01T11:00:00Z")
    other = {"type": "task", "taskId": "004", "oldStatus": None,
             "newStatus": "pending", "newInstance": True,
             "ts": "2026-01-01T10:20:00Z"}
    assert resolver.failure_ts([fail, other], "003", 1) == "2026-01-01T10:00:00Z"
