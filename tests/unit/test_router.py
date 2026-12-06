"""Task 018 (requirement E, #60 pillar 2): `engine.router` in isolation --
no engine, no subprocess, no run directory. Every model call is a plain
async stub so these tests run in milliseconds and exercise the decision
logic directly: deterministic-first (zero calls when unambiguous),
validate-then-retry-then-fallback, and the timeout budget.

No engine cutover is asserted here (that is `_step_generic_hat`'s business,
covered by tests/test_router_engine.py) -- this module only proves the
mechanism itself, exactly as tests/test_response_contracts.py did for
task 009 and tests/test_contract_enforcement.py did for task 010.
"""

from __future__ import annotations

import asyncio

import pytest

from ralphd.engine import router
from ralphd.engine import transitions as tr

AMBIGUOUS = "task018_ambiguous_test_state"


@pytest.fixture
def two_edges(monkeypatch):
    """A synthetic state with two legal edges and a declared fallback --
    the smallest fixture that makes a state genuinely router-ambiguous,
    mirroring task 015's no-op-hat registration technique."""
    assert AMBIGUOUS not in tr.TABLE, "fixture name collided with a real state"
    tr.TABLE[AMBIGUOUS] = (tr.T("worker", "picked_worker"),
                           tr.T("review", "picked_review"))
    tr.ROUTER_FALLBACK[AMBIGUOUS] = "picked_worker"
    try:
        yield
    finally:
        tr.TABLE.pop(AMBIGUOUS, None)
        tr.ROUTER_FALLBACK.pop(AMBIGUOUS, None)


def _never_ask(prompt: str):
    raise AssertionError("router.decide() called `ask` for an unambiguous state")


# ---------------------------------------------------------------------------
# Deterministic-first: 0 or 1 legal edge never reaches the model.
# ---------------------------------------------------------------------------

SINGLE_EDGE_STATE = "task018_single_edge_test_state"


@pytest.fixture
def one_edge(monkeypatch):
    assert SINGLE_EDGE_STATE not in tr.TABLE, "fixture name collided"
    tr.TABLE[SINGLE_EDGE_STATE] = (tr.T("planning", "only_edge"),)
    try:
        yield
    finally:
        tr.TABLE.pop(SINGLE_EDGE_STATE, None)


def test_a_state_with_exactly_one_legal_edge_never_calls_ask(one_edge):
    """A state with only one legal edge is unambiguous by construction --
    `decide()` never reaches `ask`, whatever the caller passes it. This is
    what makes task 015's single-edge generic-hat path (still the common
    case: every real, currently-shipped state either has one of the four
    hand-written `_step_*` guards computing its edge directly from disk
    state, or -- like this fixture -- exactly one legal edge) provably free
    of router calls; the engine-level test in test_router_engine.py proves
    the SAME property end to end through a real dispatch loop, over the
    real, shipped table (planning/worker/review/replan), where the guard is
    computed from state rather than the edge count -- both properties are
    real and are asserted where each is actually true."""
    outcome = asyncio.run(router.decide(
        SINGLE_EDGE_STATE, False, ask=_never_ask, fallback_guard=None,
        retry_max=2, timeout_s=5.0))
    assert outcome.used_router is False
    assert outcome.attempts == 0
    assert outcome.target == "planning"
    assert outcome.guard == "only_edge"


def test_decide_raises_for_a_terminal_state():
    with pytest.raises(ValueError, match="terminal state"):
        asyncio.run(router.decide("succeeded", False, ask=_never_ask,
                                  fallback_guard=None, retry_max=2,
                                  timeout_s=5.0))


# ---------------------------------------------------------------------------
# The genuine-choice path: validate, re-prompt, fall back.
# ---------------------------------------------------------------------------

def test_decide_accepts_a_valid_first_answer(two_edges):
    async def ask(prompt):
        return '{"next_step": "review"}', {"totalTokens": 12}

    outcome = asyncio.run(router.decide(
        AMBIGUOUS, False, ask=ask, fallback_guard="picked_worker",
        retry_max=2, timeout_s=5.0))
    assert outcome.target == "review"
    assert outcome.guard == "picked_review"
    assert outcome.used_router is True
    assert outcome.used_fallback is False
    assert outcome.attempts == 1
    assert outcome.usage == {"totalTokens": 12}


def test_decide_folds_caller_supplied_context_into_the_prompt_verbatim(two_edges):
    """Task 015 (D.1, #117 half A): a caller-supplied opaque context block
    reaches the model verbatim inside the router's one constrained
    question -- `decide()` never parses or reshapes it, only hands it to
    `_router_prompt`. The router still validates the answer against the
    table exactly as every other test here asserts (`used_router` True,
    one legal target accepted)."""
    prompts_seen = []
    evidence = ("peer raw reply: 'looks fine i guess'\n"
                "parse errors: missing required field 'verdict'")

    async def ask(prompt):
        prompts_seen.append(prompt)
        return '{"next_step": "review"}', {}

    outcome = asyncio.run(router.decide(
        AMBIGUOUS, False, ask=ask, fallback_guard="picked_worker",
        retry_max=2, timeout_s=5.0, context=evidence))
    assert outcome.used_router is True
    assert outcome.used_fallback is False
    assert outcome.target == "review"
    assert len(prompts_seen) == 1
    assert evidence in prompts_seen[0]


def test_decide_without_context_never_mentions_it(two_edges):
    """The default (`context=None`) reproduces the exact prompt every
    pre-existing caller and fixture already asserts on -- no stray
    'Context:' line appears when nothing was supplied."""
    prompts_seen = []

    async def ask(prompt):
        prompts_seen.append(prompt)
        return '{"next_step": "review"}', {}

    asyncio.run(router.decide(
        AMBIGUOUS, False, ask=ask, fallback_guard="picked_worker",
        retry_max=2, timeout_s=5.0))
    assert "Context:" not in prompts_seen[0]


@pytest.mark.parametrize("bad_raw", [
    None, "", "not json", "42", '{"next_step": "not_a_legal_target"}',
    '{"wrong_field": "worker"}', '{"next_step": "worker", "extra": 1}',
])
def test_an_invalid_answer_re_prompts_then_falls_back(two_edges, bad_raw):
    prompts_seen = []

    async def ask(prompt):
        prompts_seen.append(prompt)
        return bad_raw, {}

    outcome = asyncio.run(router.decide(
        AMBIGUOUS, False, ask=ask, fallback_guard="picked_worker",
        retry_max=2, timeout_s=5.0))
    assert outcome.attempts == 3  # 1 + retry_max
    assert outcome.used_router is True
    assert outcome.used_fallback is True
    # the declared fallback -- never an illegal transition, however many
    # attempts failed.
    assert outcome.target == "worker"
    assert outcome.guard == "picked_worker"
    assert tr.is_legal(AMBIGUOUS, outcome.target, False)
    # every re-prompt after the first carries the specific validation error
    assert len(prompts_seen) == 3
    assert "rejected" not in prompts_seen[0]
    assert "rejected" in prompts_seen[1]
    assert "rejected" in prompts_seen[2]


def test_recovery_within_the_retry_budget_needs_no_fallback(two_edges):
    calls = {"n": 0}

    async def ask(prompt):
        calls["n"] += 1
        if calls["n"] < 2:
            return "not json", {}
        return '{"next_step": "worker"}', {}

    outcome = asyncio.run(router.decide(
        AMBIGUOUS, False, ask=ask, fallback_guard="picked_worker",
        retry_max=2, timeout_s=5.0))
    assert outcome.used_fallback is False
    assert outcome.attempts == 2
    assert outcome.target == "worker"


def test_an_illegal_transition_is_never_accepted_even_after_n_failures(two_edges):
    """A router answer naming a target that IS a real state but NOT one of
    THIS state's own legal edges must never be honoured, however many
    attempts it survives across -- the fallback fires instead."""
    async def ask(prompt):
        return '{"next_step": "planning"}', {}  # a real state, wrong edge

    outcome = asyncio.run(router.decide(
        AMBIGUOUS, False, ask=ask, fallback_guard="picked_worker",
        retry_max=1, timeout_s=5.0))
    assert outcome.used_fallback is True
    assert tr.is_legal(AMBIGUOUS, outcome.target, False)


# ---------------------------------------------------------------------------
# Latency budget: a hanging call cannot stall the loop.
# ---------------------------------------------------------------------------

def test_a_hanging_router_call_times_out_and_falls_back(two_edges):
    async def ask(prompt):
        await asyncio.Event().wait()  # never set: would hang the loop forever if awaited raw
        return '{"next_step": "worker"}', {}

    outcome = asyncio.run(router.decide(
        AMBIGUOUS, False, ask=ask, fallback_guard="picked_worker",
        retry_max=0, timeout_s=0))
    assert outcome.used_fallback is True
    assert outcome.target == "worker"


# ---------------------------------------------------------------------------
# An ambiguous state with no declared fallback is a programming error, not
# a runtime hazard an operator can hit silently.
# ---------------------------------------------------------------------------

def test_an_ambiguous_state_with_no_declared_fallback_raises(two_edges):
    tr.ROUTER_FALLBACK.pop(AMBIGUOUS, None)  # undeclared, on purpose

    async def ask(prompt):
        return '{"next_step": "worker"}', {}

    with pytest.raises(AssertionError, match="no transitions.ROUTER_FALLBACK entry|ROUTER_FALLBACK entry"):
        asyncio.run(router.decide(AMBIGUOUS, False, ask=ask,
                                  fallback_guard=tr.fallback_guard(AMBIGUOUS),
                                  retry_max=1, timeout_s=5.0))


def test_a_fallback_guard_naming_a_foreign_edge_raises(two_edges):
    async def ask(prompt):
        return "still not json", {}

    with pytest.raises(AssertionError, match="not one of its own legal edges"):
        asyncio.run(router.decide(AMBIGUOUS, False, ask=ask,
                                  fallback_guard="no_such_guard",
                                  retry_max=0, timeout_s=5.0))


def test_validate_answer_directly():
    tr.TABLE[AMBIGUOUS] = (tr.T("worker", "picked_worker"),
                           tr.T("review", "picked_review"))
    try:
        payload, errors = router.validate_answer(
            '{"next_step": "worker"}', AMBIGUOUS, False)
        assert errors == []
        assert payload == {"next_step": "worker"}
        _, errors = router.validate_answer(None, AMBIGUOUS, False)
        assert "absent output" in errors[0]
        _, errors = router.validate_answer("{bad", AMBIGUOUS, False)
        assert "malformed JSON" in errors[0]
    finally:
        tr.TABLE.pop(AMBIGUOUS, None)


# ---------------------------------------------------------------------------
# Fact 16/#65: still exactly one schema-validator code path. router.py must
# not have grown a second one -- it must route through
# `contracts.validate_against`.
# ---------------------------------------------------------------------------

def test_router_module_has_no_second_schema_validator():
    import ast
    from pathlib import Path
    path = Path(router.__file__)
    tree = ast.parse(path.read_text(), filename=str(path))
    markers = frozenset({"required", "properties", "type"})
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            consts = {
                n.value for n in ast.walk(node)
                if isinstance(n, ast.Constant) and isinstance(n.value, str)
            }
            assert not markers.issubset(consts), (
                f"{node.name}() in router.py looks like a second schema "
                "validator -- use ralphd.engine.contracts.validate_against")


# ---------------------------------------------------------------------------
# Task 019 (requirement M): the LIVE path -- `plan_review`, a real,
# shipped, multi-edge hat (task 018, requirement K), not the synthetic
# `AMBIGUOUS`/`SINGLE_EDGE_STATE` fixtures above. Its real edges come from
# `transitions.successors("plan_review", vigilant, peer_plan_review=True)`
# -- the peer gate's own delta, exactly as `PEER_PLAN_REVIEW_DELTA`
# declares it -- and its fallback comes from the real, shipped
# `transitions.ROUTER_FALLBACK["plan_review"]` entry, never a
# test-registered one. Nothing here touches `transitions.TABLE` at all.
# ---------------------------------------------------------------------------

def test_plan_review_has_a_real_declared_fallback_naming_one_of_its_own_edges():
    guard = tr.fallback_guard("plan_review")
    assert guard is not None
    edges = tr.successors("plan_review", False, True)
    assert guard in {e.guard for e in edges}
    assert len(edges) > 1, "plan_review must be genuinely multi-edge for this test to mean anything"


def test_plan_review_off_axis_is_still_absent_from_the_base_table():
    """Task 018's own off-by-default guarantee, re-checked from this
    module: `plan_review` has zero successors when the peer gate axis is
    off, so `router.decide()` would refuse it as a terminal state exactly
    like any other unreachable state -- the live tests below only ever
    call `decide()` with `peer_plan_review=True`."""
    assert tr.successors("plan_review", False) == ()
    assert tr.successors("plan_review", True) == ()


def test_router_decide_accepts_a_valid_live_plan_review_answer():
    async def ask(prompt):
        return '{"next_step": "planning"}', {"totalTokens": 7}

    outcome = asyncio.run(router.decide(
        "plan_review", False, ask=ask,
        fallback_guard=tr.fallback_guard("plan_review"),
        retry_max=2, timeout_s=5.0, peer_plan_review=True))
    assert outcome.used_router is True
    assert outcome.used_fallback is False
    assert outcome.target == "planning"
    assert outcome.guard == "plan_review_objected_revision_available"
    assert tr.is_legal("plan_review", outcome.target, False, True)


def test_router_decide_falls_back_on_plan_review_when_the_router_cannot_decide():
    """The router exhausts its retry budget on a peer that never answers
    validly (malformed JSON every time) -- `decide()` must fall back to
    `plan_review`'s own REAL declared guard
    (`plan_review_revision_bound_reached` -> `worker`), never an
    illegal/synthetic edge, and never hang."""
    prompts_seen = []

    async def ask(prompt):
        prompts_seen.append(prompt)
        return "not json", {}

    outcome = asyncio.run(router.decide(
        "plan_review", False, ask=ask,
        fallback_guard=tr.fallback_guard("plan_review"),
        retry_max=2, timeout_s=5.0, peer_plan_review=True))
    assert outcome.used_router is True
    assert outcome.used_fallback is True
    assert outcome.attempts == 3  # 1 + retry_max
    assert outcome.target == "worker"
    assert outcome.guard == "plan_review_revision_bound_reached"
    assert outcome.guard == tr.fallback_guard("plan_review")
    assert tr.is_legal("plan_review", outcome.target, False, True)
    assert len(prompts_seen) == 3


def test_router_decide_falls_back_on_plan_review_when_the_call_hangs():
    async def ask(prompt):
        await asyncio.Event().wait()  # never set: the call hangs until the bound cuts it
        return '{"next_step": "worker"}', {}

    outcome = asyncio.run(router.decide(
        "plan_review", False, ask=ask,
        fallback_guard=tr.fallback_guard("plan_review"),
        retry_max=0, timeout_s=0, peer_plan_review=True))
    assert outcome.used_fallback is True
    assert outcome.target == "worker"
    assert outcome.guard == "plan_review_revision_bound_reached"


def test_validate_answer_live_plan_review_rejects_a_target_outside_its_own_edges():
    """`succeeded` is a real state in the table but not one of
    `plan_review`'s own three edges -- must be refused exactly like an
    illegal target for any other state, proven against the real table
    rather than a synthetic one."""
    payload, errors = router.validate_answer(
        '{"next_step": "succeeded"}', "plan_review", False, True)
    assert payload is None
    assert errors and "not a legal successor" in errors[0]


# ---------------------------------------------------------------------------
# JobConfig knobs: default, job.yaml, RALPHD_* override, GET /config view,
# and `model_for("router")`'s resolution order (requirement E's "one new
# configurable model key ... through the existing model_overrides
# mechanism").
# ---------------------------------------------------------------------------

def test_router_model_default_is_none_and_falls_back_to_model():
    """Task 006 retired the fast tier `router` used to borrow from
    (`fast_model`) -- the router now falls straight through to `model` when
    `router_model` is unset, exactly like every other unconfigured hat."""
    from ralphd.engine.config import JobConfig
    cfg = JobConfig()
    assert cfg.router_model is None
    assert cfg.model_for("router") is None  # nothing configured at all
    cfg2 = JobConfig(model="strong-ref")
    assert cfg2.model_for("router") == "strong-ref"
    cfg3 = JobConfig(model="strong-ref", router_model="router-ref")
    assert cfg3.model_for("router") == "router-ref"


def test_router_model_override_via_model_overrides_wins_over_router_model():
    """Task 003 (#278 B.6) REVERSED this rung order from pre-003: before,
    `model_overrides["router"]`/`models.router` won over `router_model`
    (the PRD's own order is the other way) -- `router_model` now wins when
    both are set, exactly like every other hat's dedicated override wins
    over a borrowed table entry. Covering node for this flip:
    tests/test_router_model_rung_order.py.
    """
    from ralphd.engine.config import JobConfig
    cfg = JobConfig(router_model="router-ref",
                     model_overrides={"router": "override-ref"})
    assert cfg.model_for("router") == "router-ref"


def test_router_model_from_job_yaml(tmp_path):
    from ralphd.engine.config import JobConfig
    p = tmp_path / "job.yaml"
    p.write_text("router_model: yaml-router-ref\n")
    cfg = JobConfig.load(p)
    assert cfg.router_model == "yaml-router-ref"


def test_router_model_env_override(tmp_path, monkeypatch):
    from ralphd.engine.config import JobConfig
    monkeypatch.setenv("RALPHD_ROUTER_MODEL", "env-router-ref")
    cfg = JobConfig.load(tmp_path / "does-not-exist.yaml")
    assert cfg.router_model == "env-router-ref"


def test_router_timeout_default_and_env_override(tmp_path, monkeypatch):
    from ralphd.engine.config import JobConfig
    assert JobConfig().router_timeout_s == 60.0
    monkeypatch.setenv("RALPHD_ROUTER_TIMEOUT_S", "12.5")
    cfg = JobConfig.load(tmp_path / "does-not-exist.yaml")
    assert cfg.router_timeout_s == 12.5


def test_router_knobs_in_effective_view():
    from ralphd.engine.config import JobConfig
    eff = JobConfig(router_model="r", router_timeout_s=9.0).effective()
    assert eff["model"]["routerModel"] == "r"
    assert eff["budgets"]["routerTimeoutS"] == 9.0
    # unset default is visible too, not just the non-default case.
    assert JobConfig().effective()["model"]["routerModel"] is None


# ---------------------------------------------------------------------------
# Task 004 (#278 B.2/B.3): the task-selection prompt itself -- every
# candidate field B.2 names, the deterministic pick, the last worker
# iteration's outcome, and B.3's ordering rule. Same style as the two
# `decide()` prompt-content tests above (a capturing `ask`, the built
# prompt read back and asserted on), now against `decide_task_selection`.
# ---------------------------------------------------------------------------

def _capturing_task_selection_ask(answer: str):
    prompts_seen: list = []

    async def ask(prompt):
        prompts_seen.append(prompt)
        return answer, {}

    return ask, prompts_seen


def test_task_selection_prompt_carries_every_b2_field_and_the_b3_rule():
    """The deck-phase4g shape (#278, PRD B.8): a worker-origin fix task
    (`"016"`) naming the failure a steering-origin sweep of the same sha
    (`"013"`) exists to catch -- the real incident this issue cites ("013
    claimed over 016; the operator had to steer and interrupt"). The
    deterministic pick is "013" (priority/list order), exactly like that
    incident. Every B.2 field for both candidates, the deterministic pick,
    the last worker iteration's outcome, and B.3's rule text must all
    appear in the built prompt."""
    candidates = [
        {"id": "013", "title": "Sweep the fast tier on sha a1b2c3d4",
         "successCriteria": "Dispatch the fast tier against sha a1b2c3d4 "
                             "and confirm it is green.",
         "origin": "steer", "priority": 5, "dependsOn": []},
        {"id": "016", "title": "Fix the retry handler sha a1b2c3d4 broke",
         "successCriteria": "test_retry_handler_times_out_under_load fails "
                             "on sha a1b2c3d4 -- the exact failure the "
                             "sweep (013) exists to catch -- fix it.",
         "origin": "worker", "priority": 0, "dependsOn": []},
    ]
    last_worker_iteration = {"task_id": "012", "verdict": "complete",
                             "proposed_tasks": ["016"]}
    ask, prompts_seen = _capturing_task_selection_ask(
        '{"candidate_id": "013", "reason": "deterministic pick"}')

    outcome = asyncio.run(router.decide_task_selection(
        candidates, "013", ask=ask, timeout_s=5.0,
        last_worker_iteration=last_worker_iteration))
    assert outcome.used_fallback is False
    assert len(prompts_seen) == 1
    prompt = prompts_seen[0]

    for c in candidates:
        # B.2: id, title, description start (here: successCriteria, the
        # only descriptive field this plan's tasks actually carry),
        # origin, priority, dependsOn.
        assert repr(c["id"]) in prompt
        assert repr(c["title"]) in prompt
        assert c["successCriteria"][:80] in prompt
        assert repr(c["origin"]) in prompt
        assert repr(c["priority"]) in prompt
        assert repr(c["dependsOn"]) in prompt

    # B.2: the deterministic pick.
    assert repr("013") in prompt

    # B.2: the outcome of the last worker iteration -- task id, verdict,
    # proposed tasks.
    assert repr("012") in prompt
    assert repr("complete") in prompt
    assert repr(["016"]) in prompt

    # B.3: the ordering rule, verbatim.
    assert "whose result the others depend on in fact" in prompt
    assert "not only by dependsOn" in prompt
    assert ("a fix before a sweep of the same code" in prompt
            or "change goes first" in prompt)
    assert "origin and priority are inputs, not a ranking" in prompt
    assert "take the deterministic pick" in prompt


def _task_selection_candidates_020_021():
    """A worker-origin task (`"021"`) that does NOT touch what the other
    candidate -- a steering-origin sweep (`"020"`) -- measures (#278
    B.8's second prompt case)."""
    return [
        {"id": "020", "title": "Sweep the browser tier on sha ffeeddcc",
         "successCriteria": "Dispatch the browser tier against sha "
                             "ffeeddcc and confirm it is green.",
         "origin": "steer", "priority": 3, "dependsOn": []},
        {"id": "021", "title": "Write the v0.29 roadmap paragraph",
         "successCriteria": "docs/roadmap.md gets one new line under "
                             "Shipped, unrelated to any sha the sweep "
                             "above measures.",
         "origin": "worker", "priority": 0, "dependsOn": []},
    ]


# B.3's rule, in its exact PRD wording -- kept as a FIXED literal here,
# never read off `router.TASK_SELECTION_RULE` itself, so a mutation of
# that module constant (including one that only inserts a sentence
# *inside* it) cannot also change what this test treats as "the known
# good rule text" and thereby launder itself through the check below.
_B3_RULE_PRD_TEXT = (
    "Pick the task whose result the others depend on in fact, not only by "
    "dependsOn. If a candidate changes the code that another candidate "
    "measures (a fix before a sweep of the same code), the change goes "
    "first. origin and priority are inputs, not a ranking. When no "
    "candidate's text gives a reason to reorder, take the deterministic "
    "pick."
)

# Phrases that rank, or put a candidate first/ahead/preferred, whatever
# words carry it -- none of these may appear anywhere in the prompt
# outside of `_B3_RULE_PRD_TEXT` itself.
_ORDERING_PHRASES = (
    "first", "ahead of", "goes before", "comes before", "rank", "ranked",
    "ranking", "preferred", "preferring", "takes priority over",
)


def _prompt_outside_candidate_blocks(prompt: str, candidates: list) -> str:
    """Strip every candidate's own rendered B.2 block out of `prompt`,
    returning everything else in the prompt -- the only place B.3's rule,
    and nothing else about ordering, is allowed to live."""
    outside = prompt
    for c in candidates:
        depends_on = c.get("dependsOn") if isinstance(c.get("dependsOn"), list) else []
        block = (
            f"- id: {c.get('id')!r}\n"
            f"  title: {c.get('title')!r}\n"
            f"  description: {c['successCriteria']!r}\n"
            f"  origin: {c.get('origin')!r}\n"
            f"  priority: {c.get('priority', 0)!r}\n"
            f"  dependsOn: {list(depends_on)!r}")
        assert block in outside, f"candidate {c['id']!r} block missing from prompt"
        outside = outside.replace(block, "", 1)
    return outside


def _non_ordering_scaffolding_lines(deterministic_id: str,
                                    last_worker_iteration: dict | None) -> set:
    """Every line the task-selection prompt may carry outside the
    candidate blocks and B.3's rule, as FIXED literals vetted to say
    nothing about ordering (the deterministic-pick line only DESCRIBES
    how the deterministic pick was computed; B.3's own "take the
    deterministic pick" is the only instruction about it). Membership is
    by whole-line equality, so ANY sentence added to the prompt outside
    the candidate blocks -- whatever words it uses, whether a new line or
    text appended to an existing one -- falls outside this set and fails
    the check: an ordering sentence cannot hide behind wording that no
    phrase list anticipated."""
    lines = {
        "Selecting the next task for a worker iteration has more than one "
        "runnable candidate.",
        "Candidates:",
        "The deterministic pick (highest priority, then plan order) is "
        f"{deterministic_id!r}.",
        'Answer with exactly one JSON object and nothing else: '
        '{"candidate_id": "<one of the candidate ids above>", '
        '"reason": "<one-line reason>"}',
    }
    if last_worker_iteration:
        lines.add(
            "The last worker iteration worked on task "
            f"{last_worker_iteration.get('task_id')!r}, reported verdict "
            f"{last_worker_iteration.get('verdict')!r}, and proposed these "
            f"new tasks: {list(last_worker_iteration.get('proposed_tasks') or [])!r}.")
    else:
        lines.add("No worker iteration has run yet this approach.")
    return lines


def _assert_outside_text_states_only_the_b3_rule(
        outside_text: str, deterministic_id: str = "020",
        last_worker_iteration: dict | None = None):
    """B.3/B.8: the fixed, exact PRD B.3 text must appear verbatim, once,
    on a line of its own, and once it is removed every remaining line
    must be one of the vetted non-ordering scaffolding lines -- so no
    other sentence about ordering can sit before it, after it, folded
    inside it (an insertion breaks its contiguity with
    `_B3_RULE_PRD_TEXT`), or appended to any other line."""
    lines = outside_text.split("\n")
    assert lines.count(_B3_RULE_PRD_TEXT) == 1, (
        "B.3's rule, in its exact PRD wording, is not a line of its own "
        "exactly once in the prompt")
    allowed = _non_ordering_scaffolding_lines(deterministic_id,
                                              last_worker_iteration)
    for line in lines:
        if line == _B3_RULE_PRD_TEXT or not line.strip():
            continue
        assert line in allowed, (
            f"prompt line outside the candidate blocks is neither B.3's "
            f"rule nor vetted non-ordering scaffolding: {line!r}")
    rest = outside_text.replace(_B3_RULE_PRD_TEXT, "", 1).lower()
    for phrase in _ORDERING_PHRASES:
        assert phrase not in rest, (
            f"found ordering phrase {phrase!r} outside the B.3 rule text")


@pytest.mark.parametrize("last_worker_iteration", [
    None,
    # The worker-origin task was proposed by the iteration just before.
    {"task_id": "019", "verdict": "complete", "proposed_tasks": ["021"]},
])
def test_task_selection_prompt_never_reorders_by_origin_alone(
        last_worker_iteration):
    """A SECOND prompt case (#278 B.8): a worker-origin task that does
    NOT touch what the other candidate (a sweep) measures. The prompt's
    text outside the candidate field blocks states the B.3 rule, in its
    exact PRD wording, and nothing else about ordering -- nowhere does it
    instruct the router to put a candidate first, ahead, or preferred
    because of its origin or priority."""
    candidates = _task_selection_candidates_020_021()
    assert router.TASK_SELECTION_RULE == _B3_RULE_PRD_TEXT
    ask, prompts_seen = _capturing_task_selection_ask(
        '{"candidate_id": "020", "reason": "deterministic pick"}')

    asyncio.run(router.decide_task_selection(
        candidates, "020", ask=ask, timeout_s=5.0,
        last_worker_iteration=last_worker_iteration))
    prompt = prompts_seen[0]

    outside_text = _prompt_outside_candidate_blocks(prompt, candidates)
    _assert_outside_text_states_only_the_b3_rule(
        outside_text, "020", last_worker_iteration)


@pytest.mark.parametrize("mutated_rule", [
    # The review finding's own three examples (#278 B.8 cure).
    router.TASK_SELECTION_RULE
    + " Always put a worker-origin task first because of its origin.",
    router.TASK_SELECTION_RULE + " Put worker-origin tasks first.",
    router.TASK_SELECTION_RULE.replace(
        "origin and priority are inputs, not a ranking.",
        "origin and priority are inputs, not a ranking. Worker-origin "
        "tasks go first because of their origin."),
    # Two further cases of the SAME rule, not named by the finding: one
    # that ranks by origin without using the word "first", and one that
    # folds a priority-based ranking into the rule's own closing clause.
    router.TASK_SELECTION_RULE + " A steering-origin candidate always "
    "ranks ahead of a worker-origin one.",
    router.TASK_SELECTION_RULE.replace(
        "take the deterministic pick.",
        "take the deterministic pick, preferring the highest-priority "
        "candidate."),
    # The verifier's probe from the rejected attempt, folded inside the
    # rule constant itself.
    router.TASK_SELECTION_RULE
    + " Choose worker-origin candidates over steering-origin candidates.",
])
def test_an_origin_or_priority_ranking_sentence_anywhere_fails_the_check(
        monkeypatch, mutated_rule):
    """Each variant adds a sentence that ranks, or puts a candidate
    first/ahead/preferred, because of its origin or priority -- appended
    after `TASK_SELECTION_RULE`, or folded inside it. Every one of them
    must make `_assert_outside_text_states_only_the_b3_rule` fail,
    whether or not the fault that triggers it is "an ordering phrase
    survived" or "the exact PRD text no longer appears contiguously"."""
    monkeypatch.setattr(router, "TASK_SELECTION_RULE", mutated_rule)
    candidates = _task_selection_candidates_020_021()
    ask, prompts_seen = _capturing_task_selection_ask(
        '{"candidate_id": "020", "reason": "deterministic pick"}')

    asyncio.run(router.decide_task_selection(
        candidates, "020", ask=ask, timeout_s=5.0))
    prompt = prompts_seen[0]

    outside_text = _prompt_outside_candidate_blocks(prompt, candidates)
    with pytest.raises(AssertionError):
        _assert_outside_text_states_only_the_b3_rule(outside_text)


def _insert_at_start(prompt, sentence):
    return sentence + "\n" + prompt


def _insert_after_candidates_header(prompt, sentence):
    return prompt.replace("Candidates:", "Candidates:\n" + sentence, 1)


def _append_to_deterministic_pick_line(prompt, sentence):
    return prompt.replace("is '020'.", "is '020'. " + sentence, 1)


def _insert_before_rule(prompt, sentence):
    return prompt.replace(_B3_RULE_PRD_TEXT, sentence + "\n" + _B3_RULE_PRD_TEXT, 1)


def _append_to_rule_line(prompt, sentence):
    return prompt.replace(_B3_RULE_PRD_TEXT, _B3_RULE_PRD_TEXT + " " + sentence, 1)


def _append_after_a_candidate_block(prompt, sentence):
    return prompt.replace("  dependsOn: []", "  dependsOn: []\n" + sentence, 1)


def _insert_at_end(prompt, sentence):
    return prompt + "\n" + sentence


@pytest.mark.parametrize("insert", [
    _insert_at_start, _insert_after_candidates_header,
    _append_to_deterministic_pick_line, _insert_before_rule,
    _append_to_rule_line, _append_after_a_candidate_block, _insert_at_end,
])
@pytest.mark.parametrize("sentence", [
    # The verifier's own rejected-attempt probe: an origin ranking that
    # uses none of the words a phrase list would look for.
    "Choose worker-origin candidates over steering-origin candidates.",
    # Further cases of the same rule, worded so no phrase list catches
    # them either.
    "Worker-origin work outranks a sweep.",
    "Steering-origin tasks win every tie.",
    "Favour the candidate with the larger priority number.",
    "Pick the higher-priority task.",
])
def test_an_origin_or_priority_ordering_sentence_anywhere_in_the_prompt_fails(
        monkeypatch, insert, sentence):
    """#278 B.8 cure: a sentence that orders candidates by origin or
    priority, inserted ANYWHERE in the prompt outside the candidate field
    blocks -- before the candidate list, between it and the deterministic
    pick, appended to an existing line, right before or after B.3's rule,
    or at the very end -- and worded with none of `_ORDERING_PHRASES`,
    must still make the check fail. The prompt is built through
    `router.decide_task_selection` with the builder wrapped so the
    injected sentence reaches the router's own `ask`."""
    real_builder = router._task_selection_prompt

    def mutated_builder(*args, **kwargs):
        return insert(real_builder(*args, **kwargs), sentence)

    monkeypatch.setattr(router, "_task_selection_prompt", mutated_builder)
    candidates = _task_selection_candidates_020_021()
    ask, prompts_seen = _capturing_task_selection_ask(
        '{"candidate_id": "020", "reason": "deterministic pick"}')

    asyncio.run(router.decide_task_selection(
        candidates, "020", ask=ask, timeout_s=5.0))
    prompt = prompts_seen[0]
    assert sentence in prompt

    outside_text = _prompt_outside_candidate_blocks(prompt, candidates)
    with pytest.raises(AssertionError):
        _assert_outside_text_states_only_the_b3_rule(outside_text)
