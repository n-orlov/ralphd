"""Task 002 (PRD requirement A.2): a `review-cure`-origin task
(`state.is_review_cure_origin`) is engine-inserted output from a REFUTED
review finding, not an ordinary planner task -- its `successCriteria` IS
the finding's own `cured_when` VERBATIM whenever the finding carried one
(`state.cure_task_from_finding`). A worker dispatched onto that task needs
told, in its own prompt, what "cure" means here: fix the CAUSE
`cured_when` names (not a narrower patch of the finding's own probe
cases), write and pass at least two same-rule cases the finding did not
list beside the finding's own examples, and petition rather than ship a
narrower fix when `cured_when` conflicts with something else.

`LoopSupervisor._worker_assignment_extra` renders this "## Fixing a
review finding" section, conditioned on `state.is_review_cure_origin
(task)`, and it is folded into the text `build_prompt` itself returns via
the `extra` parameter every worker dispatch already passes through
(`build_prompt(phase, extra, ...)` -> `"".join(parts)` with `extra`
appended) -- this module drives `build_prompt("worker", extra=...)`
directly, the same "worker prompt built by build_prompt" surface the
task's own criteria name, rather than reading `_worker_assignment_extra`'s
return value in isolation.

Unit-level, the same style `tests/test_worker_split_refusal_reprompt.py`
and `tests/test_approach_progress_context.py` already use for a block
`_worker_assignment_extra` conditionally appends: a `LoopSupervisor` built
directly via `supervisor_factory`, a task dict built by hand, and
`build_prompt("worker", extra=sup._worker_assignment_extra(task))` read
for the rendered section.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ralphd.engine import state
from tests.conftest import supervisor_factory

_supervisor = supervisor_factory(run_id="cure-worker-prompt", run_root="run",
                                 workspace="workspace")

SECTION_HEADING = "## Fixing a review finding"


def _cure_task(**over) -> dict:
    task = {
        "id": "cure-01-01",
        "title": "the parser rejects a leading zero on any numeric literal",
        "status": "pending",
        "successCriteria": "any numeric literal token rejects a leading "
                            "zero, not only the two probed in evidence",
        "origin": state.TASK_ORIGIN_REVIEW_CURE,
    }
    task.update(over)
    return task


def _planner_task(**over) -> dict:
    task = {"id": "014", "title": "add the export command",
            "status": "in-progress",
            "successCriteria": "cli export writes a valid tarball"}
    task.update(over)
    return task


def test_review_cure_task_prompt_carries_the_fixing_section(tmp_path):
    sup = _supervisor(Path(tmp_path))
    task = _cure_task()
    assert state.is_review_cure_origin(task)
    extra = sup._worker_assignment_extra(task)
    prompt = sup.build_prompt("worker", extra=extra)

    assert SECTION_HEADING in prompt
    # Tells the worker to fix the CAUSE `cured_when` names (the task's own
    # `successCriteria` is that text verbatim).
    assert "`cured_when`" in prompt
    assert "Fix the CAUSE" in prompt
    # Tells the worker to add >= two same-rule cases the finding did not
    # list, beside (not instead of) the finding's own examples.
    assert "at least two" in prompt
    assert "the finding did not list" in prompt
    assert "finding's own examples" in prompt
    # Tells the worker to petition rather than ship a narrower fix.
    assert "petition" in prompt
    assert "narrower fix" in prompt


def test_planner_origin_task_prompt_omits_the_fixing_section(tmp_path):
    sup = _supervisor(Path(tmp_path))
    task = _planner_task()
    assert not state.is_review_cure_origin(task)
    extra = sup._worker_assignment_extra(task)
    prompt = sup.build_prompt("worker", extra=extra)

    assert SECTION_HEADING not in prompt
    assert "cured_when" not in prompt


def test_no_task_selectable_prompt_omits_the_fixing_section(tmp_path):
    """`task` is `None` (nothing selectable) -- the section is about a
    task's own origin, so it must not appear when there is no task at
    all."""
    sup = _supervisor(Path(tmp_path))
    extra = sup._worker_assignment_extra(None)
    prompt = sup.build_prompt("worker", extra=extra)

    assert SECTION_HEADING not in prompt


def test_section_removed_would_fail_the_pinning_assertions(tmp_path):
    """A control that pins the same section against a hand-reverted copy
    of the extra text -- if `_worker_assignment_extra`'s review-cure
    branch is ever deleted, this assertion (run against the REAL method)
    fails exactly the way the pinning assertions above would."""
    sup = _supervisor(Path(tmp_path))
    task = _cure_task()
    extra = sup._worker_assignment_extra(task)
    reverted = extra.replace(SECTION_HEADING, "## Task info (reverted)")
    prompt = sup.build_prompt("worker", extra=reverted)

    assert SECTION_HEADING not in prompt
    # ...but the real, un-reverted method output still carries it -- this
    # is the assertion that actually catches a real removal of the branch.
    real_prompt = sup.build_prompt("worker", extra=sup._worker_assignment_extra(task))
    assert SECTION_HEADING in real_prompt


# ---------------------------------------------------------------------------
# PRD v0.42 A.2: a task that REPLACES a cure keeps the cure's lineage.
#
# `state.is_review_cure` is the one predicate: a task whose `supersedes` chain
# reaches a review-cure task of the current pass is a cure whatever its own
# `origin`. The worker prompt, the verify prompt, the outstanding-cure guard
# and the confirmation matching call it, and a replacement carries the root
# cure's id, `cured_when` and probe history beside its OWN criteria.
# ---------------------------------------------------------------------------

import pytest  # noqa: E402

from ralphd.engine import findings as findings_mod  # noqa: E402
from ralphd.engine.loop import REJECTED_EVENT  # noqa: E402
from tests.conftest import make_supervisor  # noqa: E402

ROOT_CURED_WHEN = ("every numeric literal token rejects a leading zero, in "
                   "any base prefix")
REPLACEMENT_CRITERIA = ("the lexer rejects leading zeros in decimal, octal "
                        "and hex literals, with a test per base")
VERIFY_HEADING = "## Checking the rule, not just the listed cases"


def _cure_run(tmp_path, extra_tasks=(), *, rejections=("probe 0o17 still lexes",)):
    """A supervisor on a run whose approach 1 granted one cure pass for the
    root cure task `cure-01-01` (skipped: a replacement took over) and whose
    verify rejected that cure `rejections` times."""
    root = {"id": "cure-01-01", "title": "reject leading zeros",
            "status": "skipped", "successCriteria": ROOT_CURED_WHEN,
            "origin": state.TASK_ORIGIN_REVIEW_CURE,
            "validationNotes": "probe 0o17 still lexes"}
    sup = make_supervisor(Path(tmp_path), run_id="a2-lineage", approach=1,
                          tasks=[root, *extra_tasks], cfg_defaults=False)
    state.record_cure_pass_lineage(
        sup.run.root, approach=1, pre_cure_head="abc",
        findings_by_cure_task_id={"cure-01-01": {
            "clause": "leading zero", "curedWhen": ROOT_CURED_WHEN}})
    for i, reason in enumerate(rejections, start=1):
        sup.run.emit(REJECTED_EVENT, taskId="cure-01-01",
                     attempt=i, reason=reason)
    return sup


def _resolver_replacement(**over) -> dict:
    """The replacement an engine before 0.46 had its resolver insert."""
    task = {"id": "002", "title": "lex leading zeros per base",
            "status": "pending", "successCriteria": REPLACEMENT_CRITERIA,
            "origin": "resolver", "supersedes": ["cure-01-01"]}
    task.update(over)
    return task


def _steer_replacement(sup) -> dict:
    """The steer `task-insert` path, run for real: it stamps its own origin."""
    result = state.steer_task_insert(sup.run, {
        "id": "steer-02", "title": "lex leading zeros per base",
        "successCriteria": REPLACEMENT_CRITERIA,
        "supersedes": ["cure-01-01"]})
    assert result["inserted"] is True
    return next(t for t in sup.run.read_tasks()["tasks"]
                if t["id"] == "steer-02")


def _built(sup, task):
    worker = sup.build_prompt("worker", extra=sup._worker_assignment_extra(task))
    verify = sup.build_prompt("verify", extra=sup._verify_task_extra(task),
                              prompt_name="task-verify")
    return worker, verify


@pytest.mark.parametrize("kind", ["resolver-insert", "steer-task-insert"])
def test_a_task_that_supersedes_a_review_cure_gets_both_cure_sections(
        tmp_path, kind):
    if kind == "resolver-insert":
        task = _resolver_replacement(id="001")
        sup = _cure_run(tmp_path, [task])
    else:
        sup = _cure_run(tmp_path)
        task = _steer_replacement(sup)
    assert not state.is_review_cure_origin(task)
    assert task["origin"] != state.TASK_ORIGIN_REVIEW_CURE
    assert state.is_review_cure(sup.run.read_tasks()["tasks"], task,
                                sup._current_pass_cure_ids())

    worker, verify = _built(sup, task)

    assert SECTION_HEADING in worker
    assert "at least two" in worker
    assert "the finding did not list" in worker
    assert VERIFY_HEADING in verify
    assert "NOT taken from the finding's own evidence" in verify


def test_a_planner_task_that_supersedes_no_cure_gets_neither_section(tmp_path):
    other = {"id": "003", "title": "other", "status": "skipped",
             "successCriteria": "other works"}
    sup = _cure_run(tmp_path, [other])
    task = _planner_task(supersedes=["003"])

    worker, verify = _built(sup, task)

    assert SECTION_HEADING not in worker
    assert VERIFY_HEADING not in verify


def test_a_replacement_keeps_its_own_criteria_and_shows_the_roots_lineage(
        tmp_path):
    """Two hops: 003 replaces 002, which replaced the root cure. Its criteria
    differ from the root's; they stay, and the root's id, `cured_when` and
    probe history (its recorded rejection reasons, with `validationNotes` as
    the fallback for a hop that has no event) are rendered beside them."""
    hop1 = _resolver_replacement(
        status="skipped", validationNotes="notes-only rejection of hop 1")
    hop2 = _resolver_replacement(
        id="003", title="lex leading zeros, per base, again",
        successCriteria="octal literals starting 0o reject a leading zero",
        supersedes=["002"])
    sup = _cure_run(tmp_path, [hop1, hop2],
                    rejections=("first probe: 0o17 still lexes",
                                "second probe: 0x01 still lexes"))

    worker, verify = _built(sup, hop2)

    for prompt in (worker, verify):
        assert "octal literals starting 0o reject a leading zero" in prompt
        assert "`cure-01-01`" in prompt
        assert ROOT_CURED_WHEN in prompt
        assert "first probe: 0o17 still lexes" in prompt
        assert "second probe: 0x01 still lexes" in prompt
        assert "notes-only rejection of hop 1" in prompt
    # the replacement's criteria are not overwritten by the root's
    assert "- **successCriteria**: octal literals starting 0o reject" in worker
    assert f"- **successCriteria**: {ROOT_CURED_WHEN}" not in worker


def test_the_roots_review_cure_prompt_text_is_unchanged_for_the_cure_itself(
        tmp_path):
    sup = _cure_run(tmp_path)
    root = sup.run.read_tasks()["tasks"][0]

    worker, verify = _built(sup, root)

    assert SECTION_HEADING in worker and VERIFY_HEADING in verify
    assert "REPLACES" not in worker and "REPLACES" not in verify


def test_a_reopens_naming_the_replacement_resolves_to_the_root_cure(tmp_path):
    hop1 = _resolver_replacement(status="skipped")
    hop2 = _resolver_replacement(id="003", supersedes=["002"])
    sup = _cure_run(tmp_path, [hop1, hop2])
    tasks = sup.run.read_tasks()["tasks"]
    current = sup._current_pass_cure_ids()
    finding = {"severity": "blocking", "clause": "leading zero",
               "evidence": "0x01 lexes", "reopens": "003"}

    assert state.root_cure_task_id(tasks, "003", current) == "cure-01-01"
    assert findings_mod.reopened_root_finding_ids(
        [finding], tasks, current) == {"cure-01-01"}
    # linked to the listed cure through the replacement: not downgraded
    assert findings_mod.confirmation_review_downgrade_candidates(
        [finding], {"cure-01-01"}, tasks, current) == []
    # the same `reopens` with no task table resolves nothing: a candidate
    assert findings_mod.confirmation_review_downgrade_candidates(
        [finding], {"cure-01-01"}) == [finding]


def test_an_outstanding_replacement_is_an_outstanding_cure(tmp_path):
    sup = _cure_run(tmp_path, [_resolver_replacement()])

    outstanding = sup._review_cure_origin_outstanding()

    assert [t["id"] for t in outstanding] == ["002"]
    # once the replacement is terminal the guard is clear
    tasks = sup.run.read_tasks()
    for t in tasks["tasks"]:
        if t["id"] == "002":
            t["status"] = "validated"
    sup.run.write_tasks(tasks)
    assert sup._review_cure_origin_outstanding() == []


def test_ancestry_from_an_earlier_pass_is_not_a_cure_of_the_current_pass(
        tmp_path):
    """Compatibility: the cure `cure-01-01` belongs to an earlier pass; a
    later pass targets `cure-02-01` only. A task whose only cure ancestry is
    the earlier pass's is not a cure of the current pass."""
    stale = _resolver_replacement(id="004")
    current_cure = {"id": "cure-02-01", "title": "new rule", "status": "pending",
                    "successCriteria": "the new rule holds",
                    "origin": state.TASK_ORIGIN_REVIEW_CURE}
    sup = _cure_run(tmp_path, [stale, current_cure])
    state.record_cure_pass_lineage(
        sup.run.root, approach=1, pre_cure_head="def",
        findings_by_cure_task_id={"cure-02-01": {
            "clause": "new", "curedWhen": "the new rule holds"}})
    tasks = sup.run.read_tasks()["tasks"]

    assert sup._current_pass_cure_ids() == frozenset({"cure-02-01"})
    assert not state.is_review_cure(tasks, stale, sup._current_pass_cure_ids())
    assert [t["id"] for t in sup._review_cure_origin_outstanding()] == [
        "cure-02-01"]
    worker, verify = _built(sup, stale)
    assert SECTION_HEADING not in worker and VERIFY_HEADING not in verify


def _two_pass_run(tmp_path):
    """Pass 1 granted cure `cure-01-01`; resolver insert 002 replaced it
    (skipped, verify rejected it). Pass 2's confirmation review reopened the
    finding naming 002, so pass 2's cure `cure-02-01` carries
    `reopensCureTaskId: "002"`; resolver insert 003 replaced THAT, with
    criteria of its own. Pass 2 is the current pass."""
    hop1 = _resolver_replacement(
        status="skipped", validationNotes="002 notes: 0x01 still lexes")
    cure2 = {"id": "cure-02-01", "title": "reject leading zeros, reopened",
             "status": "skipped",
             "successCriteria": "pass-2 cured_when of the reopened finding",
             "origin": state.TASK_ORIGIN_REVIEW_CURE,
             "reopensCureTaskId": "002"}
    hop2 = _resolver_replacement(
        id="003", title="lex leading zeros once more",
        successCriteria="binary literals starting 0b reject a leading zero",
        supersedes=["cure-02-01"])
    sup = _cure_run(tmp_path, [hop1, cure2, hop2],
                    rejections=("pass-1 probe: 0o17 still lexes",))
    state.record_cure_pass_lineage(
        sup.run.root, approach=1, pre_cure_head="def",
        findings_by_cure_task_id={"cure-02-01": {
            "clause": "leading zero",
            "curedWhen": "pass-2 cured_when of the reopened finding"}})
    sup.run.emit(REJECTED_EVENT, taskId="cure-02-01",
                 attempt=1, reason="pass-2 probe: 0b01 still lexes")
    return sup, hop2


def test_a_replacement_of_a_later_pass_resolves_through_history_to_the_root(
        tmp_path):
    """The current-pass filter resolves only the first link (003 -> the
    current pass's `cure-02-01`); the historical links after it
    (`reopensCureTaskId` 002, 002's own `supersedes`) are followed
    unrestricted, so the root is the original `cure-01-01`, not 002."""
    sup, hop2 = _two_pass_run(tmp_path)
    tasks = sup.run.read_tasks()["tasks"]
    current = sup._current_pass_cure_ids()
    assert current == frozenset({"cure-02-01"})

    assert state.root_cure_task_id(tasks, "003", current) == "cure-01-01"
    assert state.review_cure_lineage_ids(tasks, "003", current) == [
        "003", "cure-02-01", "002", "cure-01-01"]
    finding = {"severity": "blocking", "clause": "leading zero",
               "evidence": "0b01 lexes", "reopens": "003"}
    assert findings_mod.reopened_root_finding_ids(
        [finding], tasks, current) == {"cure-01-01"}
    assert findings_mod.confirmation_review_downgrade_candidates(
        [finding], {"cure-02-01"}, tasks, current) == []

    worker, verify = _built(sup, hop2)
    for prompt in (worker, verify):
        assert "binary literals starting 0b reject a leading zero" in prompt
        assert "root cure task**: `cure-01-01`" in prompt
        assert f"root `cured_when`**: {ROOT_CURED_WHEN}" in prompt
        assert "root `cured_when`**: lex" not in prompt
        # the probe history of the whole lineage, the root's included
        assert "pass-1 probe: 0o17 still lexes" in prompt
        assert "002 notes: 0x01 still lexes" in prompt
        assert "pass-2 probe: 0b01 still lexes" in prompt
    assert ("- **successCriteria**: binary literals starting 0b reject"
            in worker)


# -- v0.43 A.4: an amend ruling over a root cure's `cured_when` ---------------

RULED = "every numeric literal token rejects a leading zero in decimal only"
HISTORICAL = "(HISTORICAL, no longer the rule"


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    from ralphd.engine import loop as loop_mod
    cfg = Path(tmp_path) / "config"
    cfg.mkdir()
    monkeypatch.setattr(loop_mod, "CONFIG_DIR", cfg)
    return cfg


def _ruling(config_dir, text, *, waive=False, task="cure-01-01", approach=1):
    return state.write_amendment(config_dir, task, text, waive=waive,
                                 approach=approach)


def _root(sup) -> dict:
    return next(t for t in sup.run.read_tasks()["tasks"]
                if t["id"] == "cure-01-01")


def test_prompts_for_an_amended_root_cure_present_the_original_as_historical(
        tmp_path, config_dir):
    name = _ruling(config_dir, RULED)
    sup = _cure_run(tmp_path)

    for prompt in _built(sup, _root(sup)):
        assert HISTORICAL in prompt and name in prompt
        original = prompt.index(f"{HISTORICAL}")
        assert ROOT_CURED_WHEN in prompt[original:original + 400]
        rule = prompt.index("the rule now")
        assert RULED in prompt[rule:rule + 200]


def test_prompts_for_a_waived_root_cure_present_the_original_and_no_rule(
        tmp_path, config_dir):
    name = _ruling(config_dir, "not an obligation after all", waive=True)
    sup = _cure_run(tmp_path)

    worker, verify = _built(sup, _root(sup))
    for prompt in (worker, verify):
        assert HISTORICAL in prompt and name in prompt
        assert ROOT_CURED_WHEN in prompt
        rule = prompt.index("the rule now")
        assert "none -- the operator waived" in prompt[rule:rule + 120]
    assert "not an obligation after all" not in worker
    # The verifier gets the amendment itself in its settled section
    # (PRD v0.45 E.3), and nowhere else: not as the rule of the cure.
    before, settled = verify.split("\n## Settled for this task\n")
    settled, after = settled.split("\n## ", 1)
    assert "(WAIVE, recorded " in settled
    assert "not an obligation after all" in settled
    assert "not an obligation after all" not in before + after


def test_prompts_for_a_replacement_of_an_amended_cure_present_the_ruling_as_the_rule(
        tmp_path, config_dir):
    _ruling(config_dir, RULED)
    sup = _cure_run(tmp_path, [_resolver_replacement()])
    replacement = next(t for t in sup.run.read_tasks()["tasks"]
                       if t["id"] == "002")

    for prompt in _built(sup, replacement):
        assert HISTORICAL in prompt and "`cure-01-01`" in prompt
        assert "the rule now" in prompt and RULED in prompt
        # the lineage no longer offers the original as the root's rule
        assert f"- **root `cured_when`**: {ROOT_CURED_WHEN}" not in prompt


def test_prompts_for_a_cure_with_no_ruling_have_no_historical_marker(
        tmp_path, config_dir):
    sup = _cure_run(tmp_path, [_resolver_replacement()])
    replacement = next(t for t in sup.run.read_tasks()["tasks"]
                       if t["id"] == "002")

    for task in (_root(sup), replacement):
        for prompt in _built(sup, task):
            assert "HISTORICAL" not in prompt
            assert "the rule now" not in prompt
    worker, _ = _built(sup, replacement)
    assert f"- **root `cured_when`**: {ROOT_CURED_WHEN}" in worker


def _cure_section(prompt: str) -> str:
    """The cure section of a built worker or verify prompt: from its heading
    to the next second-level heading."""
    for heading in (SECTION_HEADING, VERIFY_HEADING):
        if heading in prompt:
            start = prompt.index(heading)
            end = prompt.find("\n## ", start + len(heading))
            return prompt[start:end if end != -1 else len(prompt)]
    raise AssertionError("no cure section in the prompt")


@pytest.mark.parametrize("waive", [False, True])
def test_the_confirmation_review_checks_off_no_replaced_rule(
        tmp_path, config_dir, waive):
    """v0.46 R3.3: review is not given a replaced `cured_when` to check."""
    _ruling(config_dir, RULED, waive=waive)
    section = _cure_run(tmp_path)._confirmation_review_context()
    assert ROOT_CURED_WHEN not in section
    assert (RULED in section) is not waive
    assert ("waived by an operator ruling" in section) is waive


@pytest.mark.parametrize("waive", [False, True])
@pytest.mark.parametrize("ruled", ["cure-01-01", "002"])
def test_a_rule_replaced_in_an_earlier_pass_is_no_root_rule(
        tmp_path, config_dir, ruled, waive):
    """v0.46 R3.3: the cure that reopened the finding says what binds now."""
    sup, hop2 = _two_pass_run(tmp_path)
    _ruling(config_dir, RULED, waive=waive, task=ruled)
    for prompt in _built(sup, hop2):
        assert ROOT_CURED_WHEN not in _cure_section(prompt)
        assert ("root `cured_when`**: pass-2 cured_when of the reopened "
                "finding") in prompt
        assert "pass-1 probe: 0o17 still lexes" in prompt


# Every directive that tells a worker or verifier to test, generalise,
# petition or reject on the rule `cured_when` states.
RULE_DIRECTIVES = (
    "Fix the CAUSE `cured_when` names",
    "at least two cases of the SAME rule",
    "If satisfying `cured_when` as written",
    "a case `cured_when` rejects",
    "try at least one case of the SAME rule",
    "from the rule `cured_when` states",
    "If that case still fails",
)
WAIVED_WORKER = "do NOT write cases of the historical `cured_when`"
WAIVED_VERIFY = "do NOT construct or run cases of the historical text"


@pytest.mark.parametrize("which", ["root", "replacement"])
def test_a_waived_cures_prompts_never_ask_for_the_waived_text_to_be_tested(
        tmp_path, config_dir, which):
    """The waiver leaves no rule: neither the worker nor the verify prompt
    may then tell the hat to generalise, test, petition or reject on the
    historical `cured_when` -- only the 'none' rule and the instruction not
    to test it."""
    _ruling(config_dir, "not an obligation after all", waive=True)
    sup = _cure_run(tmp_path, [_resolver_replacement()])
    task = (_root(sup) if which == "root" else
            next(t for t in sup.run.read_tasks()["tasks"] if t["id"] == "002"))

    worker, verify = (_cure_section(p) for p in _built(sup, task))

    for section in (worker, verify):
        assert "the rule now**: none" in section
        for directive in RULE_DIRECTIVES:
            assert directive not in section, (directive, section)
        assert "Fix the CAUSE" not in section
    assert WAIVED_WORKER in worker and "do NOT petition it" in worker
    assert WAIVED_VERIFY in verify and "do NOT reject on it" in verify


@pytest.mark.parametrize("which", ["root", "replacement"])
def test_an_amended_cures_directives_name_the_rulings_rule(
        tmp_path, config_dir, which):
    _ruling(config_dir, RULED)
    sup = _cure_run(tmp_path, [_resolver_replacement()])
    task = (_root(sup) if which == "root" else
            next(t for t in sup.run.read_tasks()["tasks"] if t["id"] == "002"))

    worker, verify = (_cure_section(p) for p in _built(sup, task))

    for section in (worker, verify):
        assert RULED in section
        # no directive holds the work to the historical text any more
        for directive in RULE_DIRECTIVES:
            if "`cured_when`" in directive:
                assert directive not in section, (directive, section)
    assert "Fix the CAUSE the ruling's rule names" in worker
    assert "at least two cases of the SAME rule" in worker
    assert "If satisfying the ruling's rule (not the historical" in worker
    assert "a case the ruling's rule rejects" in worker
    assert ("construct it yourself from the rule the operator ruling states "
            "(not the historical `cured_when`)") in verify
    assert verify.rstrip().endswith("reject.")
    assert WAIVED_WORKER not in worker and WAIVED_VERIFY not in verify


@pytest.mark.parametrize("which", ["root", "replacement"])
def test_an_unruled_cures_directives_still_name_cured_when(tmp_path, which):
    sup = _cure_run(tmp_path, [_resolver_replacement()])
    task = (_root(sup) if which == "root" else
            next(t for t in sup.run.read_tasks()["tasks"] if t["id"] == "002"))

    worker, verify = (_cure_section(p) for p in _built(sup, task))

    for directive in RULE_DIRECTIVES[:4]:
        assert directive in worker, directive
    for directive in RULE_DIRECTIVES[4:]:
        assert directive in verify, directive
    assert WAIVED_WORKER not in worker and WAIVED_VERIFY not in verify


def test_prompts_for_a_replacement_of_an_amended_reopened_cure_name_its_own_original(
        tmp_path, config_dir):
    """A ruling on the current pass's reopened cure `cure-02-01` makes ITS
    `cured_when` the historical text, never the pass-1 root's: the cure a
    replacement supersedes is the one whose clause it is held to."""
    name = _ruling(config_dir, RULED, task="cure-02-01")
    sup, hop2 = _two_pass_run(tmp_path)

    for prompt in _built(sup, hop2):
        assert name in prompt
        historical = prompt.index(HISTORICAL)
        line = prompt[prompt.rindex("\n", 0, historical):
                      prompt.index("\n", historical)]
        assert "cure `cure-02-01`" in line
        assert "pass-2 cured_when of the reopened finding" in line
        assert ROOT_CURED_WHEN not in line
        rule = prompt.index("the rule now")
        assert RULED in prompt[rule:rule + 200]
