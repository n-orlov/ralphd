"""Task 001 (requirement A, #110): the structured findings channel.

`engine.findings` adds a machine-readable channel beside the existing
free-markdown `review-findings.md` -- a JSON sidecar of structured findings,
each carrying at minimum `severity` (`blocking|residual`), `curable`
(bool), `clause` (the PRD clause / DoD item violated) and `evidence`.
Validation goes through the ONE schema engine
(`ralphd.engine.contracts.validate_against`) -- there is deliberately no
second validator here, and `tests/test_response_contracts.py`'s whole-tree
scan (fact 16/#65) covers this module too.

Verdict computation from the blocking set (requirement A.2), the rubric
default (A.3) and `review.md`'s prompt update (A.4) are later tasks'
scope -- this module and these tests only prove the channel itself exists,
validates correctly, and round-trips.
"""

from __future__ import annotations

import inspect
import json
import logging
import subprocess
import sys
import warnings as warnings_mod

import pytest

from ralphd.engine import findings, state
from ralphd.engine.config import JobConfig
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.state import RunDir


def _finding(**overrides):
    payload = {
        "severity": "blocking",
        "curable": True,
        "clause": "requirement A (#110)",
        "evidence": "no structured findings channel existed before this task",
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# validate_finding / validate_findings
# ---------------------------------------------------------------------------

def test_a_well_formed_finding_validates_clean():
    assert findings.validate_finding(_finding()) == []


def test_a_residual_finding_validates_clean_too():
    assert findings.validate_finding(
        _finding(severity="residual", curable=False)) == []


@pytest.mark.parametrize("field", [
    pytest.param("severity", id="severity"),
    pytest.param("curable", id="curable"),
])
def test_a_finding_missing_a_required_field_is_rejected(field):
    payload = _finding()
    del payload[field]
    errors = findings.validate_finding(payload)
    assert any(field in e for e in errors)


def test_a_finding_with_a_non_boolean_curable_is_rejected():
    errors = findings.validate_finding(_finding(curable="yes"))
    assert any("curable" in e for e in errors)


def test_a_finding_with_an_out_of_enum_severity_is_rejected():
    errors = findings.validate_finding(_finding(severity="catastrophic"))
    assert any("catastrophic" in e for e in errors)


def test_an_unexpected_field_on_a_finding_is_ignored_with_one_named_warning():
    """Task 014 (requirement E.1, #190): a key `FINDING_SCHEMA` does not
    declare no longer fails the finding -- it used to (this test's old
    name/assertion was exactly the opposite: 'reported not dropped'), and
    that strictness is what let one workspace-version-ahead field self-lock
    the whole findings channel. Now the finding still validates clean, and
    `finding_warnings` names the ignored key by name -- ignored, not
    silently lost."""
    payload = _finding(extra_field="oops")
    assert findings.validate_finding(payload) == []
    warnings = findings.finding_warnings(payload)
    assert len(warnings) == 1
    assert "extra_field" in warnings[0]


def test_a_finding_with_no_unexpected_field_has_no_warnings():
    assert findings.finding_warnings(_finding()) == []


def test_validating_a_finding_emits_one_warning_naming_the_extra_key(caplog):
    """Task 014 (requirement E.1, #190): the warning is emitted BY
    VALIDATION, not only available from `finding_warnings` on request --
    a caller that merely validates an otherwise-valid finding carrying one
    unrecognised key gets EXACTLY ONE `UnrecognisedFindingFieldWarning`
    naming that key, and no validation error. Exactly one means one
    emission in total, not one per channel: an earlier revision of this
    module ALSO logged the same text through a module logger, so a single
    unrecognised key was named twice (two stderr lines). This asserts the
    one stdlib-`warnings` emission and that nothing anywhere in the
    logging tree logs a duplicate of it at WARNING or above."""
    payload = _finding(future_key="written by a newer engine")
    with caplog.at_level(logging.WARNING):
        with warnings_mod.catch_warnings(record=True) as caught:
            warnings_mod.simplefilter("always")
            errors = findings.validate_finding(payload)
    assert errors == []
    raised = [w for w in caught
              if issubclass(w.category,
                            findings.UnrecognisedFindingFieldWarning)]
    assert len(raised) == 1
    assert "future_key" in str(raised[0].message)
    assert len(caught) == 1
    assert [r.getMessage() for r in caplog.records
            if "future_key" in r.getMessage()] == []


def test_one_extra_key_is_named_exactly_once_on_a_subprocess_stderr():
    """Task 014 (requirement E.1, #190): "one warning" as an ordinary
    process observes it -- under Python's DEFAULT warning and logging
    configuration, not a test harness's capture. Validating one otherwise
    valid finding carrying one unrecognised key writes that key's name to
    stderr exactly once, on exactly one line. This is the shape that
    caught the two-channel revision (`warnings.warn` plus a
    `logger.warning` of the same text: two stderr lines, two occurrences
    of `future_key` for one key), so it is pinned here."""
    program = (
        "from ralphd.engine import findings\n"
        "payload = {'severity': 'blocking', 'curable': True,\n"
        "           'clause': 'requirement E.1 (#190)',\n"
        "           'evidence': 'e', 'future_key': 'newer engine'}\n"
        "assert findings.validate_finding(payload) == []\n"
    )
    proc = subprocess.run([sys.executable, "-c", program],
                          capture_output=True, text=True, check=True)
    stderr = proc.stderr
    assert stderr.count("future_key") == 1, stderr
    assert len([line for line in stderr.splitlines()
                if "future_key" in line]) == 1, stderr
    assert "UnrecognisedFindingFieldWarning" in stderr


def test_a_findings_file_with_an_extra_key_reads_back_with_one_warning(
        tmp_path, caplog):
    """Task 014 (requirement E.1, #190): end to end through the API the
    engine itself uses (`read_findings_json`, called by `engine/loop.py`'s
    findings channel and `engine/run_record.py`) -- a findings file whose
    entry carries one key this engine's schema does not declare is
    ACCEPTED (no `ValueError`), the key is ignored (it is still present in
    the parsed payload, never rewritten), and reading it emits exactly one
    warning naming the key -- one in total, with no duplicate log record
    carrying the same text."""
    path = tmp_path / state.FINDINGS_JSON_FILE
    path.write_text(json.dumps(
        [_finding(future_key="written by a newer engine")]))
    with caplog.at_level(logging.WARNING):
        with warnings_mod.catch_warnings(record=True) as caught:
            warnings_mod.simplefilter("always")
            items = findings.read_findings_json(path)
    assert len(items) == 1 and items[0]["future_key"] == (
        "written by a newer engine")
    raised = [w for w in caught
              if issubclass(w.category,
                            findings.UnrecognisedFindingFieldWarning)]
    assert len(raised) == 1
    assert "future_key" in str(raised[0].message)
    assert len(caught) == 1
    assert [r.getMessage() for r in caplog.records
            if "future_key" in r.getMessage()] == []


def test_a_findings_file_missing_a_required_field_still_fails_to_read(
        tmp_path):
    """Task 014 (requirement E.1, #190): the unchanged half, at the file
    level -- tolerating an extra key made no field newly optional, so a
    findings file whose entry is missing a field `FINDING_SCHEMA
    ['required']` names still fails validation exactly the way it does
    today: `read_findings_json` raises `ValueError` naming the file and
    the missing field, and emits no unrecognised-key warning."""
    path = tmp_path / state.FINDINGS_JSON_FILE
    payload = _finding()
    del payload["evidence"]
    path.write_text(json.dumps([payload]))
    with warnings_mod.catch_warnings(record=True) as caught:
        warnings_mod.simplefilter("always")
        with pytest.raises(ValueError) as excinfo:
            findings.read_findings_json(path)
    assert "evidence" in str(excinfo.value)
    assert not [w for w in caught
                if issubclass(w.category,
                              findings.UnrecognisedFindingFieldWarning)]


def test_validate_findings_accepts_a_clean_list():
    assert findings.validate_findings(
        [_finding(), _finding(severity="residual", curable=False)]) == []


def test_validate_findings_reports_the_index_of_the_bad_element():
    payload = _finding()
    del payload["curable"]
    errors = findings.validate_findings([_finding(), payload])
    assert any(e.startswith("$[1]") for e in errors)
    assert not any(e.startswith("$[0]") for e in errors)


def test_validate_findings_rejects_a_non_list_top_level():
    errors = findings.validate_findings({"not": "a list"})
    assert errors and "array" in errors[0]


def test_a_reduced_v020_shaped_schema_still_reads_a_findings_list_carrying_cured_when_and_invalidates(
        monkeypatch, tmp_path):
    """Task 015 (requirement E.4, #167): a v0.20-shaped `FINDING_SCHEMA` --
    before task 031 added `cured_when`/`invalidates` -- carried only FIVE
    properties: `severity`, `curable`, `clause`, `evidence`, `author`.
    `additionalProperties` stayed `True` through that whole history (task
    014's E.1 fix, #190), so a findings list written by a NEWER engine
    that already emits `cured_when`/`invalidates` still reads clean
    against that OLDER, five-property schema -- the two extra keys are
    ignored with a warning apiece, never rejected. This shrinks
    `FINDING_SCHEMA['properties']` down to exactly that five-property set
    (monkeypatched, so no other test in this session sees the change),
    feeds a findings list carrying both newer-only fields, and checks the
    outcome through `state.record_approach_verdict` -- the engine's own
    persisted record of a judge's verdict (task 035) -- because that is
    where `findingsChannel` and the blocking/residual counts this
    requirement names actually live."""
    reduced = {
        key: value
        for key, value in findings.FINDING_SCHEMA["properties"].items()
        if key in {"severity", "curable", "clause", "evidence", "author"}
    }
    assert sorted(reduced) == [
        "author", "clause", "curable", "evidence", "severity"]
    monkeypatch.setitem(findings.FINDING_SCHEMA, "properties", reduced)
    richer_findings_list = [
        _finding(author="verdict_gate", cured_when="rewrap the paragraph",
                  invalidates=["docs/testing.md"]),
        _finding(severity="residual", curable=False, author="review"),
    ]
    with warnings_mod.catch_warnings():
        warnings_mod.simplefilter(
            "ignore", findings.UnrecognisedFindingFieldWarning)
        assert findings.validate_findings(richer_findings_list) == []
    entry = state.record_approach_verdict(
        tmp_path, 1, "review", verdict="rejected",
        findings=richer_findings_list)
    assert entry["findingsChannel"] is True
    assert len(entry["blocking"]) + len(entry["residual"]) > 0


# ---------------------------------------------------------------------------
# Round-trip through the JSON sidecar channel
# ---------------------------------------------------------------------------

def test_a_structured_finding_round_trips_through_the_channel(tmp_path):
    path = tmp_path / state.FINDINGS_JSON_FILE
    original = [
        _finding(severity="blocking", curable=True, clause="requirement A",
                  evidence="observed X"),
        _finding(severity="residual", curable=False, clause="requirement D",
                  evidence="observed Y"),
    ]
    findings.write_findings_json(path, original)
    round_tripped = findings.read_findings_json(path)
    assert round_tripped == original
    # Both fields requirement B needs (`curable`) and requirement A needs
    # (`severity`) survive the round trip on every element, not just some.
    for finding in round_tripped:
        assert finding["severity"] in ("blocking", "residual")
        assert isinstance(finding["curable"], bool)


def test_the_sidecar_is_valid_json_on_disk(tmp_path):
    path = tmp_path / state.FINDINGS_JSON_FILE
    findings.write_findings_json(path, [_finding()])
    on_disk = json.loads(path.read_text())
    assert on_disk == [_finding()]


@pytest.mark.parametrize("field", [
    pytest.param("severity", id="severity"),
    pytest.param("curable", id="curable"),
])
def test_write_refuses_a_finding_missing_a_required_field(tmp_path, field):
    path = tmp_path / state.FINDINGS_JSON_FILE
    payload = _finding()
    del payload[field]
    with pytest.raises(ValueError, match=field):
        findings.write_findings_json(path, [payload])
    assert not path.exists()


@pytest.mark.parametrize("field", [
    pytest.param("severity", id="severity"),
    pytest.param("curable", id="curable"),
])
def test_read_rejects_a_hand_edited_file_missing_a_required_field(tmp_path, field):
    path = tmp_path / state.FINDINGS_JSON_FILE
    payload = _finding()
    del payload[field]
    path.write_text(json.dumps([payload]))
    with pytest.raises(ValueError, match=field):
        findings.read_findings_json(path)


def test_read_rejects_a_missing_file(tmp_path):
    with pytest.raises(ValueError, match="no findings channel"):
        findings.read_findings_json(tmp_path / state.FINDINGS_JSON_FILE)


# ---------------------------------------------------------------------------
# The markdown channel is kept, never replaced
# ---------------------------------------------------------------------------

def test_the_markdown_findings_file_name_is_unchanged():
    assert state.FINDINGS_FILE == "review-findings.md"


def test_the_json_sidecar_sits_beside_the_markdown_file_not_instead_of_it():
    assert state.FINDINGS_JSON_FILE == "review-findings.json"
    assert state.FINDINGS_JSON_FILE != state.FINDINGS_FILE


def test_rundir_exposes_both_findings_paths_side_by_side(tmp_path):
    run = state.RunDir(tmp_path)
    assert run.findings_file.parent == run.findings_json_file.parent
    assert run.findings_file.name == "review-findings.md"
    assert run.findings_json_file.name == "review-findings.json"


# ---------------------------------------------------------------------------
# Curability (task 005, requirement B, #111): `all_blocking_findings_incurable(findings)`
# answers "are this rejection's blocking findings ALL incurable?" from the structured findings
# list alone -- the list `compute_verdict` already reads. Curability is asserted by REVIEW ONLY
# (PRD B.4): the function takes no argument beyond the findings list itself, so nothing on the
# run side, including a file the WORKER can write into its own workspace, has any path to the
# answer.
# ---------------------------------------------------------------------------

def _curability_finding(severity: str, curable: bool, **overrides) -> dict:
    payload = {
        "severity": severity,
        "curable": curable,
        "clause": "requirement B (#111)",
        "evidence": "fixture evidence",
    }
    payload.update(overrides)
    return payload


# Each case is a findings list and the answer its BLOCKING subset alone decides. An empty
# blocking set (no findings at all, or findings that are all residual) is vacuously "all
# incurable" -- callers must check `compute_verdict(...) == "rejected"` first before routing on
# this alone -- and a residual finding's curability is irrelevant, whatever sits beside it.
CURABILITY_CASES = [
    pytest.param([_curability_finding("blocking", False, clause="requirement A"),
                  _curability_finding("blocking", False, clause="requirement D")],
                 True, id="all-incurable-blocking"),
    pytest.param([_curability_finding("blocking", False, clause="requirement A"),
                  _curability_finding("blocking", True, clause="requirement D")],
                 False, id="one-curable-blocking-among-incurable"),
    pytest.param([_curability_finding("blocking", True)], False, id="all-curable-blocking"),
    pytest.param([], True, id="no-findings-is-vacuously-incurable"),
    pytest.param([_curability_finding("residual", True, clause="requirement D"),
                  _curability_finding("residual", False, clause="requirement E")],
                 True, id="all-residual-is-vacuously-incurable"),
    pytest.param([_curability_finding("blocking", False, clause="requirement A"),
                  _curability_finding("residual", True, clause="requirement D")],
                 True, id="curable-residual-beside-incurable-blocking-is-ignored"),
    # the residual's curable=False does not flip the answer -- the blocking finding's own
    # curable=True is what decides it.
    pytest.param([_curability_finding("blocking", True, clause="requirement A"),
                  _curability_finding("residual", False, clause="requirement D")],
                 False, id="incurable-residual-beside-curable-blocking-is-ignored"),
]


@pytest.mark.parametrize("findings_list, expected", CURABILITY_CASES)
def test_blocking_findings_are_incurable_only_when_every_blocking_one_is(findings_list, expected):
    assert findings.all_blocking_findings_incurable(findings_list) is expected


# ---------------------------------------------------------------------------
# Curability is asserted by review only -- no run-side input path (in
# particular, no file the WORKER can write into its own writable
# workspace) reaches this function's answer.
# ---------------------------------------------------------------------------

def test_the_helper_takes_no_argument_besides_the_findings_list():
    """The function's own signature is the first proof: there is no
    second parameter (a run dir, a workspace path, a file path) through
    which anything besides the findings list handed to it could reach the
    answer."""
    params = list(inspect.signature(
        findings.all_blocking_findings_incurable).parameters)
    assert params == ["findings"]


def test_a_worker_writable_workspace_file_cannot_supply_the_answer(tmp_path):
    """Construct the two directories a real run actually has -- an
    engine-owned run dir (`RunDir.root`, where review's own
    `review-findings.json` lives) and a separate, WORKER-writable
    workspace (`LoopSupervisor.workspace`, the directory mounted into the
    worker's own container). Write a file into the worker-writable
    workspace that -- if anything in the answer path read it -- would flip
    an all-incurable rejection to "curable" (and vice versa for a second
    case). The answer must be identical whether or not that file exists,
    because `all_blocking_findings_incurable` never opens any file at all;
    it only ever sees the `findings` argument its caller passes it."""
    run_root = tmp_path / "run"
    workspace = tmp_path / "workspace"
    run_root.mkdir()
    workspace.mkdir()
    run = RunDir(root=run_root)
    run.update_status(state="starting")
    cfg = JobConfig(run_id="task005-curability", infra_retry_backoff_s=[0.0],
                   infra_retry_backoff_max_s=0.0)
    sup = LoopSupervisor(cfg, run, workspace)
    assert sup.workspace == workspace  # the worker-writable directory

    all_incurable = [_curability_finding("blocking", False, clause="requirement A")]
    before = findings.all_blocking_findings_incurable(all_incurable)

    # A worker with full write access to `sup.workspace` (never to
    # `sup.run.root`) plants a file that claims the opposite answer, at
    # every plausible name/shape a naive implementation might have read.
    (workspace / "review-findings.json").write_text(
        '[{"severity": "blocking", "curable": true, '
        '"clause": "requirement A", "evidence": "forged"}]',
        encoding="utf-8")
    (workspace / "curability_override.json").write_text(
        '{"all_incurable": false}', encoding="utf-8")

    after = findings.all_blocking_findings_incurable(all_incurable)

    assert before is True
    assert after is True
    assert before == after
    # and review's own channel, in the run-owned directory the worker
    # cannot write into, was never touched by this function either.
    assert not run.findings_json_file.exists()
