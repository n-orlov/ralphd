"""Task 004 (v0.27, B.5 foundation, PRD requirement B.5, #274): the
disk-backed foundation a later confirmation review (B.1) and its
identity-based no-progress rule (B.4) build on.

Every granted cure pass -- review's own (`LoopSupervisor._take_cure_pass`)
and the peer verdict gate's (`_take_gate_cure_pass`) -- calls
`state.insert_cure_tasks` with the pass's blocking findings and the
workspace HEAD it was taken at (`pre_cure_head`). This task makes THAT one
call persist a run-scope, disk-backed ledger (`state.cure_lineage_path`/
`CURE_LINEAGE_FILE`) surviving a resume: one entry per granted pass,
keyed by the cure task id built for each finding, carrying that finding's
own `clause`/`cured_when` and the pass's `pre_cure_head` -- what B.1's
"## Confirmation review" section (a later task) reads to list "every
blocking finding of the previous granted pass, named by the id of the
cure task `insert_cure_tasks` built for each ... with its clause and
`cured_when`" and "the diff range ... the `pre_cure_head` handed to
`insert_cure_tasks`".

It also makes a finding carrying `reopens` (a listed cure task id a
confirmation review found still open) stamp the cure task built from it
with the ancestor it descends from, on that task's own `tasks.json`
entry -- what B.4 (a later task) follows back to a finding's root
identity "never from the id's spelling".

Two groups of nodes, both driving the real `state.insert_cure_tasks` (the
one call both `_take_cure_pass` and `_take_gate_cure_pass` make) rather
than a mock of either call site:

* the lineage record itself -- exists after one pass, accumulates across
  passes, and reads back identical from a brand-new `LoopSupervisor` over
  the same on-disk run dir (no shared Python state);
* the ancestor field a `reopens` finding's cure task carries in
  `tasks.json`.

Every node here is red without this task's change: before it, `state` has
no `cure_lineage_path`/`read_cure_lineage`/`record_cure_pass_lineage` at
all (an `AttributeError`/`ImportError` on the very first line of each
test), and `cure_task_from_finding` stamps no `reopensCureTaskId`.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from ralphd.engine import findings
from ralphd.engine.state import (
    RunDir,
    atomic_write_json,
    insert_cure_tasks,
    read_cure_lineage,
)

from tests.conftest import supervisor_factory

_supervisor = supervisor_factory(
    run_id="task004-cure-lineage", cfg_defaults=False,
    status={"state": "running"},
    prd="# task 004 fixture PRD\n\nDo the thing.\n", max_approaches=3,
    operator_input_needed_pause=False)


def _finding(clause: str, evidence: str, cured_when: str, **overrides) -> dict:
    payload = {"severity": "blocking", "curable": True, "clause": clause,
               "evidence": evidence, "cured_when": cured_when}
    payload.update(overrides)
    return payload


def _cure_tasks(run: RunDir) -> list[dict]:
    return [t for t in run.read_tasks()["tasks"]
           if t.get("origin") == "review-cure"]


# ---------------------------------------------------------------------------
# The lineage record itself.
# ---------------------------------------------------------------------------


def test_the_record_exists_after_one_pass_keyed_by_cure_task_id(tmp_path):
    root = tmp_path / "run"
    sup = _supervisor(root, max_approaches=3)
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})

    blocking = [
        _finding("requirement C.1 (#141)",
                 "the worker never wrote the notify tool",
                 "a notify tool call is always emitted"),
        _finding("requirement C.2 (#141)",
                 "the worker skipped the retry backoff",
                 "a retry always waits out the backoff"),
    ]
    findings.write_findings_json(sup.run.findings_json_file, blocking)

    inserted = sup._take_cure_pass(1)
    assert len(inserted) == 2

    lineage = read_cure_lineage(sup.run.root)
    assert len(lineage["passes"]) == 1
    entry = lineage["passes"][0]
    assert entry["approach"] == 1
    # a non-git workspace's `_workspace_head_sha()` is `None` -- the record
    # still persists the pass, with that exact value, same optionality
    # `preCureHeads` already gives it.
    assert entry["preCureHead"] == sup._workspace_head_sha()
    assert set(entry["findings"]) == set(inserted)
    for cure_task_id, finding_payload in zip(inserted, blocking):
        assert entry["findings"][cure_task_id] == {
            "clause": finding_payload["clause"],
            "curedWhen": finding_payload["cured_when"],
        }


def test_a_second_granted_pass_appends_rather_than_overwrites(tmp_path):
    root = tmp_path / "run"
    sup = _supervisor(root, max_approaches=3)
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})

    first = [_finding("requirement C.1 (#141)", "evidence one", "cure one")]
    findings.write_findings_json(sup.run.findings_json_file, first)
    sup._take_cure_pass(1)

    # The second review is a CONFIRMATION review (pass 1 was granted), so
    # its blocking finding carries `regression: true` to stay blocking
    # (B.3, task 006) -- an unlinked one is downgraded to residual and
    # earns no cure task (tests/test_confirmation_downgrade.py).
    second = [_finding("requirement C.2 (#141)", "evidence two", "cure two",
                       regression=True)]
    findings.write_findings_json(sup.run.findings_json_file, second)
    sup._take_cure_pass(1)

    lineage = read_cure_lineage(sup.run.root)
    assert len(lineage["passes"]) == 2
    assert lineage["passes"][0]["findings"] != lineage["passes"][1]["findings"]


def test_the_gates_own_cure_pass_persists_the_same_shape_of_record(tmp_path):
    root = tmp_path / "run"
    sup = _supervisor(root, max_approaches=3)
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})

    blocking = [_finding("requirement D.1", "gate-observed evidence",
                         "gate cure specification")]
    findings.write_findings_json(sup.run.verdict_gate_findings_json_file,
                                 blocking)

    sup._take_gate_cure_pass(1)

    cure_task_ids = [t["id"] for t in _cure_tasks(sup.run)]
    assert len(cure_task_ids) == 1

    lineage = read_cure_lineage(sup.run.root)
    assert len(lineage["passes"]) == 1
    entry = lineage["passes"][0]
    assert entry["findings"][cure_task_ids[0]] == {
        "clause": blocking[0]["clause"],
        "curedWhen": blocking[0]["cured_when"],
    }


def test_a_fresh_loopsupervisor_over_the_same_run_dir_reads_it_identically(
        tmp_path):
    root = tmp_path / "run"
    sup1 = _supervisor(root, max_approaches=3)
    sup1._approach = 1
    atomic_write_json(sup1.run.tasks_file, {"version": 1, "tasks": []})

    blocking = [_finding("requirement C.1 (#141)",
                         "the worker never wrote the notify tool",
                         "a notify tool call is always emitted")]
    findings.write_findings_json(sup1.run.findings_json_file, blocking)
    sup1._take_cure_pass(1)

    before = read_cure_lineage(sup1.run.root)
    assert before["passes"], "the pass must actually have written a record"

    # Episode 2: a brand-new `LoopSupervisor`, constructed over the SAME
    # on-disk run dir, with nothing from `sup1` carried over in memory --
    # what a killed-and-restarted process leaves behind (the same shape
    # `tests/test_cure_pass.py::test_resume_mid_cure_never_appends_the_
    # cure_tasks_twice` already drives for `curePasses`).
    sup2 = _supervisor(root, max_approaches=3)

    after = read_cure_lineage(sup2.run.root)
    assert after == before


# ---------------------------------------------------------------------------
# A reopen's new cure task names its ancestor.
# ---------------------------------------------------------------------------


def test_a_reopens_finding_stamps_its_new_cure_task_with_the_ancestor(
        tmp_path):
    root = tmp_path / "run"
    run = RunDir(root=root)
    atomic_write_json(run.tasks_file, {"version": 1, "tasks": []})

    root_finding = _finding("requirement C.1 (#141)", "first counterexample",
                            "the broken rule is closed")
    inserted_first = insert_cure_tasks(run, 1, [root_finding],
                                       pre_cure_head="deadbeef01")
    ancestor_id = inserted_first[0]

    reopen_finding = _finding(
        "requirement C.1 (#141)", "a second, unlisted counterexample",
        "the broken rule is closed", reopens=ancestor_id)
    inserted_second = insert_cure_tasks(run, 1, [reopen_finding],
                                        pre_cure_head="deadbeef02")
    new_cure_task_id = inserted_second[0]
    assert new_cure_task_id != ancestor_id

    tasks_by_id = {t["id"]: t for t in run.read_tasks()["tasks"]}
    assert tasks_by_id[ancestor_id].get("reopensCureTaskId") is None
    assert tasks_by_id[new_cure_task_id]["reopensCureTaskId"] == ancestor_id

    # the lineage record for the second pass names the SAME cure task id,
    # so a later reader can cross-reference the ancestor link against the
    # finding text it was reopened over.
    lineage = read_cure_lineage(run.root)
    assert lineage["passes"][1]["findings"][new_cure_task_id]["clause"] == \
        reopen_finding["clause"]


def test_a_finding_with_no_reopens_leaves_the_field_absent(tmp_path):
    root = tmp_path / "run"
    run = RunDir(root=root)
    atomic_write_json(run.tasks_file, {"version": 1, "tasks": []})

    ordinary = _finding("requirement C.1 (#141)", "evidence", "cure spec")
    inserted = insert_cure_tasks(run, 1, [ordinary], pre_cure_head="deadbeef")

    tasks_by_id = {t["id"]: t for t in run.read_tasks()["tasks"]}
    assert "reopensCureTaskId" not in tasks_by_id[inserted[0]]


# ---------------------------------------------------------------------------
# PRD v0.42 A.3 part 1: pre-cure heads per repository.
# ---------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> str:
    import subprocess
    return subprocess.run(["git", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


def _checkout(path: Path) -> str:
    """A real one-commit git checkout at `path`; returns its HEAD sha."""
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "t@example.invalid")
    _git(path, "config", "user.name", "t")
    (path / "seed.txt").write_text(path.name)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "seed")
    return _git(path, "rev-parse", "HEAD")


def _pass_over(workspace: Path, tmp_path: Path):
    sup = _supervisor(tmp_path / "run", workspace=workspace)
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})
    findings.write_findings_json(
        sup.run.findings_json_file,
        [_finding("requirement A.3", "no range", "a range per repository")])
    assert sup._take_cure_pass(1)
    return sup, read_cure_lineage(sup.run.root)["passes"][0]


def test_a_workspace_of_two_checkouts_records_a_head_for_each(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    api = _checkout(workspace / "api")
    web = _checkout(workspace / "web")
    (workspace / "notes").mkdir()           # not a checkout: never recorded

    sup, entry = _pass_over(workspace, tmp_path)

    assert entry["preCureRepoHeads"] == {"api": api, "web": web}
    # the root is not a checkout, so the singular head is still unresolved
    assert entry["preCureHead"] is None
    assert sup._workspace_repo_heads() == {"api": api, "web": web}


def test_the_current_heads_follow_each_checkout_independently(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _checkout(workspace / "api")
    web = _checkout(workspace / "web")
    sup, entry = _pass_over(workspace, tmp_path)

    (workspace / "api" / "more.txt").write_text("x")
    _git(workspace / "api", "add", "-A")
    _git(workspace / "api", "commit", "-q", "-m", "later")
    current = sup._workspace_repo_heads()

    assert current["web"] == web == entry["preCureRepoHeads"]["web"]
    assert current["api"] != entry["preCureRepoHeads"]["api"]
    assert current["api"] == _git(workspace / "api", "rev-parse", "HEAD")


def test_a_checkout_whose_head_does_not_resolve_keeps_its_key_as_null(
        tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    api = _checkout(workspace / "api")
    (workspace / "empty").mkdir()
    _git(workspace / "empty", "init", "-q")          # no commit: no HEAD

    _sup, entry = _pass_over(workspace, tmp_path)

    assert entry["preCureRepoHeads"] == {"api": api, "empty": None}


def test_a_single_checkout_root_records_exactly_as_before(tmp_path):
    workspace = tmp_path / "ws"
    head = _checkout(workspace)
    _checkout(workspace / "vendored")     # nested: the root wins, as before

    sup, entry = _pass_over(workspace, tmp_path)

    assert entry["preCureHead"] == head
    assert "preCureRepoHeads" not in entry
    assert set(entry) == {"approach", "preCureHead", "findings", "kind",
                          "recordedAt"}
    assert sup._workspace_repo_heads() == {".": head}


def test_a_workspace_with_no_checkout_records_no_per_repository_heads(
        tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()

    sup, entry = _pass_over(workspace, tmp_path)

    assert entry["preCureHead"] is None
    assert "preCureRepoHeads" not in entry
    assert sup._workspace_repo_heads() == {}


def test_a_041_shaped_run_dir_loads_and_resumes_without_error(tmp_path):
    """0.41 wrote one sha under `preCureHead` and nothing else per pass; a
    supervisor built over such a run dir reads it, renders its confirmation
    section and takes a further pass that appends beside it."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    root = tmp_path / "run"
    first = _supervisor(root, workspace=workspace)
    first._approach = 1
    atomic_write_json(first.run.tasks_file, {"version": 1, "tasks": []})
    atomic_write_json(first.run.root / "cure-lineage.json", {"passes": [{
        "approach": 1, "preCureHead": "0123abc", "kind": "granted",
        "findings": {"cure-01-01": {"clause": "requirement C.1",
                                    "curedWhen": "the rule holds"}},
        "recordedAt": "2026-01-01T00:00:00Z"}]})

    resumed = _supervisor(root, workspace=workspace)
    resumed._approach = 1
    assert read_cure_lineage(resumed.run.root)["passes"][0][
        "preCureHead"] == "0123abc"
    assert resumed._confirmation_source(1)["preCureHead"] == "0123abc"
    assert resumed._confirmation_review_context()

    findings.write_findings_json(
        resumed.run.findings_json_file,
        [_finding("requirement C.2", "e", "c", regression=True)])
    assert resumed._take_cure_pass(1)
    passes = read_cure_lineage(resumed.run.root)["passes"]
    assert len(passes) == 2 and "preCureRepoHeads" not in passes[0]


# ---------------------------------------------------------------------------
# PRD v0.42 A.3 part 2: one range per repository, on both renderers.
# ---------------------------------------------------------------------------

_PHASE_PLAN = {"version": 1, "tasks": [], "phases": [
    {"id": "p1", "title": "First", "reviewFocus": "focus", "gate": "reviewing",
     "rounds": 0, "startHead": None, "records": []}]}


def _commit_more(path: Path, name: str) -> str:
    (path / name).write_text(name)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", name)
    return _git(path, "rev-parse", "HEAD")


def _range_sections(tmp_path: Path, workspace: Path, *, pre_head=None,
                    pre_repo_heads=None):
    """`(supervisor, confirmation range section, phase range section)` for
    a record carrying the given pre-cure / phase-start heads, each cut out
    of the prompt text between `### Diff range` and the next heading."""
    sup = _supervisor(tmp_path / "run", workspace=workspace)
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, _PHASE_PLAN)
    entry = {"approach": 1, "preCureHead": pre_head, "kind": "granted",
             "findings": {"cure-01-01": {"clause": "requirement A.3",
                                         "curedWhen": "a range per repo"}},
             "recordedAt": "2026-01-01T00:00:00Z"}
    if pre_repo_heads is not None:
        entry["preCureRepoHeads"] = pre_repo_heads
    atomic_write_json(sup.run.root / "cure-lineage.json", {"passes": [entry]})
    confirmation = sup._confirmation_review_context()
    sup._phase_review_scope = {"planPhase": "p1", "round": 1,
                               "startHead": pre_head}
    if pre_repo_heads is not None:
        sup._phase_review_scope["startRepoHeads"] = pre_repo_heads
    phase = sup._phase_review_context()
    sup._phase_review_scope = None
    return sup, confirmation, phase


def _range_of(text: str) -> str:
    return text.split("### Diff range\n\n", 1)[1].split("###", 1)[0].strip()


def _unknown_events(sup):
    from ralphd.engine.state import read_events
    return [e for e in read_events(sup.run.root)
            if e.get("type") == "diff_range.unknown"]


def test_two_checkouts_render_a_real_range_for_each_on_both_renderers(
        tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    pre = {"api": _checkout(workspace / "api"),
           "web": _checkout(workspace / "web")}
    cur = {"api": _commit_more(workspace / "api", "a.txt"),
           "web": _commit_more(workspace / "web", "b.txt")}

    sup, confirmation, phase = _range_sections(
        tmp_path, workspace, pre_repo_heads=pre)

    for text in (confirmation, phase):
        assert _range_of(text).splitlines() == [
            f"`api: {pre['api']}..{cur['api']}`",
            f"`web: {pre['web']}..{cur['web']}`"]
        assert "None" not in _range_of(text)
    assert _unknown_events(sup) == []


def test_a_partial_record_keeps_the_valid_range_and_renders_unknown(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    api_pre = _checkout(workspace / "api")
    web_pre = _checkout(workspace / "web")
    api_cur = _commit_more(workspace / "api", "a.txt")
    web_cur = _commit_more(workspace / "web", "b.txt")

    # (a) one checkout is missing its pre-cure head
    sup, confirmation, phase = _range_sections(
        tmp_path / "a", workspace,
        pre_repo_heads={"api": api_pre, "web": None})
    for text in (confirmation, phase):
        lines = _range_of(text).splitlines()
        assert lines[0] == f"`api: {api_pre}..{api_cur}`"
        assert lines[1] == f"`web: unknown..{web_cur}`"
        assert "None" not in text.split("### Diff range", 1)[1]
    assert _unknown_events(sup) == []

    # (b) one checkout is missing its current head (no commit to resolve)
    shutil.rmtree(workspace / "web")
    (workspace / "web").mkdir()
    _git(workspace / "web", "init", "-q")
    sup, confirmation, phase = _range_sections(
        tmp_path / "b", workspace,
        pre_repo_heads={"api": api_pre, "web": web_pre})
    for text in (confirmation, phase):
        lines = _range_of(text).splitlines()
        assert lines[0] == f"`api: {api_pre}..{api_cur}`"
        assert lines[1] == f"`web: {web_pre}..unknown`"
        assert "None" not in text.split("### Diff range", 1)[1]


def test_a_single_checkout_renders_byte_for_byte_as_it_did(tmp_path):
    workspace = tmp_path / "ws"
    pre = _checkout(workspace)
    cur = _commit_more(workspace, "more.txt")

    _sup, confirmation, phase = _range_sections(
        tmp_path, workspace, pre_head=pre)

    # the literals the two renderers wrote before per-repository ranges
    assert f"\n### Diff range\n\n`{pre}..{cur}`\n\n" in confirmation
    assert (f"### Diff range\n\n`{pre}..{cur}`\n\n### Rules\n\n"
            in phase)


def test_no_checkout_warns_and_says_the_range_is_unknown(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()

    sup, confirmation, phase = _range_sections(tmp_path, workspace)

    for text in (confirmation, phase):
        assert "range is unknown" in _range_of(text)
        assert "None" not in text.split("### Diff range", 1)[1].split(
            "### Rules", 1)[0]
        assert "None..None" not in text
    events = _unknown_events(sup)
    assert events and all(e["workspace"] == str(workspace) for e in events)
    assert events[0]["level"] == "warning"


def test_a_041_record_over_a_two_checkout_workspace_renders_no_none(tmp_path):
    """0.41 wrote only the singular `preCureHead` (null here: the root is not
    a checkout): each repository still shows its current head, the pre-cure
    endpoint as unknown."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _checkout(workspace / "api")
    _checkout(workspace / "web")

    sup, confirmation, phase = _range_sections(
        tmp_path, workspace, pre_head=None)

    heads = sup._workspace_repo_heads()
    for text in (confirmation, phase):
        assert _range_of(text).splitlines()[:2] == [
            f"`api: unknown..{heads['api']}`",
            f"`web: unknown..{heads['web']}`"]
        assert "None" not in text.split("### Diff range", 1)[1].split(
            "### Rules", 1)[0]
    assert _unknown_events(sup) == []


def test_a_phase_start_records_per_repository_heads_once(tmp_path):
    from ralphd.engine.state import record_phase_start_head
    data = {"phases": [{"id": "p1", "startHead": None},
                       {"id": "p2", "startHead": "abc"}]}

    assert record_phase_start_head(data, "p1", None, {"api": "1", "web": None})
    assert data["phases"][0]["startHead"] is None
    assert data["phases"][0]["startRepoHeads"] == {"api": "1", "web": None}
    assert not record_phase_start_head(data, "p1", "2", {"api": "2"})
    assert data["phases"][0]["startRepoHeads"] == {"api": "1", "web": None}
    # a single-checkout phase start records exactly as before
    assert not record_phase_start_head(data, "p2", "def")
    assert "startRepoHeads" not in data["phases"][1]
