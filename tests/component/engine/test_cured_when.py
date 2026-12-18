"""Task 031 (PRD requirement E.2, #171): structured findings gain
`cured_when` (required when `curable: true`) and optional `invalidates:
[<path>, ...]`. A curable blocking finding without `cured_when` is a
review contract violation on the ladder (`transitions.review_cured_
when_errors`, wired into both `_review_verdict` and `_review_contract_
ladder` exactly like `review_verdict_findings_errors` already is);
`state.insert_cure_tasks`/`cure_task_from_finding` use `cured_when`
verbatim as the cure task's `successCriteria` and `clause` + `evidence`
as its new `description`; `cured_when` itself is held to the plan's own
bounded-checkable-clause lint (`plan_ingestion.clause_count_overrun`,
exposed publicly by this task for exactly this cross-module reuse).

Four groups of nodes:

* the schema/business-rule layer (`findings.py`) -- `cured_when`/
  `invalidates` round-trip through the schema; a curable blocking
  finding missing `cured_when` is reported, one carrying a valid one is
  not; an overrun `cured_when` is reported with the same `(count,
  overflow_clause)` shape `plan_ingestion` itself returns;
* `transitions.review_cured_when_errors` -- the two refusal shapes
  (missing, overrun) and the two silent shapes (no channel, a
  compliant `cured_when`);
* the ladder itself -- a curable blocking finding missing `cured_when`
  is RE-ASKED over exactly like a `verified`/findings contradiction is,
  and recovers once the hat's re-ask answer repairs the finding
  (the "re-ask" pin);
* `state.cure_task_from_finding`/`insert_cure_tasks` -- the criteria
  SUBSTITUTION itself: `cured_when` becomes `successCriteria` verbatim,
  `clause`/`evidence` become `description`, and a finding with no
  `cured_when` gets no criteria derived from its clause or evidence
  (the pre-existing clause+evidence derivation is gone): since A.1
  (v0.42) it gets the fixed `state.CURE_CRITERIA_WITHOUT_CURED_WHEN`
  sentence instead, for every finding source, and the evidence reaches
  the task's `description` only.

#209 defect 1 narrows two of those nodes, in place. The bound itself is
unchanged, but an overrun `cured_when` with a lossless, lint-clean fold is
now REPAIRED at `state.insert_cure_tasks` (`plan_ingestion.repair_criteria`,
event `task.criteria_repaired`, `source="cure-insertion"`) rather than
refused and re-asked -- so the two nodes that pinned the refusal moved to an
un-repairable fixture and each also pins the repairable side, and the
`insert_cure_tasks` node pins the fold landing on the task. "Verbatim" above
therefore reads "verbatim unless the clause-count fold applies".
"""

from __future__ import annotations

import asyncio
import json

import pytest

from ralphd.engine import findings, plan_ingestion, state, transitions
from ralphd.engine.state import cure_task_from_finding, insert_cure_tasks

from tests.conftest import supervisor_factory

_supervisor = supervisor_factory(run_id="task031-cured-when",
                                 status={"state": "starting"})


def _curable_blocking(clause: str, evidence: str, **overrides) -> dict:
    payload = {"severity": "blocking", "curable": True, "clause": clause,
               "evidence": evidence}
    payload.update(overrides)
    return payload


def _gate_supervisor(root):
    root.mkdir(parents=True)
    sup = _supervisor(root)
    sup._approach = 1
    return sup


def _write_findings(sup, findings_list: list[dict]) -> None:
    findings.write_findings_json(sup.run.findings_json_file, findings_list)


def _result(text: str):
    from ralphd.engine.runner import IterationResult
    r = IterationResult(exit_code=0)
    r.final_text = text
    return r


def _events(root) -> list[dict]:
    """This run dir's `events.jsonl`, read straight off disk -- the
    per-module two-liner every other in-process module in this tree keeps
    its own copy of."""
    path = root / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()
            if line.strip()]


# ---------------------------------------------------------------------------
# The schema/business-rule layer.
# ---------------------------------------------------------------------------


def test_cured_when_and_invalidates_round_trip_through_the_schema():
    finding = _curable_blocking(
        "requirement E.2 (#171)", "concrete evidence",
        cured_when="the fix ships and the regression pins it",
        invalidates=["artifacts/reports/some-record.md"])
    assert findings.validate_finding(finding) == []


def test_a_curable_blocking_finding_missing_cured_when_is_reported():
    missing = _curable_blocking("requirement E.2 (#171)", "no cure spec")
    out = findings.curable_findings_missing_cured_when([missing])
    assert out == [missing]


def test_a_curable_blocking_finding_with_cured_when_is_not_reported():
    ok = _curable_blocking("requirement E.2 (#171)", "has a cure spec",
                           cured_when="ship the fix")
    assert findings.curable_findings_missing_cured_when([ok]) == []


def test_an_incurable_or_residual_finding_is_never_flagged_for_cured_when():
    incurable = _curable_blocking("requirement B (#111)", "env fact",
                                  curable=False)
    residual = {"severity": "residual", "curable": True,
                "clause": "cosmetic", "evidence": "typo"}
    assert findings.curable_findings_missing_cured_when(
        [incurable, residual]) == []


def test_a_cured_when_overrunning_the_bounded_clause_lint_is_reported():
    over_bound = ". ".join(f"clause {n}" for n in range(1, 8))  # 8 clauses
    finding = _curable_blocking("requirement E.2 (#171)", "evidence",
                                cured_when=over_bound)
    out = findings.curable_findings_with_overrun_cured_when([finding])
    assert len(out) == 1
    reported_finding, overrun = out[0]
    assert reported_finding is finding
    assert overrun == plan_ingestion.clause_count_overrun(over_bound)
    assert overrun[0] == 7


def test_a_cured_when_within_the_bound_is_not_reported():
    finding = _curable_blocking("requirement E.2 (#171)", "evidence",
                                cured_when="ship the fix. pin the regression")
    assert findings.curable_findings_with_overrun_cured_when([finding]) == []


# ---------------------------------------------------------------------------
# `transitions.review_cured_when_errors`.
# ---------------------------------------------------------------------------


def test_review_cured_when_errors_is_silent_with_no_findings_channel():
    assert transitions.review_cured_when_errors(None) == []


def test_review_cured_when_errors_is_silent_when_every_curable_finding_is_complete():
    ok = [_curable_blocking("requirement E.2 (#171)", "evidence",
                            cured_when="ship the fix")]
    assert transitions.review_cured_when_errors(ok) == []


def test_review_cured_when_errors_flags_a_missing_cured_when():
    missing = [_curable_blocking("requirement E.2 (#171)", "evidence")]
    errors = transitions.review_cured_when_errors(missing)
    assert len(errors) == 1
    assert "requirement E.2 (#171)" in errors[0]
    assert "cured_when" in errors[0]


def test_review_cured_when_errors_flags_an_unrepairable_overrun_cured_when():
    """#209 defect 1: this node's fixture used to be
    `". ".join(f"clause {n}" for n in range(1, 8))`, which is REPAIRABLE --
    it folds cleanly to five clauses with nothing dropped -- so the node
    pinned exactly the refusal being removed. `state.insert_cure_tasks` now
    applies that fold when the text becomes the cure task's criteria, so
    re-asking the review hat over it buys nothing. Re-pointed at an
    UN-repairable overrun (one clause is itself unsatisfiable, so no fold
    is lint-clean and the rewrite ladder ends on the criterion-destroying
    `_OVERRUN_REWRITE_FALLBACK`, which is never applied), where the
    original refusal still fires with its original wording -- both
    assertions below are kept verbatim. Both sides of the boundary are now
    pinned in one node: the repairable fixture yields no error at all.
    """
    unrepairable = (
        "clause 1. clause 2. clause 3. clause 4. clause 5. "
        "the audit range must be empty. clause 7")
    overrun = [_curable_blocking("requirement E.2 (#171)", "evidence",
                                 cured_when=unrepairable)]
    errors = transitions.review_cured_when_errors(overrun)
    assert len(errors) == 1
    assert "checkable clauses" in errors[0]
    assert "5-clause bound" in errors[0]

    repairable = ". ".join(f"clause {n}" for n in range(1, 8))
    assert plan_ingestion.clause_count_overrun(repairable) is not None
    assert transitions.review_cured_when_errors(
        [_curable_blocking("requirement E.2 (#171)", "evidence",
                           cured_when=repairable)]) == []


# ---------------------------------------------------------------------------
# The ladder: a curable blocking finding missing cured_when re-asks, and
# recovers once the hat's re-ask answer repairs the finding.
# ---------------------------------------------------------------------------


def test_a_missing_cured_when_is_re_asked_over_and_never_verifies(tmp_path):
    sup = _supervisor(tmp_path)
    cfg = sup.cfg
    cfg.contract_retry_max = 1
    _write_findings(sup, [_curable_blocking(
        "requirement E.2 (#171)", "the worker never wrote the notify tool")])
    rejected = json.dumps({"verdict": "rejected", "reason": "curable defect"})
    result = _result(rejected)

    calls = []

    async def fake_ask_contract_fix(hat, errors, **_kw):
        calls.append((hat, list(errors)))
        return rejected, {}

    sup._ask_contract_fix = fake_ask_contract_fix  # type: ignore[method-assign]

    laddered = asyncio.run(sup._review_contract_ladder(result))
    verified, payload, errors = sup._review_verdict(laddered)

    assert len(calls) == cfg.contract_retry_max
    assert calls[0][0] == "review"
    assert any("cured_when" in e for e in calls[0][1])
    assert verified is False
    assert errors
    assert any("cured_when" in e for e in errors)


def test_a_repaired_cured_when_on_re_ask_recovers(tmp_path):
    sup = _supervisor(tmp_path)
    _write_findings(sup, [_curable_blocking(
        "requirement E.2 (#171)", "the worker never wrote the notify tool")])
    first_attempt = json.dumps({"verdict": "rejected", "reason": "curable defect"})
    result = _result(first_attempt)

    async def fake_ask_contract_fix(hat, errors, **_kw):
        # The hat's re-ask answer repairs the sidecar itself (review is
        # expected to rewrite `review-findings.json`, not just its final
        # text -- `extra_validate` re-reads the channel every attempt).
        _write_findings(sup, [_curable_blocking(
            "requirement E.2 (#171)",
            "the worker never wrote the notify tool",
            cured_when="the notify tool exists and is called on completion")])
        return first_attempt, {}

    sup._ask_contract_fix = fake_ask_contract_fix  # type: ignore[method-assign]

    laddered = asyncio.run(sup._review_contract_ladder(result))
    verified, payload, errors = sup._review_verdict(laddered)

    assert errors == []
    assert verified is False
    assert payload["verdict"] == "rejected"


# ---------------------------------------------------------------------------
# The criteria substitution itself: `cured_when` -> `successCriteria`,
# `clause`/`evidence` -> `description`.
# ---------------------------------------------------------------------------


def test_cure_task_from_finding_uses_cured_when_as_success_criteria():
    finding = _curable_blocking(
        "requirement E.2 (#171)", "the notify tool is missing",
        cured_when="the notify tool exists and is called on completion")
    task = cure_task_from_finding(1, 1, finding)
    assert task["successCriteria"] == (
        "the notify tool exists and is called on completion")
    assert task["description"] == (
        "requirement E.2 (#171) -- the notify tool is missing")


def test_a_cure_without_cured_when_gets_no_criteria_derived_from_clause_or_evidence():
    """Replaces `test_cure_task_from_finding_falls_back_without_cured_when`
    (it pinned the clause-and-evidence fallback A.1 removes): a finding with
    no `cured_when`, from any source, yields the fixed engine sentence as
    its criteria and the clause and evidence go to the description only."""
    evidence = ("clone identity: alpha. beta. gamma. delta. epsilon. zeta. "
                "eta. theta. the real gap")
    finding = _curable_blocking("requirement E.2 (#171)", evidence)
    task = cure_task_from_finding(1, 1, finding)
    assert task["successCriteria"] == state.CURE_CRITERIA_WITHOUT_CURED_WHEN
    for text in ("requirement E.2", "clone identity", "the real gap"):
        assert text not in task["successCriteria"]
    assert task["description"] == f"requirement E.2 (#171) -- {evidence}"
    assert not hasattr(state, "_cure_task_success_criteria")


def test_a_gate_cure_inserted_from_a_cured_when_has_exactly_that_text_as_criteria(
        tmp_path):
    """A.1.3 for the peer verdict gate, final and phase: `_take_gate_cure_pass`
    and `_take_phase_cure_pass(..., "verdict_gate", ...)` insert the gate
    finding's own `cured_when` whole as `successCriteria`, the evidence only in
    `description`."""
    cured_when = ("every clone of the repository resolves its own head. "
                  "the range renders for each of them")
    finding = _curable_blocking(
        "requirement A.3 (#9)", "clone identity: " + "x. " * 9 + "end",
        cured_when=cured_when)

    sup = _gate_supervisor(tmp_path / "final")
    sup.run.write_tasks({"version": 1, "tasks": []})
    findings.write_findings_json(sup.run.verdict_gate_findings_json_file,
                                 [finding])
    sup._take_gate_cure_pass(1)
    (final_cure,) = sup.run.read_tasks()["tasks"]

    sup = _gate_supervisor(tmp_path / "phase")
    sup.run.write_tasks({
        "version": 1,
        "phases": [{"id": "one", "title": "P1", "reviewFocus": "f",
                    "gate": "closed", "rounds": 0, "records": []}],
        "tasks": [{"id": "001", "title": "t", "phase": "one",
                   "status": "completed", "successCriteria": "c",
                   "dependsOn": []}]})
    sup._take_phase_cure_pass("one", "verdict_gate", 1, [finding])
    (phase_cure,) = [t for t in sup.run.read_tasks()["tasks"]
                     if t.get("origin") == "review-cure"]

    for cure in (final_cure, phase_cure):
        assert cure["successCriteria"] == cured_when
        assert cure["description"].startswith("requirement A.3 (#9) -- ")
        assert "clone identity" in cure["description"]
        assert "clone identity" not in cure["successCriteria"]


def test_insert_cure_tasks_persists_cured_when_as_success_criteria(tmp_path):
    """#209 defect 1 folds in the cure-insertion half of the repair. A
    within-bound `cured_when` is unaffected -- `repair_criteria` returns
    `None`, so the verbatim path every assertion above pins is untouched --
    and an overrun one lands FOLDED, with `task.criteria_repaired`
    (`source="cure-insertion"`) naming both texts. This is the point at
    which `cured_when` becomes a criterion, and until this change an
    overrun one was refused three times on review's contract ladder and
    then written here verbatim anyway."""
    from ralphd.engine.state import RunDir, atomic_write_json

    root = tmp_path / "run"
    root.mkdir()
    run = RunDir(root=root)
    atomic_write_json(run.tasks_file, {"version": 1, "tasks": []})

    finding = _curable_blocking(
        "requirement E.2 (#171)", "the notify tool is missing",
        cured_when="the notify tool exists and is called on completion")
    inserted = insert_cure_tasks(run, 1, [finding])

    assert inserted == ["cure-01-01"]
    tasks = run.read_tasks()["tasks"]
    task = next(t for t in tasks if t["id"] == "cure-01-01")
    assert task["successCriteria"] == (
        "the notify tool exists and is called on completion")
    assert task["description"] == (
        "requirement E.2 (#171) -- the notify tool is missing")
    assert [e for e in _events(root)
            if e["type"] == plan_ingestion.CRITERIA_REPAIRED_EVENT] == []

    over_bound = ". ".join(f"clause {n}" for n in range(1, 8))
    overrun_finding = _curable_blocking(
        "requirement E.2 (#171) again", "the notify tool is still missing",
        cured_when=over_bound)
    assert insert_cure_tasks(run, 1, [overrun_finding]) == ["cure-01-01-2"]
    folded = next(t for t in run.read_tasks()["tasks"]
                  if t["id"] == "cure-01-01-2")["successCriteria"]
    assert folded != over_bound
    assert plan_ingestion.clause_count_overrun(folded) is None
    for n in range(1, 8):
        assert f"clause {n}" in folded, (n, folded)
    repaired = [e for e in _events(root)
                if e["type"] == plan_ingestion.CRITERIA_REPAIRED_EVENT]
    assert len(repaired) == 1, repaired
    assert repaired[0]["source"] == "cure-insertion"
    assert repaired[0]["taskId"] == "cure-01-01-2"
    assert repaired[0]["oldCriteria"] == over_bound
    assert repaired[0]["newCriteria"] == folded
    assert repaired[0]["lints"] == ["clause-count-overrun"]


def test_a_cured_when_refused_by_the_bounded_lint_stays_a_criterion_bound_violation():
    """`cured_when` is checked by the SAME bounded-checkable-clause lint a
    planner's own `successCriteria` is (`plan_ingestion.lint_proposal`) --
    an oversized `cured_when` is refused by `review_cured_when_errors`
    with the identical message shape `lint_proposal` itself uses for an
    oversized task criterion (the '~N-clause bound' phrase), not a
    second, differently-worded rule.

    #209 defect 1: the IDENTICAL bound still applies, and this node still
    proves it is the same rule with the same wording -- what changed is
    which overruns reach the refusal. An overrun with a lossless,
    lint-clean fold is REPAIRED at `state.insert_cure_tasks`
    (`plan_ingestion.repair_criteria`) instead of refused, because the
    refusal spent a review contract attempt re-asking a hat for advice the
    harness had already computed and then, since `_step_review` discards
    those contract errors, used the refused text verbatim anyway. Only an
    UN-repairable overrun is still a criterion-bound violation, so this
    node's fixture moved from the repairable seven-clause string to one
    whose sixth clause is itself unsatisfiable; the assertion it makes is
    unchanged.
    """
    over_bound = ("clause 1. clause 2. clause 3. clause 4. clause 5. "
                  "the audit range must be empty. clause 7")
    assert plan_ingestion.repair_criteria(
        over_bound, lints=("clause-count-overrun",)) is None
    finding = _curable_blocking("requirement E.2 (#171)", "evidence",
                                cured_when=over_bound)
    errors = transitions.review_cured_when_errors([finding])
    assert errors
    assert f"~{plan_ingestion.MAX_CHECKABLE_CLAUSES}-clause bound" in errors[0]
