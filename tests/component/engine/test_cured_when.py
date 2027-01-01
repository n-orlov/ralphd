"""Task 031 (PRD requirement E.2, #171): structured findings gain
`cured_when` (required when `curable: true`) and optional `invalidates:
[<path>, ...]`. A curable blocking finding without `cured_when` is a
review contract violation on the ladder (`transitions.review_cured_
when_errors`, wired into both `_review_verdict` and `_review_contract_
ladder` exactly like `review_verdict_findings_errors` already is);
`state.insert_cure_tasks`/`cure_task_from_finding` use `cured_when`
verbatim as the cure task's `successCriteria` and `clause` + `evidence`
as its new `description`. Only a MISSING `cured_when` is asked for (PRD
v0.46 R8.6): its length or form never delays or drops a finding.

Four groups of nodes:

* the schema/business-rule layer (`findings.py`) -- `cured_when`/
  `invalidates` round-trip through the schema; a curable blocking
  finding missing `cured_when` is reported, one carrying a valid one is
  not;
* `transitions.review_cured_when_errors` -- the refusal (missing) and the
  silent shapes (no channel, a present `cured_when` of any length);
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
"""

from __future__ import annotations

import asyncio
import json

import pytest

from ralphd.engine import findings, state, transitions
from ralphd.engine.state import (RunDir, atomic_write_json,
                                  cure_task_from_finding, insert_cure_tasks)
from tests.component.cli.test_cli_watch_resumed_run import StubEventApi

from tests.conftest import supervisor_factory
from tests.endpoint_seed import seed_endpoint
from tests.parklib import ParkedRun, completing_worker, ok, task as plan_task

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


# Eight items and a quantifier with no bound: both break a rule of the plan's
# lint, which a judge's `cured_when` is not held to (R8.6). The indented first
# line is a Markdown code block, so the white space at the ends is text too.
LONG_CURED_WHEN = "\n".join(
    ["    check --configuration", ""]
    + [f"{n}. Check  {n} passes ;  its output is kept." for n in range(1, 8)]
    + ["8. Every edge case is handled.", ""])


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


def test_review_cured_when_errors_says_nothing_about_length_or_form():
    finding = _curable_blocking("requirement E.2 (#171)", "evidence",
                                cured_when=LONG_CURED_WHEN)
    assert transitions.review_cured_when_errors([finding]) == []


def test_a_long_cured_when_is_cured_in_the_same_round_word_for_word(
        tmp_path, monkeypatch, capsys):
    reviews: list[str] = []
    cure_criteria: list[str] = []

    def review(sup, prompt=""):
        reviews.append(prompt)
        if len(reviews) > 1:
            return ok({"verdict": "verified"})
        _write_findings(sup, [_curable_blocking(
            "requirement A", "the checks are missing",
            cured_when=LONG_CURED_WHEN)])
        return ok({"verdict": "rejected", "reason": "curable defect",
                   "findings_path": "review-findings.md"})

    def worker(sup, prompt=""):
        cure_criteria.extend(
            t["successCriteria"] for t in sup.run.read_tasks()["tasks"]
            if t.get("origin") == "review-cure")
        return completing_worker(sup, prompt)

    run = ParkedRun(tmp_path, monkeypatch, capsys, [plan_task("001")],
                    {"review": [review], "worker": [worker]})

    assert run.drive() == "succeeded"
    assert cure_criteria == [LONG_CURED_WHEN]
    # the rejection and the review of the cure: the judge was not asked again
    assert len(reviews) == 2
    assert [e for e in _events(run.root)
            if e["type"] == "contract.violation"] == []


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

    long_finding = _curable_blocking(
        "requirement E.2 (#171) again", "the notify tool is still missing",
        cured_when=LONG_CURED_WHEN)
    assert insert_cure_tasks(run, 1, [long_finding]) == ["cure-01-01-2"]
    stored = next(t for t in run.read_tasks()["tasks"]
                  if t["id"] == "cure-01-01-2")["successCriteria"]
    assert stored == LONG_CURED_WHEN


def test_an_old_log_with_task_criteria_repaired_still_reads(
        tmp_path, monkeypatch, capsys):
    """R10: engines before v0.46 wrote the event; no reader may trip on it."""
    run = ParkedRun(tmp_path, monkeypatch, capsys, [plan_task("001")])
    old = {"taskId": "001", "oldCriteria": "a. b.", "newCriteria": "a, and b.",
           "lints": ["clause-count-overrun"], "source": "plan-ingestion"}
    (run.root / "events.jsonl").write_text("".join(
        json.dumps({"id": n, "ts": "2026-12-01T00:00:00Z", **event}) + "\n"
        for n, event in enumerate([
            {"type": "task.criteria_repaired", **old},
            {"type": "state", "state": "aborted"}], 1)))

    assert run.wakes() == [("run_ended", "aborted")]
    api = StubEventApi(run.root / "events.jsonl", "aborted")
    try:
        seed_endpoint(run.ctl.registry, run.id, api.port)
        plain = run.cli("watch", run.id)
        seen = [json.loads(line) for line in
                run.cli("--json", "watch", run.id).splitlines()]
    finally:
        api.close()
    assert "task.criteria_repaired" in plain
    assert seen[0]["type"] == "task.criteria_repaired"
    assert seen[0]["oldCriteria"] == old["oldCriteria"]
    for words in (("status", run.id), ("tasks", run.id)):
        assert run.cli(*words).strip(), words
