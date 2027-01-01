"""Task 022 (requirement E.1, #115 lint half): the sixth ingestion lint --
`plan_ingestion.lint_proposal` now also flags a `successCriteria` clause
carrying a universal quantifier over an unenumerated set
(every/each/all/"no ... anywhere"), and criteria exceeding the declared
~5-checkable-clause bound. Both checks live in `plan_ingestion.py` right
above `lint_proposal` itself (`_unenumerated_quantifier_clause`,
`_clause_count_overrun`), scoped to ONE clause at a time
(`_CLAUSE_SPLIT_RE`) -- the same #86/#76 discipline every earlier lint in
that module already follows, so a criterion long enough to be useful does
not trip on an unrelated mention elsewhere in the same string.

The two must-catch quantifier fixtures below are not reconstructions: both
phrases are RECOVERED verbatim (whitespace-flattened) from this
repository's own tracked prompt files --
`src/ralphd/prompts/plan_review.md` ("each shipped piece" with the pieces
left unnamed, its own named example of the banned shape) and
`src/ralphd/prompts/planning.md` ("reject every rephrasing of X", its own
named example of an unenumerable aspiration). `test_..._is_recovered_
verbatim` below pins each recovery before any lint behaviour is asserted,
exactly like `tests/test_stranding_lints.py` does for its own fixtures.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ralphd.engine import plan_ingestion as pi


def _basic_task(task_id: str, **overrides) -> dict:
    task = {
        "id": task_id,
        "title": f"do thing {task_id}",
        "successCriteria": f"thing {task_id} is verifiably done",
    }
    task.update(overrides)
    return task


REPO_ROOT = Path(__file__).resolve().parents[2]


def _flattened(rel_path: str) -> str:
    import re

    return re.sub(r"\s+", " ", (REPO_ROOT / rel_path).read_text())


# ---------------------------------------------------------------------------
# Recovery pins -- the two must-catch phrases exist verbatim in tracked
# prompt files, not merely in this test module's own imagination.
# ---------------------------------------------------------------------------

EACH_SHIPPED_PIECE_PHRASE = "each shipped piece"
EVERY_REPHRASING_PHRASE = "reject every rephrasing of X"


def test_each_shipped_piece_phrase_is_recovered_verbatim_from_plan_review_md():
    assert EACH_SHIPPED_PIECE_PHRASE in _flattened("src/ralphd/prompts/plan_review.md")


def test_every_rephrasing_phrase_is_recovered_verbatim_from_planning_md():
    assert EVERY_REPHRASING_PHRASE in _flattened("src/ralphd/prompts/planning.md")


# ---------------------------------------------------------------------------
# (f) unenumerated universal quantifier -- must-catch
# ---------------------------------------------------------------------------

TASK_023_EACH_SHIPPED_PIECE_CRITERIA = (
    "The closing report names the commit sha for " + EACH_SHIPPED_PIECE_PHRASE + "."
)

TASK_012_013_EVERY_REPHRASING_CRITERIA = (
    "The review model must " + EVERY_REPHRASING_PHRASE + " that a worker tries."
)


def test_v016_task_023s_each_shipped_piece_wording_is_caught():
    payload = {"tasks": [_basic_task("023", successCriteria=TASK_023_EACH_SHIPPED_PIECE_CRITERIA)]}
    errors = pi.lint_proposal(payload)
    assert any(
        "023" in e and "unenumerated set" in e and "each shipped piece" in e
        for e in errors
    ), errors


def test_v016_tasks_012_013s_every_rephrasing_wording_is_caught():
    payload = {"tasks": [_basic_task("012", successCriteria=TASK_012_013_EVERY_REPHRASING_CRITERIA)]}
    errors = pi.lint_proposal(payload)
    assert any(
        "012" in e and "unenumerated set" in e and "rephrasing" in e
        for e in errors
    ), errors


def test_a_no_anywhere_quantifier_over_an_unenumerated_set_is_caught():
    payload = {"tasks": [_basic_task(
        "040",
        successCriteria="No leftover debug prints appear anywhere in the codebase.",
    )]}
    errors = pi.lint_proposal(payload)
    assert any("040" in e and "unenumerated set" in e for e in errors), errors


# ---------------------------------------------------------------------------
# (f) unenumerated universal quantifier -- must-pass
# ---------------------------------------------------------------------------

def test_a_single_defining_command_bounds_the_quantifier_and_is_accepted():
    """The must-pass fixture this task's own successCriteria names by
    example: naming the single file that DEFINES the set quantified over
    bounds it -- must never trip."""
    payload = {"tasks": [_basic_task(
        "005",
        successCriteria="Every test in tests/test_x.py passes.",
    )]}
    assert pi.lint_proposal(payload) == []


def test_naming_the_members_explicitly_bounds_the_quantifier_and_is_accepted():
    payload = {"tasks": [_basic_task(
        "006",
        successCriteria="Each of tasks 001, 002 and 003 lands its own commit.",
    )]}
    assert pi.lint_proposal(payload) == []


def test_a_backticked_single_command_bounds_all_and_is_accepted():
    payload = {"tasks": [_basic_task(
        "007",
        successCriteria=(
            "All changes are committed, confirmed by "
            "`git status --porcelain` being empty."
        ),
    )]}
    assert pi.lint_proposal(payload) == []


def test_no_without_anywhere_is_not_a_quantifier_clause_and_is_accepted():
    """'No test in tests/test_x.py fails' is bounded on its own merits (a
    single defining file), but also never trips the 'no ... anywhere' cue
    in the first place -- both escapes are exercised."""
    payload = {"tasks": [_basic_task(
        "008",
        successCriteria="No test in tests/test_x.py fails.",
    )]}
    assert pi.lint_proposal(payload) == []


# ---------------------------------------------------------------------------
# (f) elsewhere-bounded quantifier -- Task 006 (PRD requirement B.2, #135):
# an anaphoric quantifier ("each of them") is accepted when some OTHER
# clause of the SAME criteria is itself bounded on its own merits, while a
# bare unenumerated noun phrase ("each shipped piece") elsewhere in the
# same criteria stays refused -- the escape is narrow, so B.2 cannot be
# read as disabling the lint.
# ---------------------------------------------------------------------------


def test_an_anaphoric_quantifier_bound_by_an_earlier_clause_is_accepted():
    """'Each of them' points back at the two files the previous clause
    names with backticks -- bounded elsewhere in the same criteria, so it
    is no longer a hard refusal."""
    payload = {"tasks": [_basic_task(
        "062",
        successCriteria=(
            "This commit touches `src/a.py` and `src/b.py`. "
            "Each of them gets a new docstring."
        ),
    )]}
    assert pi.lint_proposal(payload) == []


def test_an_anaphoric_bound_elsewhere_does_not_rescue_an_unrelated_bare_quantifier():
    """The anaphoric escape only rescues the anaphoric clause itself --
    'each shipped piece' names no anaphor and no defining command/file of
    its own, so it is STILL refused even though an earlier clause in the
    very same criteria is bounded and even rescues its OWN anaphoric
    quantifier by the same rule."""
    payload = {"tasks": [_basic_task(
        "063",
        successCriteria=(
            "This commit touches `src/a.py` and `src/b.py`. "
            "Each of them gets a new docstring. "
            "The closing report names the commit sha for each shipped piece."
        ),
    )]}
    errors = pi.lint_proposal(payload)
    matches = [e for e in errors if "063" in e and "unenumerated set" in e]
    assert matches, errors
    assert all("each shipped piece" in e for e in matches), matches
    assert all("Each of them" not in e for e in matches), matches


# ---------------------------------------------------------------------------
# (g) clause-count overrun -- must-catch / must-pass
# ---------------------------------------------------------------------------

SEVEN_CLAUSE_CRITERIA = (
    "The fix lands in its own commit. The notification is logged. "
    "The report is committed. The test module is green. "
    "The sha is recorded. The petition file is untouched. "
    "The status is checked."
)

FIVE_CLAUSE_CRITERIA = (
    "The fix lands in its own commit. The notification is logged. "
    "The report is committed. The test module is green. "
    "The sha is recorded."
)


def test_a_criterion_past_the_five_clause_bound_is_caught():
    payload = {"tasks": [_basic_task("050", successCriteria=SEVEN_CLAUSE_CRITERIA)]}
    errors = pi.lint_proposal(payload)
    assert any(
        "050" in e and "7 checkable clauses" in e and "clause bound" in e
        for e in errors
    ), errors


def test_a_criterion_at_exactly_the_five_clause_bound_is_accepted():
    payload = {"tasks": [_basic_task("051", successCriteria=FIVE_CLAUSE_CRITERIA)]}
    assert pi.lint_proposal(payload) == []


def test_a_short_single_sentence_criterion_is_accepted():
    payload = {"tasks": [_basic_task("052", successCriteria="Thing 052 is verifiably done.")]}
    assert pi.lint_proposal(payload) == []


# ---------------------------------------------------------------------------
# Both checks scoped per-clause, not over the whole string (#86 discipline)
# ---------------------------------------------------------------------------

def test_a_quantifier_word_in_one_clause_does_not_taint_an_unrelated_clause():
    """A criterion whose SUBJECT elsewhere is an unrelated bounded mention
    of 'every'/'each' must not make an unrelated open-ended clause's
    absence of a quantifier get flagged, and vice versa -- each clause is
    judged on its own; the mere presence of the word somewhere in the
    string is not enough on its own to prove the offending clause is the
    one actually reported."""
    payload = {"tasks": [_basic_task(
        "060",
        successCriteria=(
            "Every test in tests/test_x.py passes. "
            "The closing report names the commit sha for each shipped piece."
        ),
    )]}
    errors = pi.lint_proposal(payload)
    matches = [e for e in errors if "060" in e and "unenumerated set" in e]
    assert matches, errors
    assert all("each shipped piece" in e for e in matches), matches
    assert all("Every test in tests/test_x.py passes" not in e for e in matches), matches


# ---------------------------------------------------------------------------
# Wired through `enforce_plan_ingestion` end to end: an unbounded quantifier
# goes back to planning; only the clause count still has a repair (#209).
# ---------------------------------------------------------------------------

def _pointer(path: str) -> str:
    return json.dumps({"proposal_path": path, "summary": "a plan"})


def _write(tmp_path, name: str, doc) -> None:
    text = doc if isinstance(doc, str) else json.dumps(doc)
    (tmp_path / name).write_text(text)


def test_an_unbounded_quantifier_is_sent_back_not_repaired_end_to_end(tmp_path):
    """PRD v0.46 R8.2: no rewrite can bound a quantifier without naming a
    tool or inventing a set, so the proposal goes back to planning."""
    _write(tmp_path, "plan-proposal.json",
           {"tasks": [_basic_task("023", successCriteria=TASK_023_EACH_SHIPPED_PIECE_CRITERIA)]})
    seen = []

    def respond(attempt, prior_errors):
        seen.append(prior_errors)
        return _pointer("plan-proposal.json")

    result = pi.enforce_plan_ingestion(
        respond, max_retries=1, read_proposal=pi.file_reader(tmp_path)
    )
    assert not result.ok
    assert result.repairs == []
    assert "unenumerated set" in seen[1][0]


def test_a_clause_count_overrun_is_repaired_not_reprompted_end_to_end(tmp_path):
    """#209 defect 1, the overrun half of the node above, and the same
    inversion for the same reason: `result.attempts == 2` and a
    "clause bound" refusal in attempt 2's `prior_errors` pinned the re-ask.
    `selfdev-v022` spent planning's whole 3-attempt ladder on precisely
    this lint. Additionally pins the property that makes applying the
    rewrite safe at all -- the fold is LOSSLESS: every clause of
    `SEVEN_CLAUSE_CRITERIA` survives into the repaired text, and the result
    is under the bound.
    """
    _write(tmp_path, "plan-proposal.json",
           {"tasks": [_basic_task("050", successCriteria=SEVEN_CLAUSE_CRITERIA)]})
    attempts = []

    def respond(attempt, prior_errors):
        attempts.append(prior_errors)
        return _pointer("plan-proposal.json")

    result = pi.enforce_plan_ingestion(
        respond, max_retries=2, read_proposal=pi.file_reader(tmp_path)
    )
    assert result.ok
    assert result.attempts == 1
    assert attempts == [None]
    repaired = result.tasks_doc["tasks"][0]["successCriteria"]
    assert pi.clause_count_overrun(repaired) is None
    for clause in (c.strip() for c in SEVEN_CLAUSE_CRITERIA.split(".") if c.strip()):
        assert clause.lower() in repaired.lower(), (clause, repaired)
    assert [r["lints"] for r in result.repairs] == [["clause-count-overrun"]]


# ---------------------------------------------------------------------------
# PRD v0.46 R8.2: the two rules on the criteria of R8's test list.
# ---------------------------------------------------------------------------

_PASSES = {
    "a-number": "The page lists each of the 18 centres.",
    "a-number-word": "The command checks all three.",
    "named-items": "The flag works for each of A, B and C.",
    "items-before": "The hub, the CLI and the API each show the waiting list.",
    "a-list": "Every command below prints its usage:\n- list\n- show",
    "an-identifier": "Every caller of `park` passes a reason.",
    "already-bounded": ("The 3 handlers are new. Every handler logs its "
                        "failure."),
    "a-status-code": "A second create returns HTTP status 409.",
    "five-items-of-two-sentences": " ".join(
        f"({n}) Step {n} runs. Its output is kept." for n in range(1, 6)),
    "five-sentences-in-backticks": (
        "The log holds `a. b. c. d. e. f. g.` as one line."),
    "semicolons-are-no-sentences": "a; b; c; d; e; f; g are written.",
    "no-python-glob": "Every handler under src/routes/*.ts returns JSON.",
    "no-python-command": "`go test ./...` exits 0 for all packages.",
}

_EIGHT_ITEMS = "\n".join(f"{n}. Item {n} holds" for n in range(1, 9))

_FAILS = {
    "open-quantifier": ("All edge cases are handled.", "unenumerated-quantifier"),
    "eight-numbered-lines": (_EIGHT_ITEMS, "8 checkable clauses"),
    "eight-numbered-inline": (
        " ".join(f"({n}) item {n} holds" for n in range(1, 9)),
        "8 checkable clauses"),
    "six-bullets": ("\n".join("- it holds" for _ in range(6)),
                    "6 checkable clauses"),
    "no-python-open-quantifier": (
        "Every goroutine leak in the Go server is fixed.",
        "unenumerated-quantifier"),
    "a-test-tool-is-no-bound": (
        "Every pytest failure is fixed.", "unenumerated-quantifier"),
}


@pytest.mark.parametrize("criteria", _PASSES.values(), ids=_PASSES)
def test_r8_criteria_on_the_passing_side(criteria):
    assert pi.lint_proposal(
        {"tasks": [_basic_task("001", successCriteria=criteria)]}) == []


@pytest.mark.parametrize("criteria,rule", _FAILS.values(), ids=_FAILS)
def test_r8_criteria_on_the_failing_side(criteria, rule):
    errors = pi.lint_proposal(
        {"tasks": [_basic_task("001", successCriteria=criteria)]})
    assert len(errors) == 1 and rule in errors[0], errors


def test_the_relational_sha_message_asks_for_what_planning_can_know():
    errors = pi.lint_proposal({"tasks": [_basic_task(
        "001", successCriteria="The diff from HEAD~1 adds one file.")]})
    assert len(errors) == 1, errors
    assert "a known base" in errors[0] and "an observable result" in errors[0]
    assert "commit lands at" not in errors[0]


def test_the_lint_module_names_no_test_tool():
    source = _flattened("src/ralphd/engine/plan_ingestion.py").lower()
    for tool in ("pytest", "unittest", "jest", "vitest", "mocha", "rspec",
                 "junit", "go test", "cargo test", "npm test"):
        assert tool not in source, tool


def test_one_rejection_reports_the_findings_of_three_faulty_tasks(tmp_path):
    """PRD v0.46 R8.4: task, criterion text, rule and what would satisfy it,
    for every faulty task in the one reply."""
    faulty = {
        "001": ("All edge cases are handled.", "unenumerated-quantifier",
                "say in the same criterion over what it ranges"),
        "002": (_EIGHT_ITEMS, "clause-count-overrun", "split this task"),
        "003": ("The diff from HEAD~1 adds a file. Every leak is fixed.",
                "relational sha", "name a known base"),
    }
    _write(tmp_path, "plan-proposal.json", {"tasks": [
        _basic_task(tid, successCriteria=criteria)
        for tid, (criteria, _, _) in faulty.items()]})
    seen = []

    def respond(attempt, prior_errors):
        seen.append(prior_errors)
        return _pointer("plan-proposal.json")

    pi.enforce_plan_ingestion(
        respond, max_retries=1, read_proposal=pi.file_reader(tmp_path))
    reply = seen[1]
    for tid, (criteria, rule, remedy) in faulty.items():
        mine = [e for e in reply if e.startswith(f"task {tid!r}:")]
        assert any(rule in e and remedy in e and repr(criteria) in e
                   for e in mine), (tid, mine)
    # both findings of the third task are there, not only the first
    assert any("'Every leak is fixed'" in e for e in reply), reply


_SOUND = "`out.txt` holds the three totals."
_CUE = "say in the same criterion over what it ranges"

# PRD v0.46 R8.4: a fault of any kind in the middle task, the rule its finding
# names and what it says would satisfy it.
_FAULTS = {
    "blank title": ({"title": " "}, "missing or blank 'title'", "non-empty"),
    "id no string": ({"id": 2}, "missing or blank 'id'", "non-empty"),
    "estimate": ({"estimatedIterations": 0}, "'estimatedIterations'",
                 "an integer >= 1"),
    "sweep": ({"sweep": "yes"}, "'sweep'", "must be a boolean"),
    "dependsOn no array": ({"dependsOn": "001"}, "'dependsOn'",
                           "must be an array of task ids"),
    "dependsOn no id": ({"dependsOn": [{"id": "001"}]}, "which is no task id",
                        "write the id as a string"),
    "orderingOnly no array": ({"orderingOnly": "001"}, "'orderingOnly'",
                              "must be an array of ids"),
    "phase without phases": ({"phase": "one"}, "has no 'phases' list",
                             "drop the task's 'phase'"),
    "unknown dependency": ({"dependsOn": ["999"]}, "unknown task '999'",
                           "name a task of this plan, or drop the edge"),
    "orderingOnly no edge": ({"orderingOnly": ["001"]}, "orderingOnly names",
                             "must name an edge the task actually has"),
    "cycle": ({"dependsOn": ["002"]}, "dependsOn cycle", "drop one of these"),
    "duplicate id": ({"id": "001"}, "duplicate id", "an id of its own"),
    "status": ({"status": "completed"}, "'status' field", "leave the field out"),
    "boilerplate": ({"successCriteria": "<what holds>"}, "boilerplate",
                    "can check"),
    "quantifier": ({"successCriteria": "Every leak is fixed."},
                   "unenumerated-quantifier", _CUE),
    "own end": ({"successCriteria": "The report waits until the run has left "
                 "its own terminal state."},
                "own terminal state", "ask for a result"),
}


@pytest.mark.parametrize("fault", _FAULTS)
def test_a_fault_of_any_kind_hides_no_other_tasks_findings(tmp_path, fault):
    """A shape fault beside two others of another kind: one reply names all
    three, each with the criterion, the rule and what would satisfy it."""
    patch, rule, remedy = _FAULTS[fault]
    first = _basic_task("001", estimatedIterations=0, successCriteria=_SOUND)
    middle = {**_basic_task("002", successCriteria="`b.txt` is empty."), **patch}
    last = _basic_task("003", successCriteria="The diff from HEAD~1 adds a file.")
    _write(tmp_path, "plan-proposal.json", {"tasks": [first, middle, last]})
    seen = []

    def respond(attempt, prior_errors):
        seen.append(prior_errors)
        return _pointer("plan-proposal.json")

    pi.enforce_plan_ingestion(
        respond, max_retries=1, read_proposal=pi.file_reader(tmp_path))
    reply = seen[1]
    for task, its_rule, its_remedy in (
            (first, "'estimatedIterations'", "an integer >= 1"),
            (middle, rule, remedy),
            (last, "relational sha", "name a known base")):
        assert any(its_rule in e and its_remedy in e and repr(task["id"]) in e
                   and repr(task["successCriteria"]) in e for e in reply), (
            task["id"], reply)


def test_a_shape_fault_is_reported_once_and_invents_no_second_finding(tmp_path):
    """What a missing field leaves undecided is not reported as a fault."""
    _write(tmp_path, "plan-proposal.json", {"tasks": [
        "not a task",
        {"id": "002", "title": "t"},
        _basic_task("003", dependsOn="002", orderingOnly=["002"]),
        _basic_task("004", dependsOn=["002"]),
    ]})
    _, errors, _, _ = pi._parse_proposal((tmp_path / "plan-proposal.json").read_text())
    assert len(errors) == 3, errors
    assert "$.tasks[0]: expected an object" in errors[0]
    assert "missing or blank 'successCriteria'" in errors[1]
    assert "'dependsOn' must be an array" in errors[2]


def test_two_tasks_of_one_id_each_keep_their_own_criterion():
    payload = {"tasks": [
        _basic_task("001", successCriteria="Every leak is fixed."),
        _basic_task("001", successCriteria="Each page is checked.")]}
    _, errors, _, _ = pi._parse_proposal(json.dumps(payload))
    assert any("'Every leak is fixed.'" in e and "Each page" not in e
               for e in errors), errors
    assert any("duplicate id" in e and "'Each page is checked.'" in e
               for e in errors), errors


def test_a_faulty_phase_list_hides_no_untagged_task():
    payload = {
        "phases": [{"id": "one", "title": " "}, {"id": "Two", "title": "b"}],
        "tasks": [_basic_task("001", phase="one"), _basic_task("002")]}
    _, errors, _, _ = pi._parse_proposal(json.dumps(payload))
    for said in ("missing or blank 'title'", "phase id must match",
                 "'phases' but this task has no 'phase'"):
        assert any(said in e for e in errors), (said, errors)


def test_a_clause_that_breaks_two_rules_of_one_kind_reports_both():
    """The second used to come back only after the first was cured."""
    criteria = ("The last commit holds the file, and the log shows exactly one "
                "commit. The build is polled with `sleep 5` and nothing else.")
    kinds = {
        "unsatisfiable": len(pi._unsatisfiable_shape_matches(criteria)),
        "command form": len(pi._command_form_shape_clauses(criteria))}
    _, errors, _, _ = pi._parse_proposal(
        json.dumps({"tasks": [_basic_task("001", successCriteria=criteria)]}))
    assert kinds["command form"] > 1
    assert sum("pins a command form" in e for e in errors) == kinds["command form"]
    assert sum("structurally unsatisfiable" in e for e in errors) \
        == kinds["unsatisfiable"] >= 1


def test_a_refused_split_also_reports_every_finding():
    errors = pi.lint_worker_split(
        [_basic_task("001", estimatedIterations=0),
         _basic_task("002", successCriteria="Every leak is fixed."),
         _basic_task("003", dependsOn=["999"]),
         {"id": {"no": "id"}, "title": "t", "successCriteria": _SOUND}],
        assigned_task_id="000", existing_ids={"000", "001"})
    for said in ("an integer >= 1", "unenumerated-quantifier",
                 "unknown task '999'", "missing or blank 'id'",
                 "already exist in the plan: ['001']"):
        assert any(said in e for e in errors), (said, errors)
