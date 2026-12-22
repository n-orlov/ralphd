"""Task 005 (v0.27, PRD requirement B.1/B.2/B.3, #274, prompt side): once
the approach under review has taken at least one GRANTED cure pass,
review's own prompt gains a `## Confirmation review` section built
entirely from disk (`state.read_cure_lineage`, task 004's own
`cure-lineage.json`):

* every blocking finding of the previous granted pass, named by the id of
  the cure task `insert_cure_tasks` built for it, with its clause and
  `cured_when`;
* the diff range to check: that pass's own `pre_cure_head` to the
  workspace's CURRENT HEAD;
* the three checks, in order (rule-level closure of the listed findings,
  no regression in the diff range, one green run of the PRD's own tier
  suite) plus the "do not re-audit an untouched requirement" rule;
* review's own linking obligation for this confirmation review: every
  blocking finding must carry `reopens` (one of the listed cure task ids)
  or `regression: true`; neither field downgrades the finding to
  residual; an exposed secret and an absent requirement's behaviour stay
  blocking with neither field regardless (the two B.3 exceptions).

A first review of an approach that has taken no cure pass carries none of
this. `LoopSupervisor._confirmation_review_context` builds the text, and
`_review_extra_context` folds it into every real review prompt; this
module drives `build_prompt("review", extra=sup._confirmation_review_
context())` directly, the shape `tests/test_cure_worker_prompt.py`
already uses for this same PRD wave's worker-side section.

Every node here is red without this task's change: before it,
`LoopSupervisor` has no `_confirmation_review_context` method at all
(`AttributeError` on the very first line of each test).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from ralphd.engine import findings
from ralphd.engine.state import atomic_write_json, insert_cure_tasks

from tests.conftest import supervisor_factory

_supervisor = supervisor_factory(run_id="confirmation-review-prompt",
                                 run_root="run", workspace="workspace")

SECTION_HEADING = "## Confirmation review"


def _git(workspace: Path, *args) -> None:
    subprocess.run(["git", "-C", str(workspace), *args], check=True,
                   capture_output=True)


def _head(workspace: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(workspace), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True).stdout.strip()


def _init_git_repo(workspace: Path) -> str:
    _git(workspace, "init", "-q")
    _git(workspace, "config", "user.email", "test@example.com")
    _git(workspace, "config", "user.name", "test")
    (workspace / "a.txt").write_text("one\n")
    _git(workspace, "add", "a.txt")
    _git(workspace, "commit", "-q", "-m", "first")
    return _head(workspace)


def _commit(workspace: Path, name: str) -> str:
    (workspace / name).write_text("more\n")
    _git(workspace, "add", name)
    _git(workspace, "commit", "-q", "-m", name)
    return _head(workspace)


def _finding(clause: str, evidence: str, cured_when: str, **overrides) -> dict:
    payload = {"severity": "blocking", "curable": True, "clause": clause,
               "evidence": evidence, "cured_when": cured_when}
    payload.update(overrides)
    return payload


def test_after_one_pass_the_section_lists_findings_and_the_right_range(
        tmp_path):
    root = tmp_path / "run"
    sup = _supervisor(root, approach=1)
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})
    pre_cure_head = _init_git_repo(sup.workspace)

    blocking = [
        _finding("requirement C.1 (#141)", "evidence one", "cure one"),
        _finding("requirement C.2 (#141)", "evidence two", "cure two"),
    ]
    findings.write_findings_json(sup.run.findings_json_file, blocking)
    inserted = sup._take_cure_pass(1)
    assert len(inserted) == 2

    current_head = _commit(sup.workspace, "fix.txt")

    prompt = sup.build_prompt(
        "review", extra=sup._confirmation_review_context())

    assert SECTION_HEADING in prompt
    for cure_task_id, finding_payload in zip(inserted, blocking):
        assert cure_task_id in prompt
        assert finding_payload["clause"] in prompt
        assert finding_payload["cured_when"] in prompt

    assert f"{pre_cure_head}..{current_head}" in prompt

    idx_rule = prompt.index("closed at the level of its rule")
    idx_diff = prompt.index("breaks no requirement it touches")
    idx_tier = prompt.index("tier suite named by the PRD is green")
    assert idx_rule < idx_diff < idx_tier
    assert "not re-audit" in prompt

    assert "`reopens`" in prompt
    assert "regression: true" in prompt
    assert "downgraded to residual" in prompt
    assert "exposed secret" in prompt
    assert "absent altogether" in prompt


def test_a_resumed_fresh_supervisor_builds_the_identical_section(tmp_path):
    root = tmp_path / "run"
    sup1 = _supervisor(root, approach=1)
    atomic_write_json(sup1.run.tasks_file, {"version": 1, "tasks": []})
    _init_git_repo(sup1.workspace)

    blocking = [_finding("requirement C.1 (#141)", "evidence", "cure spec")]
    findings.write_findings_json(sup1.run.findings_json_file, blocking)
    sup1._take_cure_pass(1)
    _commit(sup1.workspace, "fix.txt")

    before = sup1._confirmation_review_context()
    assert before, "must actually build a section"

    # Episode 2: a brand-new `LoopSupervisor` over the SAME on-disk run
    # dir, nothing from `sup1` carried over in memory -- what a killed-
    # and-restarted process leaves behind.
    sup2 = _supervisor(root, approach=1)
    after = sup2._confirmation_review_context()
    assert after == before


def test_a_first_review_prompt_carries_none_of_the_section(tmp_path):
    root = tmp_path / "run"
    sup = _supervisor(root, approach=1)
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})
    _init_git_repo(sup.workspace)

    extra = sup._confirmation_review_context()
    assert extra == ""
    prompt = sup.build_prompt("review", extra=extra)

    assert SECTION_HEADING not in prompt
    assert "`reopens`" not in prompt
    assert "regression: true" not in prompt


def test_no_approach_yet_also_carries_none_of_the_section(tmp_path):
    root = tmp_path / "run"
    sup = _supervisor(root)
    assert sup._approach is None
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})

    extra = sup._confirmation_review_context()
    assert extra == ""


def test_section_removed_would_fail_the_pinning_assertions(tmp_path):
    """A control that pins the section against a hand-reverted copy of the
    extra text -- if `_confirmation_review_context` is ever deleted (or
    stops firing), this catches it exactly like `tests/test_cure_worker_
    prompt.py`'s own control does for the worker-side section."""
    root = tmp_path / "run"
    sup = _supervisor(root, approach=1)
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})
    _init_git_repo(sup.workspace)

    blocking = [_finding("requirement C.1 (#141)", "evidence", "cure spec")]
    findings.write_findings_json(sup.run.findings_json_file, blocking)
    sup._take_cure_pass(1)

    extra = sup._confirmation_review_context()
    reverted = extra.replace(SECTION_HEADING, "## Not confirmation (reverted)")
    prompt = sup.build_prompt("review", extra=reverted)
    assert SECTION_HEADING not in prompt

    real_prompt = sup.build_prompt(
        "review", extra=sup._confirmation_review_context())
    assert SECTION_HEADING in real_prompt


# -- A.1: the cure's criteria are its finding's cured_when, never `None` -------

_GATE_CURED_WHEN = "every clone resolves its own head and renders a range"


def _phased_plan(sup) -> None:
    sup.run.write_tasks({
        "version": 1,
        "phases": [{"id": "one", "title": "P1", "reviewFocus": "f",
                    "gate": "closed", "rounds": 0, "records": []}],
        "tasks": [{"id": "001", "title": "t", "phase": "one",
                   "status": "completed", "successCriteria": "c",
                   "dependsOn": []}]})


def _gate_cure_then_confirm(tmp_path, *, phase: bool, cured_when):
    """Take a peer-verdict-gate cure pass (final gate, or phase `one`'s gate)
    over one blocking finding, then build the confirmation review's prompt."""
    root = tmp_path / "run"
    sup = _supervisor(root, approach=1)
    _init_git_repo(sup.workspace)
    finding = {"severity": "blocking", "curable": True,
               "clause": "requirement A.3 (#9)", "evidence": "clone identity"}
    if cured_when is not None:
        finding["cured_when"] = cured_when
    if phase:
        _phased_plan(sup)
        sup._take_phase_cure_pass("one", "verdict_gate", 1, [finding])
        sup._phase_review_scope = {"planPhase": "one"}
    else:
        atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})
        if cured_when is None:
            # `_gate_findings` now refuses a curable finding with no
            # `cured_when`, so a pre-wave cure is written the way 0.41 did:
            # straight through `insert_cure_tasks`.
            insert_cure_tasks(sup.run, 1, [finding],
                              pre_cure_head=sup._workspace_head_sha())
        else:
            findings.write_findings_json(
                sup.run.verdict_gate_findings_json_file, [finding])
            sup._take_gate_cure_pass(1)
    _commit(sup.workspace, "fix.txt")
    return sup.build_prompt("review", extra=sup._confirmation_review_context())


def test_the_confirmation_review_after_a_gate_cure_carries_its_cured_when(
        tmp_path):
    """Both gates: the cure section quotes the gate finding's `cured_when`
    and never the string `None`."""
    for name, phase in (("final", False), ("phase", True)):
        prompt = _gate_cure_then_confirm(
            tmp_path / name, phase=phase, cured_when=_GATE_CURED_WHEN)
        assert SECTION_HEADING in prompt
        assert _GATE_CURED_WHEN in prompt, name
        assert "`cured_when`: 'None'" not in prompt
        assert "cured_when`: None" not in prompt
        assert "None" not in prompt.split(SECTION_HEADING, 1)[1].split(
            "### Diff range", 1)[0], name


def test_a_pre_wave_cure_with_no_cured_when_renders_it_as_unknown(tmp_path):
    for name, phase in (("final", False), ("phase", True)):
        prompt = _gate_cure_then_confirm(
            tmp_path / name, phase=phase, cured_when=None)
        section = prompt.split(SECTION_HEADING, 1)[1].split(
            "### Diff range", 1)[0]
        assert "`cured_when`: unknown" in section, name
        assert "None" not in section, name


# ---------------------------------------------------------------------------
# PRD v0.43 A.2 (prompts): the previous pass's cures that carried reviewer
# probes are listed, and review runs their committed regression tests first.
# ---------------------------------------------------------------------------

PROBE_HEADING = "### Reviewer probes of the previous pass's cures"


def _pass_with_probes(tmp_path, probed: list[int]):
    root = tmp_path / "run"
    sup = _supervisor(root, approach=1)
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})
    _init_git_repo(sup.workspace)
    blocking = [_finding("requirement C.1", "evidence one", "cure one"),
                _finding("requirement C.2", "evidence two", "cure two")]
    findings.write_findings_json(sup.run.findings_json_file, blocking)
    inserted = sup._take_cure_pass(1)
    doc = sup.run.read_tasks()
    paths = {}
    for i in probed:
        task = next(t for t in doc["tasks"] if t["id"] == inserted[i])
        paths[inserted[i]] = [f"/run/ralphd/artifacts/review-probes/0001/{i + 1}/test_probe_{i}.py"]
        task["reviewProbes"] = paths[inserted[i]]
    sup.run.write_tasks(doc)
    _commit(sup.workspace, "fix.txt")
    return sup, inserted, paths


def test_the_confirmation_prompt_lists_probed_cures_and_runs_their_tests_first(tmp_path):
    sup, inserted, paths = _pass_with_probes(tmp_path, [0])
    prompt = sup.build_prompt("review", extra=sup._confirmation_review_context())
    flat = " ".join(prompt.split())

    assert PROBE_HEADING in prompt
    section = prompt[prompt.index(PROBE_HEADING):prompt.index("### Check these three")]
    assert f"`{inserted[0]}`" in section
    assert paths[inserted[0]][0] in section
    # the cure without probes is not listed there
    assert f"`{inserted[1]}`" not in section
    assert "Before you write any new probe" in flat
    assert "committed tests in the project's own test layout and run them with its own test runner" in flat
    # the committed tests run before the checks, which come after the section
    assert prompt.index(PROBE_HEADING) < prompt.index("### Check these three")
    assert "docs/testing.md" not in prompt
    assert "verify-task" not in prompt


def test_the_confirmation_prompt_of_a_pass_without_probes_has_no_probe_section(tmp_path):
    sup, _inserted, _paths = _pass_with_probes(tmp_path, [])
    prompt = sup.build_prompt("review", extra=sup._confirmation_review_context())

    assert SECTION_HEADING in prompt
    assert PROBE_HEADING not in prompt
    assert "Before you write any new probe" not in prompt
