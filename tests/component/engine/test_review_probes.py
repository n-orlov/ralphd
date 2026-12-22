"""PRD v0.43 A.2 (probe directory and cure description): every review dispatch
gets a fresh, never-reused attempt id and its probe directory
`<artifacts>/review-probes/<attempt>/`; review copies the probe that proves
finding `n` into `<dir>/<n>/`, `n` being the finding's 1-based position in
the findings list it wrote. The engine keeps the accepted attempt and each
finding's original position through filtering, phase records and input
parks, and a cure built from finding `n` lists that directory's regular
files under `### Reviewer probes` (a replacement inheriting them).

Driven with fake hats and a real `LoopSupervisor`; nothing sleeps."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from pathlib import Path

import pytest

from ralphd.engine import findings, loop as engine_loop, petitions, state
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import atomic_write_json
from tests.component.judges.test_phase_gate_cure import (
    _seeded_sup, _two_findings)
from tests.conftest import supervisor_factory
from tests.event_wait import wait_for_event_async

_supervisor = supervisor_factory(
    run_id="review-probes", cfg_defaults=False, status={"state": "running"},
    prd="# fixture PRD\n\nDo the thing.\n", max_approaches=3,
    operator_input_needed_pause=False)

HEADING = "### Reviewer probes"


def _bounded(coro, timeout: float = 30.0):
    return asyncio.run(asyncio.wait_for(coro, timeout))


def _result(text: str) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = text
    r.duration_s = 5.0
    r.usage = {"input": 10, "output": 5, "totalTokens": 15}
    return r


def _crashed() -> IterationResult:
    r = IterationResult(exit_code=None)
    r.interrupted = True
    r.duration_s = 5.0
    r.final_text = "partial output before the engine cut this attempt short"
    r.usage = {"input": 3, "output": 1, "totalTokens": 4}
    return r


def _finding(severity: str, clause: str, curable: bool = True) -> dict:
    out = {"severity": severity, "curable": curable, "clause": clause,
           "evidence": f"{clause} fails"}
    if severity == "blocking" and curable:
        out["cured_when"] = f"{clause} holds"
    return out


_NO_DIRECTORY = Path("/nonexistent-probe-directory-the-prompt-did-not-render")


def _probe_dir(prompt: str) -> Path:
    """The probe directory the review prompt renders. A prompt that renders
    none yields an unwritable stand-in: an assertion raised inside a fake hat
    would be retried as an infrastructure fault, so the miss shows up as the
    tests' own assertions instead."""
    found = re.findall(r"Probe directory for this review: `([^`]+)/`", prompt)
    return Path(found[0]) if len(found) == 1 else _NO_DIRECTORY


def _drop(directory: Path, position: int, name: str, text: str = "x") -> Path:
    path = directory / str(position) / name
    if directory == _NO_DIRECTORY:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _review_run(tmp_path, items, probes, *, attempts=None):
    """A supervisor whose review rejects with `items`, first copying
    `probes` -- `{position: [file name, ...]}` -- into its prompt's probe
    directory. `attempts` collects the directories it was given."""
    sup = _supervisor(tmp_path / "run")
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})

    async def review(prompt, transcript, **kw):
        directory = _probe_dir(prompt)
        if attempts is not None:
            attempts.append(directory)
        for position, names in probes.items():
            for name in names:
                _drop(directory, position, name)
        findings.write_findings_json(sup.run.findings_json_file, items)
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))

    sup.runner.run = review  # type: ignore[method-assign]
    return sup


def _cures(sup) -> list[dict]:
    return [t for t in sup.run.read_tasks()["tasks"]
            if t.get("origin") == "review-cure"]


def _listed(task: dict) -> list[str]:
    """The paths a cure's description lists under the probes heading."""
    description = task.get("description") or ""
    if HEADING not in description:
        return []
    block = description.split(HEADING, 1)[1]
    return [line[2:] for line in block.splitlines() if line.startswith("- ")]


# -- the probe directory -------------------------------------------------------

def test_a_review_dispatch_renders_its_own_probe_directory(tmp_path):
    attempts: list[Path] = []
    sup = _review_run(tmp_path, [_finding("blocking", "rule A")], {},
                      attempts=attempts)
    prompts: list[str] = []
    real = sup.runner.run

    async def spy(prompt, transcript, **kw):
        prompts.append(prompt)
        return await real(prompt, transcript, **kw)

    sup.runner.run = spy  # type: ignore[method-assign]
    _bounded(sup._step_review())
    (directory,) = attempts
    assert directory != _NO_DIRECTORY
    assert directory.parent == sup.run.artifacts_dir / "review-probes"
    assert str(directory) in prompts[0]
    assert "1-based position" in prompts[0]
    assert directory.is_dir()
    # a dispatch's attempt is not the iteration number
    assert directory.name not in {str(n) for n in range(0, 1000)}


def test_a_crashed_review_and_the_next_in_the_same_slot_get_different_directories(
        tmp_path):
    """The crashed attempt's files are ignored: its directory is not the
    accepted one, so the cure lists only the accepted attempt's probe."""
    sup = _supervisor(tmp_path / "run")
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})
    attempts: list[Path] = []
    item = _finding("blocking", "rule A")

    async def review(prompt, transcript, **kw):
        directory = _probe_dir(prompt)
        attempts.append(directory)
        findings.write_findings_json(sup.run.findings_json_file, [item])
        if len(attempts) == 1:
            _drop(directory, 1, "crashed_probe.py")
            return _crashed()
        _drop(directory, 1, "accepted_probe.py")
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._step_review())
    first, second = attempts
    assert first != second and first.name != second.name
    latest = sup.run.artifacts_dir / "review-probes" / "latest"
    assert latest.read_text().strip() == second.name
    (cure,) = _cures(sup)
    assert _listed(cure) == [str(second / "1" / "accepted_probe.py")]
    assert "crashed_probe" not in json.dumps(cure)


class _EngineKilled(SystemExit):
    """The engine process going down mid-review: a `SystemExit` is the one
    shape the iteration's containment boundary lets unwind uncontained, so
    the slot's `meta.json` never gets its `endedAt` -- the unfinished slot a
    restarted engine reuses."""


def test_a_restart_over_an_unfinished_review_slot_reuses_it_with_a_fresh_directory(
        tmp_path):
    """The first engine dies inside its review after copying a probe and
    writing a findings sidecar; iteration 0001 is left unfinished. A fresh
    supervisor over the same run directory reuses slot 0001 (the dead
    attempt archived to `attempts/01/`), renders a probe directory of its
    own, and the cure lists only the accepted attempt's probe."""
    root = tmp_path / "run"
    item = _finding("blocking", "rule A")
    attempts: list[Path] = []

    dead = _supervisor(root)
    dead._approach = 1
    atomic_write_json(dead.run.tasks_file, {"version": 1, "tasks": []})

    async def dying_review(prompt, transcript, **kw):
        directory = _probe_dir(prompt)
        attempts.append(directory)
        _drop(directory, 1, "crashed_probe.py")
        findings.write_findings_json(dead.run.findings_json_file, [item])
        raise _EngineKilled()

    dead.runner.run = dying_review  # type: ignore[method-assign]
    try:
        _bounded(dead._step_review())
    except _EngineKilled:
        pass
    else:  # pragma: no cover - the fake hat always raises
        raise AssertionError("the dying review returned")
    slot = dead.run.iteration_dir(1)
    assert "endedAt" not in json.loads((slot / "meta.json").read_text())
    assert dead.run.max_iteration_number() == 0
    assert _cures(dead) == []

    # restart: a fresh supervisor over the same run directory
    fresh = _supervisor(root)
    fresh._approach = 1
    assert fresh.iterations_used == 0

    async def review(prompt, transcript, **kw):
        directory = _probe_dir(prompt)
        attempts.append(directory)
        _drop(directory, 1, "accepted_probe.py")
        findings.write_findings_json(fresh.run.findings_json_file, [item])
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))

    fresh.runner.run = review  # type: ignore[method-assign]
    _bounded(fresh._step_review())

    first, second = attempts
    assert _NO_DIRECTORY not in attempts
    # the slot is reused: the live 0001 holds the resumed attempt's prompt,
    # and the dead attempt's prompt is archived beside it
    assert fresh.run.max_iteration_number() == 1
    assert not (fresh.run.iteration_dir(2) / "prompt.md").exists()
    assert str(second) in (slot / "prompt.md").read_text()
    archived = slot / "attempts" / "01"
    assert "endedAt" not in json.loads((archived / "meta.json").read_text())
    assert str(first) in (archived / "prompt.md").read_text()
    assert str(second) not in (archived / "prompt.md").read_text()
    # ...but the probe directories are distinct, both still on disk
    assert first != second and first.name != second.name
    assert (first / "1" / "crashed_probe.py").is_file()
    latest = fresh.run.artifacts_dir / "review-probes" / "latest"
    assert latest.read_text().strip() == second.name
    # ...and the cure lists the accepted attempt's probe alone
    (cure,) = _cures(fresh)
    assert _listed(cure) == [str(second / "1" / "accepted_probe.py")]
    assert cure["reviewProbes"] == _listed(cure)
    assert "crashed_probe" not in json.dumps(cure)


def _infra_refused() -> IterationResult:
    """An infrastructure fault the engine retries inside the same iteration
    (`_run_iteration_with_infra_retry`): refused connection, no tokens."""
    r = IterationResult(exit_code=0)
    r.error_message = "connect ECONNREFUSED 127.0.0.1:4000"
    r.duration_s = 0.2
    r.usage = {"input": 0, "output": 0, "totalTokens": 0, "costUSD": 0}
    return r


def test_an_infra_retried_review_gets_a_fresh_directory_and_only_the_accepted_probes(
        tmp_path):
    """The first runner start of the dispatch writes a probe and fails on a
    refused connection; the engine retries the same iteration with the same
    prompt context. The retry renders a directory of its own, and the cure
    lists only the accepted attempt's probe."""
    sup = _supervisor(tmp_path / "run")
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})
    attempts: list[Path] = []
    item = _finding("blocking", "rule A")

    async def review(prompt, transcript, **kw):
        directory = _probe_dir(prompt)
        attempts.append(directory)
        if len(attempts) == 1:
            _drop(directory, 1, "crashed_probe.py")
            return _infra_refused()
        findings.write_findings_json(sup.run.findings_json_file, [item])
        _drop(directory, 1, "accepted_probe.py")
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._step_review())
    first, second = attempts
    assert _NO_DIRECTORY not in attempts
    assert first.name != second.name
    latest = sup.run.artifacts_dir / "review-probes" / "latest"
    assert latest.read_text().strip() == second.name
    (cure,) = _cures(sup)
    assert _listed(cure) == [str(second / "1" / "accepted_probe.py")]
    assert "crashed_probe" not in json.dumps(cure)


def test_a_mid_plan_review_renders_a_probe_directory_and_its_cure_lists_the_probes(
        tmp_path):
    """An unphased plan's mid-plan review opens cures from its blocking
    findings, so its dispatch gets a probe directory too, and the cure lists
    the probes of its own finding."""
    sup = _supervisor(tmp_path / "run", mid_plan_review=True, vigilant=True)
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": [
        {"id": "1", "title": "A", "status": "validated", "successCriteria": "a"},
        {"id": "2", "title": "B", "status": "validated", "successCriteria": "b"},
        {"id": "3", "title": "C", "status": "awaiting-validation",
         "successCriteria": "c"}]})
    attempts: list[Path] = []
    items = [_finding("residual", "rule R", curable=False),
             _finding("blocking", "rule B")]

    async def review(prompt, transcript, **kw):
        assert "SCOPED review episode" in prompt
        directory = _probe_dir(prompt)
        attempts.append(directory)
        _drop(directory, 1, "residual_probe.py")
        _drop(directory, 2, "b_probe.py")
        findings.write_findings_json(sup.run.findings_json_file, items)
        return _result(json.dumps({"verdict": "adjudicated"}))

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._maybe_run_mid_plan_review_episode())
    (directory,) = attempts
    assert directory != _NO_DIRECTORY
    assert directory.parent == sup.run.artifacts_dir / "review-probes"
    (cure,) = _cures(sup)
    assert _listed(cure) == [str(directory / "2" / "b_probe.py")]
    assert cure["reviewProbes"] == _listed(cure)


# -- the cure description ------------------------------------------------------

def test_a_cure_built_from_the_blocker_lists_the_blockers_probes_only(tmp_path):
    """A residual finding before the blocking one: the blocker is finding 2
    of the list, so its probes are `<dir>/2/`, never `<dir>/1/`."""
    attempts: list[Path] = []
    items = [_finding("residual", "rule R", curable=False),
             _finding("blocking", "rule B")]
    sup = _review_run(tmp_path, items,
                      {1: ["residual_probe.py"], 2: ["b_probe.py", "b_fix.json"]},
                      attempts=attempts)
    _bounded(sup._step_review())
    (cure,) = _cures(sup)
    base = attempts[0]
    assert _listed(cure) == sorted([str(base / "2" / "b_fix.json"),
                                    str(base / "2" / "b_probe.py")])
    assert "residual_probe" not in json.dumps(cure)
    assert cure["reviewProbes"] == _listed(cure)


def test_a_waived_finding_before_the_blocker_does_not_shift_the_probes(tmp_path):
    attempts: list[Path] = []
    items = [_finding("blocking", "rule W"), _finding("blocking", "rule B")]
    sup = _review_run(tmp_path, items,
                      {1: ["waived_probe.py"], 2: ["b_probe.py"]},
                      attempts=attempts)
    state.write_waiver(sup.run.root, clause="rule W", finding="rule W fails",
                       judge="review")
    _bounded(sup._step_review())
    (cure,) = _cures(sup)
    assert cure["title"] == "rule B"
    assert _listed(cure) == [str(attempts[0] / "2" / "b_probe.py")]
    assert "waived_probe" not in json.dumps(cure)


def test_each_cure_of_a_pass_lists_its_own_findings_probes(tmp_path):
    attempts: list[Path] = []
    items = [_finding("blocking", "rule A"), _finding("blocking", "rule B")]
    sup = _review_run(tmp_path, items, {1: ["a.py"], 2: ["b.py"]},
                      attempts=attempts)
    _bounded(sup._step_review())
    a, b = _cures(sup)
    assert _listed(a) == [str(attempts[0] / "1" / "a.py")]
    assert _listed(b) == [str(attempts[0] / "2" / "b.py")]


def test_an_empty_or_missing_probe_directory_leaves_the_cure_with_no_section(
        tmp_path):
    attempts: list[Path] = []
    items = [_finding("blocking", "rule A"), _finding("blocking", "rule B")]
    sup = _review_run(tmp_path, items, {}, attempts=attempts)

    real = sup.runner.run

    async def one_empty_directory(prompt, transcript, **kw):
        out = await real(prompt, transcript, **kw)
        if _probe_dir(prompt) != _NO_DIRECTORY:
            (_probe_dir(prompt) / "1").mkdir(parents=True, exist_ok=True)
        return out

    sup.runner.run = one_empty_directory  # type: ignore[method-assign]
    _bounded(sup._step_review())
    for cure in _cures(sup):
        assert HEADING not in (cure.get("description") or "")
        assert "reviewProbes" not in cure


def test_only_regular_files_are_listed(tmp_path):
    attempts: list[Path] = []
    sup = _review_run(tmp_path, [_finding("blocking", "rule A")],
                      {1: ["real.py"]}, attempts=attempts)
    real = sup.runner.run

    async def with_extras(prompt, transcript, **kw):
        out = await real(prompt, transcript, **kw)
        directory = _probe_dir(prompt) / "1"
        if directory.parent == _NO_DIRECTORY:
            return out
        (directory / "nested").mkdir()
        (directory / "nested" / "deep.py").write_text("y")
        (directory / "link.py").symlink_to(directory / "real.py")
        (directory / "empty_dir").mkdir()
        return out

    sup.runner.run = with_extras  # type: ignore[method-assign]
    _bounded(sup._step_review())
    (cure,) = _cures(sup)
    base = attempts[0] / "1"
    assert _listed(cure) == [str(base / "nested" / "deep.py"),
                             str(base / "real.py")]


# -- a replacement inherits the probes -----------------------------------------

def test_a_replacement_of_a_cure_inherits_its_probes(tmp_path):
    attempts: list[Path] = []
    sup = _review_run(tmp_path, [_finding("blocking", "rule A")],
                      {1: ["a.py"]}, attempts=attempts)
    _bounded(sup._step_review())
    (cure,) = _cures(sup)
    probe = str(attempts[0] / "1" / "a.py")
    assert _listed(cure) == [probe]

    replacement = {"id": "sub-1", "title": "redo", "supersedes": [cure["id"]],
                   "successCriteria": "the redo is done",
                   "description": "do it again"}
    sup._carry_cure_criteria(replacement)
    assert replacement["reviewProbes"] == [probe]
    assert _listed(replacement) == [probe]
    assert replacement["description"].startswith("do it again")
    # idempotent: carrying again adds nothing, and a second hop inherits too
    sup._carry_cure_criteria(replacement)
    assert _listed(replacement) == [probe]
    data = sup.run.read_tasks()
    data["tasks"].append(replacement)
    sup.run.write_tasks(data)
    second = {"id": "sub-2", "title": "again", "supersedes": ["sub-1"],
              "successCriteria": "done"}
    sup._carry_cure_criteria(second)
    assert _listed(second) == [probe]


def test_a_replacement_of_a_task_with_no_probes_gains_none(tmp_path):
    sup = _supervisor(tmp_path / "run")
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": [
        {"id": "t1", "title": "t", "status": "failed",
         "successCriteria": "c"}]})
    replacement = {"id": "sub", "title": "r", "supersedes": ["t1"],
                   "successCriteria": "c2", "description": "d"}
    sup._carry_cure_criteria(replacement)
    assert replacement["description"] == "d"
    assert "reviewProbes" not in replacement


# -- a phase review parked for input and resumed across a restart ---------------

def test_a_parked_phase_review_keeps_its_probe_association_across_a_restart(
        tmp_path):
    attempts: list[Path] = []
    items = [_finding("residual", "requirement R", curable=False),
             _finding("blocking", "requirement A"),
             _finding("blocking", "requirement B")]

    def review(sup, prompt=""):
        directory = _probe_dir(prompt)
        attempts.append(directory)
        _drop(directory, 1, "residual_probe.py")
        _drop(directory, 2, "a_probe.py")
        _drop(directory, 3, "b_probe.py")
        findings.write_findings_json(sup.run.findings_json_file, items)
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))

    (tmp_path / "run").mkdir(parents=True, exist_ok=True)
    (tmp_path / "run" / "prd.md").write_text("# PRD\n")
    sup = _seeded_sup(tmp_path, {"review": [review]},
                      operator_input_needed_pause=True, cure_pass_ceiling=0)
    assert asyncio.run(sup._run_phase_review("one")) == (
        "advance", "paused", "phase_gate_operator_input_needed")
    # the phase record carries the attempt that produced its verdict
    (record_path,) = [p for p in state.phase_entry(
        sup.run.read_tasks(), "one")["records"] if p.endswith("-review.json")]
    record = json.loads((sup.run.root / record_path).read_text())
    assert record["probeAttempt"] == attempts[0].name
    # a second review attempt (a different run of the same hat) must not
    # change what the parked phase's cure reads
    (sup.run.artifacts_dir / "review-probes" / "latest").write_text(
        "someotherattempt\n")

    # restart: a fresh supervisor over the same run directory
    from tests.component.judges.test_phase_gate_cure import _supervisor as mk
    fresh = mk(tmp_path, {}, operator_input_needed_pause=True,
               cure_pass_ceiling=0)
    fresh._approach = 1
    fresh.answer(cure_rounds=1)
    outcome = asyncio.run(fresh._step_paused())
    assert outcome == ("advance", "worker", "paused_resumed_phase_gate")
    a, b = [t for t in fresh.run.read_tasks()["tasks"]
            if t.get("origin") == "review-cure"]
    assert (a["title"], b["title"]) == ("requirement A", "requirement B")
    assert _listed(a) == [str(attempts[0] / "2" / "a_probe.py")]
    assert _listed(b) == [str(attempts[0] / "3" / "b_probe.py")]
    assert "residual_probe" not in json.dumps([a, b])


def test_a_phase_peer_gate_cure_has_no_probes(tmp_path):
    """The peer gate writes its own findings list; its positions mean nothing
    in the review's probe directory, so its cures carry no section."""
    from tests.component.judges.test_phase_gate_cure import (
        _rejecting, _verified)
    sup = _seeded_sup(
        tmp_path, {"review": [_verified],
                   "verdict_gate": [lambda s, p="": _rejecting(
                       s, _two_findings(), gate=True)]},
        peer_verdict_gate=True)
    asyncio.run(sup._run_phase_review("one"))
    cures = [t for t in sup.run.read_tasks()["tasks"]
             if t.get("origin") == "review-cure"]
    assert len(cures) == 2
    assert all(HEADING not in (t.get("description") or "") for t in cures)


def test_the_findings_schema_is_unchanged_by_probe_positions():
    assert "reviewProbes" not in findings.FINDING_SCHEMA["properties"]
    assert not any("probe" in key.lower()
                   for key in findings.FINDING_SCHEMA["properties"])


# -- a petition-only adjudication dispatch (A.2.1) -------------------------------

def _adjudicating_run(tmp_path, *obligations):
    """A supervisor whose plan names one task per obligation, each with an
    open worker petition, plus the review replies the fake hat has seen."""
    from tests.conftest import make_supervisor
    sup = make_supervisor(
        tmp_path, run_id="review-probes-adjudication", cfg_defaults=False,
        run_root="run", workspace="workspace", status={"state": "running"},
        prd="# fixture PRD\n\nDo the thing.\n", max_approaches=3,
        iterations=10, vigilant=True, dead_end_resolutions=0,
        infra_retry_backoff_s=[0.0], infra_retry_backoff_max_s=0.0,
        infra_outage_budget_s=1000.0)
    sup._approach = 1
    (sup.workspace).mkdir(parents=True, exist_ok=True)
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": [
        {"id": str(i), "title": f"thing {i}", "status": "petitioned",
         "successCriteria": f"thing {i} is done", "origin": "planner",
         "dependsOn": [], "tier": "normal"}
        for i, _ in enumerate(obligations, 1)]})
    for obligation in obligations:
        assert petitions.file_worker_petition(
            sup.workspace, obligation, "environmental",
            "measured in the sandbox", run=sup.run) == []
    return sup


def _confirming(obligation: str) -> IterationResult:
    return _result(json.dumps({
        "verdict": "adjudicated",
        "petition_adjudications": [
            {"obligation": obligation, "adjudication": "CONFIRMED"}]}))


def test_a_midrun_adjudication_dispatch_gets_its_own_probe_directory(tmp_path):
    obligation = "Task 1: thing 1"
    sup = _adjudicating_run(tmp_path, obligation)
    prompts: list[str] = []

    async def review(prompt, transcript, **kw):
        prompts.append(prompt)
        return _confirming(obligation)

    sup.runner.run = review  # type: ignore[method-assign]
    assert _bounded(sup._maybe_run_midrun_adjudication_episode()) is True
    (prompt,) = prompts
    assert "Mid-run petition adjudication episode" in prompt
    directory = _probe_dir(prompt)
    assert directory != _NO_DIRECTORY
    assert directory.parent == sup.run.artifacts_dir / "review-probes"
    assert directory.is_dir()
    assert str(directory) in prompt
    assert "1-based position" in prompt
    # the reply stays petition-only: the ruling was applied, no cure inserted
    assert _cures(sup) == []
    assert "1" in {t["id"] for t in sup.run.read_tasks()["tasks"]}


def test_an_infra_retried_adjudication_gets_a_fresh_directory_per_start(
        tmp_path):
    obligation = "Task 1: thing 1"
    sup = _adjudicating_run(tmp_path, obligation)
    directories: list[Path] = []

    async def review(prompt, transcript, **kw):
        directories.append(_probe_dir(prompt))
        return _infra_refused() if len(directories) == 1 else _confirming(
            obligation)

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._maybe_run_midrun_adjudication_episode())
    first, second = directories
    assert _NO_DIRECTORY not in directories
    assert first.name != second.name
    assert first.is_dir() and second.is_dir()


def test_each_adjudication_episode_gets_a_new_directory(tmp_path):
    first_ob, second_ob = "Task 1: thing 1", "Task 2: thing 2"
    sup = _adjudicating_run(tmp_path, first_ob, second_ob)
    seen: list[tuple[Path, str]] = []

    async def review(prompt, transcript, **kw):
        directory = _probe_dir(prompt)
        # the episode is scoped to every open petition: confirm the first
        # one now and the other on the next episode, so a second dispatch
        # is made
        target = first_ob if not seen else second_ob
        seen.append((directory, target))
        return _confirming(target)

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._maybe_run_midrun_adjudication_episode())
    sup._petition_adjudication_seen = set()
    _bounded(sup._maybe_run_midrun_adjudication_episode())
    (a, _), (b, _) = seen
    assert _NO_DIRECTORY not in (a, b)
    assert a.name != b.name


def test_an_adjudication_attempt_does_not_disturb_the_accepted_review_attempt(
        tmp_path):
    """A finding-producing review is accepted with its probe at position 2;
    a petition-only adjudication that runs before the cure is taken drops a
    file at the same positions of ITS directory. The cure still lists only
    the accepted attempt's probe at the finding's original position."""
    obligation = "Task 1: thing 1"
    sup = _adjudicating_run(tmp_path, obligation)
    items = [_finding("residual", "rule R", curable=False),
             _finding("blocking", "rule B")]
    accepted: list[Path] = []

    async def review(prompt, transcript, **kw):
        directory = _probe_dir(prompt)
        if "Mid-run petition adjudication episode" in prompt:
            _drop(directory, 1, "petition_probe.py")
            _drop(directory, 2, "petition_probe.py")
            return _confirming(obligation)
        accepted.append(directory)
        _drop(directory, 2, "b_probe.py")
        findings.write_findings_json(sup.run.findings_json_file, items)
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._run_one_review_dispatch())
    (accepted_dir,) = accepted
    latest = sup.run.artifacts_dir / "review-probes" / "latest"
    assert latest.read_text().strip() == accepted_dir.name

    _bounded(sup._maybe_run_midrun_adjudication_episode())
    probe_dirs = sorted(p.name for p in
                        (sup.run.artifacts_dir / "review-probes").iterdir()
                        if p.is_dir())
    assert len(probe_dirs) == 2 and accepted_dir.name in probe_dirs
    assert latest.read_text().strip() == accepted_dir.name
    assert sup._accepted_review_probe_attempt() == accepted_dir.name

    sup._take_cure_pass(1)
    (cure,) = _cures(sup)
    assert _listed(cure) == [str(accepted_dir / "2" / "b_probe.py")]
    assert "petition_probe" not in json.dumps(cure)


def _refuting_with_substance(obligation: str) -> IterationResult:
    return _result(json.dumps({
        "verdict": "adjudicated",
        "petition_adjudications": [
            {"obligation": obligation, "adjudication": "REFUTED",
             "remedy": ("rerun the check with the fixture reset. Cured when: "
                        "the check passes with the fixture reset"),
             "remedy_type": "substance"}]}))


def test_a_substance_remedy_from_an_adjudication_is_a_remedy_cure_without_probes(
        tmp_path):
    """A petition-only reply supplies no finding probes: a REFUTED
    `substance` remedy still inserts its remedy cure, but files the
    adjudication dropped into its own directory never reach it, and the
    accepted attempt of the earlier finding-producing review stays `latest`
    with its finding-derived cure still citing its original position."""
    obligation = "Task 1: thing 1"
    sup = _adjudicating_run(tmp_path, obligation)
    items = [_finding("residual", "rule R", curable=False),
             _finding("residual", "rule S", curable=False),
             _finding("blocking", "rule B")]
    accepted: list[Path] = []
    adjudicated: list[Path] = []

    async def review(prompt, transcript, **kw):
        directory = _probe_dir(prompt)
        if "Mid-run petition adjudication episode" in prompt:
            adjudicated.append(directory)
            for position in (1, 2, 3):
                _drop(directory, position, "petition_probe.py")
            return _refuting_with_substance(obligation)
        accepted.append(directory)
        _drop(directory, 3, "b_probe.py")
        findings.write_findings_json(sup.run.findings_json_file, items)
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._run_one_review_dispatch())
    (accepted_dir,) = accepted
    _bounded(sup._maybe_run_midrun_adjudication_episode())
    (adjudication_dir,) = adjudicated
    assert adjudication_dir != _NO_DIRECTORY
    assert adjudication_dir.parent == accepted_dir.parent
    assert adjudication_dir.name != accepted_dir.name
    latest = sup.run.artifacts_dir / "review-probes" / "latest"
    assert latest.read_text().strip() == accepted_dir.name

    (remedy,) = [t for t in _cures(sup) if t.get("remedyFor")]
    assert remedy["remedyFor"] == obligation
    assert "reviewProbes" not in remedy
    assert _listed(remedy) == []

    sup._take_cure_pass(1)
    (cure,) = [t for t in _cures(sup) if not t.get("remedyFor")]
    assert _listed(cure) == [str(accepted_dir / "3" / "b_probe.py")]
    assert "petition_probe" not in json.dumps(sup.run.read_tasks())


def test_an_adjudication_with_no_earlier_review_leaves_no_accepted_attempt(
        tmp_path):
    """With no finding-producing review yet, an adjudication's directory is
    created but never recorded as the accepted attempt."""
    obligation = "Task 1: thing 1"
    sup = _adjudicating_run(tmp_path, obligation)
    directories: list[Path] = []

    async def review(prompt, transcript, **kw):
        directories.append(_probe_dir(prompt))
        _drop(directories[-1], 1, "petition_probe.py")
        return _confirming(obligation)

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._maybe_run_midrun_adjudication_episode())
    (directory,) = directories
    assert directory.is_dir()
    assert not (sup.run.artifacts_dir / "review-probes" / "latest").exists()
    assert sup._accepted_review_probe_attempt() is None


# -- contract re-asks (A.2.1): a re-ask of a review reply is a dispatch too ---

REASK = "did not satisfy its required response contract"


def test_an_adjudication_contract_retry_gets_a_fresh_directory_in_its_prompt(
        tmp_path):
    """The adjudication's first reply is not JSON, so the review contract
    ladder re-asks the review model. The re-ask is a review-hat dispatch:
    its prompt renders a fresh probe directory of its own and the 1-based
    position rule, and as a petition-only reply it leaves the accepted
    attempt and the finding's original position alone."""
    obligation = "Task 1: thing 1"
    sup = _adjudicating_run(tmp_path, obligation)
    items = [_finding("residual", "rule R", curable=False),
             _finding("residual", "rule S", curable=False),
             _finding("residual", "rule T", curable=False),
             _finding("blocking", "rule B")]
    accepted: list[Path] = []
    adjudication: list[Path] = []
    retries: list[tuple[str, str]] = []

    async def review(prompt, transcript, **kw):
        if REASK in prompt:
            retries.append((prompt, str(transcript)))
            _drop(_probe_dir(prompt), 4, "retry_probe.py")
            return _confirming(obligation)
        directory = _probe_dir(prompt)
        if "Mid-run petition adjudication episode" in prompt:
            adjudication.append(directory)
            return _result("I confirm the petition, in prose only")
        accepted.append(directory)
        _drop(directory, 4, "b_probe.py")
        findings.write_findings_json(sup.run.findings_json_file, items)
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._run_one_review_dispatch())
    (accepted_dir,) = accepted
    _bounded(sup._maybe_run_midrun_adjudication_episode())
    (adjudication_dir,) = adjudication
    (retry_prompt, transcript), = retries
    assert transcript.endswith("contract/0001.jsonl")
    retry_dir = _probe_dir(retry_prompt)
    assert retry_dir != _NO_DIRECTORY
    assert retry_dir.parent == sup.run.artifacts_dir / "review-probes"
    assert retry_dir.is_dir()
    assert retry_dir.name not in (accepted_dir.name, adjudication_dir.name)
    assert "1-based position" in retry_prompt
    # the retry's ruling was applied: the petition is confirmed
    assert petitions.open_unconfirmed_petitions(
        sup.workspace, sup.run, contract_text=sup._contract_text(),
        tasks=sup.run.read_tasks()["tasks"]) == []
    latest = sup.run.artifacts_dir / "review-probes" / "latest"
    assert latest.read_text().strip() == accepted_dir.name
    sup._take_cure_pass(1)
    (cure,) = _cures(sup)
    assert _listed(cure) == [str(accepted_dir / "4" / "b_probe.py")]
    assert "retry_probe" not in json.dumps(sup.run.read_tasks())


def test_each_adjudication_contract_retry_gets_its_own_directory(tmp_path):
    """Two malformed adjudication replies in a row: each re-ask renders a
    directory no earlier start of the episode used."""
    obligation = "Task 1: thing 1"
    sup = _adjudicating_run(tmp_path, obligation)
    seen: list[Path] = []

    async def review(prompt, transcript, **kw):
        seen.append(_probe_dir(prompt))
        if len(seen) < 3:
            return _result("still prose, no payload")
        return _confirming(obligation)

    sup.runner.run = review  # type: ignore[method-assign]
    assert sup.cfg.contract_retry_max >= 2
    _bounded(sup._maybe_run_midrun_adjudication_episode())
    assert len(seen) == 3 and _NO_DIRECTORY not in seen
    assert len({d.name for d in seen}) == 3
    assert all(d.is_dir() for d in seen)
    assert not (sup.run.artifacts_dir / "review-probes" / "latest").exists()


def test_a_final_review_contract_retry_gets_a_fresh_directory_seeded_with_its_probes(
        tmp_path):
    """A final review claims `verified` beside a blocking finding, so the
    ladder re-asks it. The re-ask's prompt renders a fresh directory that
    starts as a copy of the first reply's probes; the repaired reply is the
    one the engine acts on, so its attempt becomes the accepted one and the
    cure lists the finding's probe from there, at its original position."""
    sup = _supervisor(tmp_path / "run")
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})
    items = [_finding("residual", "rule R", curable=False),
             _finding("blocking", "rule B")]
    first: list[Path] = []
    retries: list[str] = []

    async def review(prompt, transcript, **kw):
        if REASK in prompt:
            retries.append(prompt)
            return _result(json.dumps({"verdict": "rejected", "reason": "no"}))
        directory = _probe_dir(prompt)
        first.append(directory)
        _drop(directory, 2, "b_probe.py", text="probe body")
        findings.write_findings_json(sup.run.findings_json_file, items)
        return _result(json.dumps({"verdict": "verified"}))

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._step_review())
    (original,) = first
    (retry_prompt,) = retries
    retry_dir = _probe_dir(retry_prompt)
    assert retry_dir != _NO_DIRECTORY and retry_dir.name != original.name
    assert "1-based position" in retry_prompt
    assert (retry_dir / "2" / "b_probe.py").read_text() == "probe body"
    latest = sup.run.artifacts_dir / "review-probes" / "latest"
    assert latest.read_text().strip() == retry_dir.name
    (cure,) = _cures(sup)
    assert _listed(cure) == [str(retry_dir / "2" / "b_probe.py")]


def test_an_exhausted_review_ladder_keeps_the_original_attempt_accepted(
        tmp_path):
    """Every re-ask still fails, so the engine acts on the first reply: each
    re-ask had its own directory, and the accepted attempt is the first
    reply's."""
    sup = _supervisor(tmp_path / "run")
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})
    first: list[Path] = []
    retry_dirs: list[Path] = []

    async def review(prompt, transcript, **kw):
        if REASK in prompt:
            retry_dirs.append(_probe_dir(prompt))
            return _result("no payload again")
        first.append(_probe_dir(prompt))
        _drop(first[-1], 1, "a_probe.py")
        findings.write_findings_json(sup.run.findings_json_file,
                                     [_finding("blocking", "rule A")])
        return _result("no payload")

    sup.runner.run = review  # type: ignore[method-assign]

    async def one_pass():
        return await sup._review_contract_ladder(
            await sup._run_one_review_dispatch())

    result = _bounded(one_pass())
    assert result.final_text == "no payload"
    (original,) = first
    assert retry_dirs and _NO_DIRECTORY not in retry_dirs
    assert original.name not in {d.name for d in retry_dirs}
    assert len({d.name for d in retry_dirs}) == len(retry_dirs)
    latest = sup.run.artifacts_dir / "review-probes" / "latest"
    assert latest.read_text().strip() == original.name


def test_a_fenced_payload_repair_dispatches_nothing_and_adds_no_directory(
        tmp_path):
    """A reply whose valid payload sits in a fenced block is repaired by the
    engine from its own text, without a model call: no re-ask is dispatched,
    so no probe directory is added and the first attempt stays accepted."""
    sup = _supervisor(tmp_path / "run")
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})
    calls: list[str] = []
    payload = json.dumps({"verdict": "rejected", "reason": "no"})

    async def review(prompt, transcript, **kw):
        calls.append(prompt)
        _drop(_probe_dir(prompt), 1, "a_probe.py")
        findings.write_findings_json(sup.run.findings_json_file,
                                     [_finding("blocking", "rule A")])
        return _result(f"Here it is:\n```json\n{payload}\n```\nthat was all")

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._run_review_iteration(1))
    (prompt,) = calls
    base = sup.run.artifacts_dir / "review-probes"
    assert [p.name for p in base.iterdir() if p.is_dir()] == [
        _probe_dir(prompt).name]
    assert (base / "latest").read_text().strip() == _probe_dir(prompt).name


# -- evidence isolation (A.2.1): petition-only replies and discarded re-asks --

PETITION_ONLY_LINE = "This reply is petition-only"


def _accepted_review(sup, items, probes, accepted):
    """The review step of a fake hat that writes `items` and drops
    `probes` -- `{position: name}` -- into its own probe directory."""
    def step(prompt):
        directory = _probe_dir(prompt)
        accepted.append(directory)
        for position, name in probes.items():
            _drop(directory, position, name)
        findings.write_findings_json(sup.run.findings_json_file, items)
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))
    return step


def _reordering_adjudication(sup, obligation, *, on_reask: bool, rewritten):
    """An adjudication that rewrites the shared findings sidecar to
    `rewritten` -- in its first call (`on_reask` False) or in the contract
    re-ask after a prose first reply (`on_reask` True) -- and moves the probe
    of its own directory as a re-ask is told a corrected list may."""
    prompts: list[str] = []

    def step(prompt):
        prompts.append(prompt)
        directory = _probe_dir(prompt)
        if REASK in prompt or not on_reask:
            findings.write_findings_json(sup.run.findings_json_file, rewritten)
            _drop(directory, 1, "moved_petition_probe.py")
            return _confirming(obligation)
        return _result("I confirm the petition, in prose only")
    return step, prompts


def _petition_isolation_run(tmp_path, *, on_reask: bool, rewritten):
    obligation = "Task 1: thing 1"
    sup = _adjudicating_run(tmp_path, obligation)
    items = [_finding("residual", "rule R", curable=False),
             _finding("blocking", "rule B")]
    accepted: list[Path] = []
    review_step = _accepted_review(sup, items, {2: "accepted_probe.py"},
                                   accepted)
    adjudication_step, adjudication_prompts = _reordering_adjudication(
        sup, obligation, on_reask=on_reask, rewritten=rewritten)

    async def review(prompt, transcript, **kw):
        if REASK in prompt or "Mid-run petition adjudication episode" in prompt:
            return adjudication_step(prompt)
        return review_step(prompt)

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._run_one_review_dispatch())
    sidecar_before = sup.run.findings_json_file.read_text()
    _bounded(sup._maybe_run_midrun_adjudication_episode())
    return sup, accepted, adjudication_prompts, sidecar_before


def _assert_accepted_review_still_cured(sup, accepted, sidecar_before):
    (accepted_dir,) = accepted
    assert sup.run.findings_json_file.read_text() == sidecar_before
    assert sup._accepted_review_probe_attempt() == accepted_dir.name
    assert not (sup.run.artifacts_dir / "review-channel-hold").exists()
    sup._take_cure_pass(1)
    (cure,) = [t for t in _cures(sup) if not t.get("remedyFor")]
    assert cure["title"] == "rule B"
    assert cure["reviewProbes"] == [str(accepted_dir / "2" / "accepted_probe.py")]
    assert _listed(cure) == [str(accepted_dir / "2" / "accepted_probe.py")]
    assert "petition_probe" not in json.dumps(sup.run.read_tasks())


def test_a_petition_reask_cannot_move_the_accepted_review_findings(tmp_path):
    """The review accepted with its blocker at position 2; the adjudication's
    contract re-ask rewrites the shared sidecar with the blocker at position
    1. When the episode ends the accepted review's findings file is back, so
    the cure is still built from the blocker at position 2 with its probe.
    The re-ask's prompt keeps its own directory and the 1-based rule and is
    told it is petition-only, not to move probes for a corrected list."""
    sup, accepted, prompts, before = _petition_isolation_run(
        tmp_path, on_reask=True, rewritten=[_finding("blocking", "rule B")])
    first, reask = prompts
    assert REASK in reask and REASK not in first
    for prompt in (first, reask):
        assert _probe_dir(prompt) != _NO_DIRECTORY
        assert "1-based position" in prompt
        assert PETITION_ONLY_LINE in prompt
    assert "move its probe" not in reask
    assert _probe_dir(reask).name != _probe_dir(first).name
    _assert_accepted_review_still_cured(sup, accepted, before)


def test_an_initial_petition_reply_cannot_move_the_accepted_review_findings(
        tmp_path):
    sup, accepted, prompts, before = _petition_isolation_run(
        tmp_path, on_reask=False, rewritten=[_finding("blocking", "rule B")])
    (prompt,) = prompts
    assert PETITION_ONLY_LINE in prompt and "1-based position" in prompt
    _assert_accepted_review_still_cured(sup, accepted, before)


def test_a_petition_reply_cannot_add_a_finding_a_later_cure_is_built_from(
        tmp_path):
    """Which accepted findings a cure reads is fixed too: a petition-only
    reply that writes an extra blocking finding (and a probe at its position)
    inserts no cure for it once the episode is over."""
    sup, accepted, _prompts, before = _petition_isolation_run(
        tmp_path, on_reask=False,
        rewritten=[_finding("blocking", "rule X"),
                   _finding("residual", "rule R", curable=False),
                   _finding("blocking", "rule B")])
    _assert_accepted_review_still_cured(sup, accepted, before)
    assert "rule X" not in json.dumps(sup.run.read_tasks())


def test_a_petition_reply_with_no_accepted_review_leaves_no_findings_behind(
        tmp_path):
    """With no accepted review's findings file yet, what the adjudication
    wrote is removed when the episode ends, so no later reader takes it for
    a review's findings."""
    obligation = "Task 1: thing 1"
    sup = _adjudicating_run(tmp_path, obligation)
    seen: list[bool] = []

    async def review(prompt, transcript, **kw):
        findings.write_findings_json(sup.run.findings_json_file,
                                     [_finding("blocking", "rule X")])
        sup.run.findings_file.write_text("# rule X\n")
        seen.append(PETITION_ONLY_LINE in prompt)
        return _confirming(obligation)

    sup.runner.run = review  # type: ignore[method-assign]
    assert not sup.run.findings_json_file.exists()
    _bounded(sup._maybe_run_midrun_adjudication_episode())
    assert seen == [True]
    # the ruling the reply carried was still applied
    assert petitions.open_unconfirmed_petitions(
        sup.workspace, sup.run, contract_text=sup._contract_text(),
        tasks=sup.run.read_tasks()["tasks"]) == []
    assert not sup.run.findings_json_file.exists()
    assert not sup.run.findings_file.exists()
    assert sup._review_findings() is None


class _StopAtResume(Exception):
    pass


def test_a_hold_a_killed_adjudication_left_is_released_before_the_run_resumes(
        tmp_path, monkeypatch):
    """A process killed mid-episode leaves the hold on disk and the sidecar
    as the adjudication wrote it. The next engine episode puts the accepted
    review's findings back before it resumes anything."""
    obligation = "Task 1: thing 1"
    sup = _adjudicating_run(tmp_path, obligation)
    items = [_finding("residual", "rule R", curable=False),
             _finding("blocking", "rule B")]
    accepted: list[Path] = []
    step = _accepted_review(sup, items, {2: "accepted_probe.py"}, accepted)

    async def review(prompt, transcript, **kw):
        return step(prompt)

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._run_one_review_dispatch())
    before = sup.run.findings_json_file.read_text()
    # what a killed episode leaves: the hold, and its own rewrite
    sup._hold_review_channel()
    findings.write_findings_json(sup.run.findings_json_file,
                                 [_finding("blocking", "rule B")])
    assert sup.run.findings_json_file.read_text() != before

    from tests.conftest import make_supervisor
    fresh = make_supervisor(
        tmp_path, run_id="review-probes-adjudication", cfg_defaults=False,
        run_root="run", workspace="workspace", status={"state": "running"},
        max_approaches=3, iterations=10)
    seen: list[str] = []

    def resume_point():
        seen.append(fresh.run.findings_json_file.read_text())
        raise _StopAtResume

    monkeypatch.setattr(fresh, "_resume_point", resume_point)
    try:
        _bounded(fresh._run_job_core())
    except _StopAtResume:
        pass
    assert seen == [before]
    assert not (fresh.run.artifacts_dir / "review-channel-hold").exists()
    fresh._approach = 1
    fresh._take_cure_pass(1)
    (cure,) = _cures(fresh)
    assert cure["title"] == "rule B"
    assert _listed(cure) == [str(accepted[0] / "2" / "accepted_probe.py")]


def _two_reask_final_review(tmp_path, first_reask, channel=None,
                            prompts=None):
    """A final review claims `verified` beside its blocker at position 2, so
    the ladder re-asks: re-ask 1 runs `first_reask(directory)` (and
    `channel(sup)`, when given) and answers prose (discarded), re-ask 2
    answers a valid rejection (accepted) without writing anything.
    `prompts` collects the re-ask prompts."""
    sup = _supervisor(tmp_path / "run")
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})
    items = [_finding("residual", "rule R", curable=False),
             _finding("blocking", "rule B")]
    first: list[Path] = []
    reasks: list[Path] = []

    async def review(prompt, transcript, **kw):
        if REASK in prompt:
            reasks.append(_probe_dir(prompt))
            if prompts is not None:
                prompts.append(prompt)
            if len(reasks) == 1:
                first_reask(reasks[-1])
                if channel is not None:
                    channel(sup)
                return _result("a draft with no payload")
            return _result(json.dumps({"verdict": "rejected", "reason": "no"}))
        first.append(_probe_dir(prompt))
        _drop(first[-1], 2, "accepted_probe.py", text="probe body")
        findings.write_findings_json(sup.run.findings_json_file, items)
        return _result(json.dumps({"verdict": "verified"}))

    sup.runner.run = review  # type: ignore[method-assign]
    assert sup.cfg.contract_retry_max >= 2
    _bounded(sup._step_review())
    return sup, first, reasks


def test_a_discarded_reask_contributes_no_probe_to_the_accepted_cure(tmp_path):
    sup, (original,), reasks = _two_reask_final_review(
        tmp_path, lambda d: _drop(d, 2, "discarded_draft_probe.py"))
    discarded, accepted = reasks
    assert len({original.name, discarded.name, accepted.name}) == 3
    assert sorted(p.name for p in (accepted / "2").iterdir()) == [
        "accepted_probe.py"]
    latest = sup.run.artifacts_dir / "review-probes" / "latest"
    assert latest.read_text().strip() == accepted.name
    (cure,) = _cures(sup)
    assert _listed(cure) == [str(accepted / "2" / "accepted_probe.py")]
    assert "discarded_draft" not in json.dumps(sup.run.read_tasks())


def test_a_discarded_reask_that_removes_a_probe_cannot_take_it_from_the_cure(
        tmp_path):
    """The other direction of the same rule: a discarded re-ask that deletes
    or moves the original's probe changes nothing the accepted re-ask sees."""
    def scramble(directory):
        (directory / "2" / "accepted_probe.py").rename(
            _drop(directory, 1, "placeholder.py").parent / "accepted_probe.py")
        (directory / "1" / "placeholder.py").unlink()

    sup, (original,), (discarded, accepted) = _two_reask_final_review(
        tmp_path, scramble)
    assert not (discarded / "2" / "accepted_probe.py").exists()
    assert (accepted / "2" / "accepted_probe.py").read_text() == "probe body"
    assert not (accepted / "1").exists()
    (cure,) = _cures(sup)
    assert _listed(cure) == [str(accepted / "2" / "accepted_probe.py")]


def test_a_probe_an_accepted_repair_moves_stays_with_its_finding_through_a_park_and_restart(
        tmp_path):
    """A phase review claims `verified` beside its blocker at position 3; the
    accepted re-ask corrects the list (dropping a residual, so the blocker is
    now at 2) and moves its probe to `2/` as told. The phase parks, a fresh
    supervisor resumes it, and the cure lists the moved probe of the
    accepted re-ask's directory."""
    first: list[Path] = []
    reasks: list[Path] = []
    items = [_finding("residual", "requirement R", curable=False),
             _finding("residual", "requirement S", curable=False),
             _finding("blocking", "requirement A")]

    def review(sup, prompt=""):
        directory = _probe_dir(prompt)
        if REASK in prompt:
            reasks.append(directory)
            assert "move its probe" in prompt
            (directory / "3" / "a_probe.py").rename(
                _drop(directory, 2, "placeholder.py").parent / "a_probe.py")
            (directory / "2" / "placeholder.py").unlink()
            findings.write_findings_json(sup.run.findings_json_file,
                                         [items[0], items[2]])
            return _result(json.dumps({"verdict": "rejected", "reason": "no"}))
        first.append(directory)
        _drop(directory, 3, "a_probe.py")
        findings.write_findings_json(sup.run.findings_json_file, items)
        return _result(json.dumps({"verdict": "verified", "reason": "fine"}))

    (tmp_path / "run").mkdir(parents=True, exist_ok=True)
    (tmp_path / "run" / "prd.md").write_text("# PRD\n")
    sup = _seeded_sup(tmp_path, {"review": [review]},
                      operator_input_needed_pause=True, cure_pass_ceiling=0)
    assert asyncio.run(sup._run_phase_review("one")) == (
        "advance", "paused", "phase_gate_operator_input_needed")
    (original,) = first
    (accepted,) = reasks
    assert accepted.name != original.name
    (record_path,) = [p for p in state.phase_entry(
        sup.run.read_tasks(), "one")["records"] if p.endswith("-review.json")]
    record = json.loads((sup.run.root / record_path).read_text())
    assert record["probeAttempt"] == accepted.name

    from tests.component.judges.test_phase_gate_cure import _supervisor as mk
    fresh = mk(tmp_path, {}, operator_input_needed_pause=True,
               cure_pass_ceiling=0)
    fresh._approach = 1
    fresh.answer(cure_rounds=1)
    assert asyncio.run(fresh._step_paused()) == (
        "advance", "worker", "paused_resumed_phase_gate")
    (cure,) = [t for t in fresh.run.read_tasks()["tasks"]
               if t.get("origin") == "review-cure"]
    assert cure["title"] == "requirement A"
    assert _listed(cure) == [str(accepted / "2" / "a_probe.py")]
    assert str(original) not in json.dumps(cure)


def _insert_a_blocker_ahead(sup):
    """A discarded re-ask's corrected list: a new blocker at position 2
    pushes the original blocker to 3."""
    findings.write_findings_json(sup.run.findings_json_file, [
        _finding("residual", "rule R", curable=False),
        _finding("blocking", "rule X"),
        _finding("blocking", "rule B")])


def test_a_discarded_reask_cannot_change_which_findings_the_accepted_cure_reads(
        tmp_path):
    """Review's case: re-ask 1 inserts a blocker at position 2, moves the
    original blocker to 3 (and its probe to `3/`), and is discarded; re-ask
    2 answers a valid rejection without rewriting the findings. The engine
    acts on re-ask 2's reply over the ORIGINAL findings: one cure, for the
    original blocker, with its own probe -- none for the discarded
    blocker."""
    def move_probe(directory):
        (directory / "2" / "accepted_probe.py").rename(
            _drop(directory, 3, "placeholder.py").parent / "accepted_probe.py")
        (directory / "3" / "placeholder.py").unlink()

    prompts: list[str] = []
    sup, (original,), (discarded, accepted) = _two_reask_final_review(
        tmp_path, move_probe, channel=_insert_a_blocker_ahead,
        prompts=prompts)
    assert all("put back as your original reply wrote them" in p
               for p in prompts)
    on_disk = findings.read_findings_json(sup.run.findings_json_file)
    assert [f["clause"] for f in on_disk] == ["rule R", "rule B"]
    (cure,) = _cures(sup)
    assert cure["title"] == "rule B"
    assert _listed(cure) == [str(accepted / "2" / "accepted_probe.py")]
    assert "rule X" not in json.dumps(sup.run.read_tasks())
    assert not (sup.run.artifacts_dir / "review-reask-origin").exists()


def _move_the_probe_to_3(directory):
    (directory / "2" / "accepted_probe.py").rename(
        _drop(directory, 3, "placeholder.py").parent / "accepted_probe.py")
    (directory / "3" / "placeholder.py").unlink()


def _assert_the_original_blocker_cured(sup, accepted):
    on_disk = findings.read_findings_json(sup.run.findings_json_file)
    assert [f["clause"] for f in on_disk] == ["rule R", "rule B"]
    (cure,) = _cures(sup)
    assert cure["title"] == "rule B"
    assert _listed(cure) == [str(accepted / "2" / "accepted_probe.py")]
    assert "rule X" not in json.dumps(sup.run.read_tasks())


# The ordinary re-ask starts from the original reply's findings whatever
# became of the snapshot on disk: each put-back writes the bytes the ladder
# read before any re-ask ran and reads them back, so a snapshot that could
# not be written, or was written over, never passes for a put-back.

def test_a_reask_origin_snapshot_whose_manifest_cannot_be_written_still_seeds_from_the_original(
        tmp_path, monkeypatch):
    """Review's case: only the write of `review-reask-origin/held.json`
    fails. Re-ask 1 inserts a blocker at 2 (moving the original's to 3) and
    is discarded; re-ask 2 answers a valid rejection without rewriting. The
    cure is the original blocker's, with its position-2 probe -- none for
    the discarded blocker."""
    real = os.replace

    def replace(src, dst, *a, **kw):
        if (Path(dst).name == "held.json"
                and Path(dst).parent.name == "review-reask-origin"):
            raise OSError("the snapshot manifest cannot be written")
        return real(src, dst, *a, **kw)

    monkeypatch.setattr(os, "replace", replace)
    sup, _first, (_discarded, accepted) = _two_reask_final_review(
        tmp_path, _move_the_probe_to_3, channel=_insert_a_blocker_ahead)
    _assert_the_original_blocker_cured(sup, accepted)


def test_a_reask_origin_snapshot_whose_copy_cannot_be_written_still_seeds_from_the_original(
        tmp_path, monkeypatch):
    """The same rule, a case review did not list: copying the original's
    `findings.json` into the snapshot fails (so no manifest is written
    either). The accepted re-ask still starts from the original findings."""
    real = shutil.copyfile

    def copyfile(src, dst, *a, **kw):
        if Path(dst).parent.name == "review-reask-origin":
            raise OSError("the snapshot copy cannot be written")
        return real(src, dst, *a, **kw)

    monkeypatch.setattr(shutil, "copyfile", copyfile)
    sup, _first, (_discarded, accepted) = _two_reask_final_review(
        tmp_path, _move_the_probe_to_3, channel=_insert_a_blocker_ahead)
    _assert_the_original_blocker_cured(sup, accepted)


def test_a_reask_origin_snapshot_a_discarded_reask_wrote_over_is_not_put_back(
        tmp_path):
    """The same rule, another case review did not list: the discarded
    re-ask writes its list into the snapshot on disk too. The put-back is
    of the bytes the ladder read from the original reply, so the accepted
    re-ask still starts from -- and the cure still reads -- the original."""
    def over_both(sup):
        _insert_a_blocker_ahead(sup)
        shutil.copyfile(sup.run.findings_json_file,
                        sup.run.artifacts_dir / "review-reask-origin"
                        / "findings.json")

    sup, _first, (_discarded, accepted) = _two_reask_final_review(
        tmp_path, _move_the_probe_to_3, channel=over_both)
    _assert_the_original_blocker_cured(sup, accepted)
    assert not (sup.run.artifacts_dir / "review-reask-origin").exists()


def test_a_snapshot_with_no_manifest_is_not_reported_as_put_back(tmp_path):
    """`_restore_review_channel` restores nothing from a snapshot whose
    manifest was never written, and says so; with no snapshot at all there
    is nothing to put back."""
    sup = _supervisor(tmp_path / "run")
    hold = sup.run.artifacts_dir / sup.REVIEW_REASK_ORIGIN_DIRNAME
    assert sup._restore_review_channel(sup.REVIEW_REASK_ORIGIN_DIRNAME)
    hold.mkdir(parents=True)
    (hold / "findings.json").write_text("[]\n")
    assert not sup._restore_review_channel(sup.REVIEW_REASK_ORIGIN_DIRNAME)
    assert not hold.exists()


def test_a_discarded_reask_that_deletes_the_findings_cannot_empty_the_cure(
        tmp_path):
    """The same rule, the other way: a discarded re-ask that removes both
    findings files takes nothing from the accepted reply, which still cures
    the original blocker with its probe."""
    def delete(sup):
        sup.run.findings_json_file.unlink()
        sup.run.findings_file.unlink(missing_ok=True)

    sup, _first, (_discarded, accepted) = _two_reask_final_review(
        tmp_path, lambda d: None, channel=delete)
    (cure,) = _cures(sup)
    assert cure["title"] == "rule B"
    assert _listed(cure) == [str(accepted / "2" / "accepted_probe.py")]


def test_an_exhausted_ladder_ends_on_the_original_replys_findings(tmp_path):
    """Every re-ask fails and each rewrites both findings files: the engine
    acts on the original reply, so the files it leaves are the original's
    (a file the original did not write is removed), and no snapshot stays
    behind."""
    sup = _supervisor(tmp_path / "run")
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})
    sup.run.findings_file.unlink(missing_ok=True)
    reasks: list[int] = []

    async def review(prompt, transcript, **kw):
        if REASK in prompt:
            reasks.append(1)
            findings.write_findings_json(sup.run.findings_json_file,
                                         [_finding("blocking", "draft")])
            sup.run.findings_file.write_text("# a draft\n")
            return _result("no payload again")
        findings.write_findings_json(sup.run.findings_json_file,
                                     [_finding("blocking", "rule A")])
        return _result("no payload")

    sup.runner.run = review  # type: ignore[method-assign]
    original_text: list[str] = []

    async def one_pass():
        dispatched = await sup._run_one_review_dispatch()
        original_text.append(sup.run.findings_json_file.read_text())
        return await sup._review_contract_ladder(dispatched)

    _bounded(one_pass())
    assert reasks
    assert sup.run.findings_json_file.read_text() == original_text[0]
    assert not sup.run.findings_file.exists()
    assert not (sup.run.artifacts_dir / "review-reask-origin").exists()


def test_a_repaired_ladder_keeps_the_accepted_reasks_own_findings(tmp_path):
    """The accepted re-ask's own rewrite is what the engine acts on: it is
    kept (the snapshot is dropped, not put back)."""
    sup = _supervisor(tmp_path / "run")
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})

    async def review(prompt, transcript, **kw):
        if REASK in prompt:
            findings.write_findings_json(sup.run.findings_json_file, [
                _finding("blocking", "rule C")])
            return _result(json.dumps({"verdict": "rejected", "reason": "no"}))
        findings.write_findings_json(sup.run.findings_json_file, [
            _finding("blocking", "rule A")])
        return _result(json.dumps({"verdict": "verified"}))

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._step_review())
    (cure,) = _cures(sup)
    assert cure["title"] == "rule C"
    assert not (sup.run.artifacts_dir / "review-reask-origin").exists()


def test_a_ladder_killed_mid_reask_is_put_back_before_the_run_resumes(
        tmp_path, monkeypatch):
    """A process killed while a re-ask runs leaves the original's snapshot
    on disk and the findings as the unfinished re-ask wrote them. The next
    engine episode puts the original's findings back before it resumes."""
    sup = _adjudicating_run(tmp_path, "Task 1: thing 1")
    items = [_finding("residual", "rule R", curable=False),
             _finding("blocking", "rule B")]
    accepted: list[Path] = []
    step = _accepted_review(sup, items, {2: "accepted_probe.py"}, accepted)

    async def review(prompt, transcript, **kw):
        return step(prompt)

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._run_one_review_dispatch())
    before = sup.run.findings_json_file.read_text()
    sup._snapshot_review_channel(sup.REVIEW_REASK_ORIGIN_DIRNAME)
    _insert_a_blocker_ahead(sup)

    from tests.conftest import make_supervisor
    fresh = make_supervisor(
        tmp_path, run_id="review-probes-adjudication", cfg_defaults=False,
        run_root="run", workspace="workspace", status={"state": "running"},
        max_approaches=3, iterations=10)
    seen: list[str] = []

    def resume_point():
        seen.append(fresh.run.findings_json_file.read_text())
        raise _StopAtResume

    monkeypatch.setattr(fresh, "_resume_point", resume_point)
    try:
        _bounded(fresh._run_job_core())
    except _StopAtResume:
        pass
    assert seen == [before]
    assert not (fresh.run.artifacts_dir / "review-reask-origin").exists()
    fresh._approach = 1
    fresh._take_cure_pass(1)
    (cure,) = _cures(fresh)
    assert cure["title"] == "rule B"
    assert _listed(cure) == [str(accepted[0] / "2" / "accepted_probe.py")]


# The restore copies the findings files byte for byte: bytes that are not
# UTF-8 in either file neither stop the other being put back nor stop the
# re-ask waiting on the restore.
_NOT_UTF8 = b"# Review findings\n\nraw tool output: \xff\xfe\x80 end\n"


def test_a_petition_reply_over_findings_that_are_not_utf8_is_still_put_back(
        tmp_path):
    """Verify's case: the accepted review left a Markdown report holding
    bytes that are not UTF-8 and a sidecar with a residual at position 1 and
    its blocker at 2. A petition-only first reply replaces the sidecar. When
    the episode ends both files are back byte for byte and the cure is built
    from the blocker at position 2 with its own probe."""
    obligation = "Task 1: thing 1"
    sup = _adjudicating_run(tmp_path, obligation)
    items = [_finding("residual", "rule R", curable=False),
             _finding("blocking", "rule B")]
    accepted: list[Path] = []
    review_step = _accepted_review(sup, items, {2: "accepted_probe.py"},
                                   accepted)
    adjudication_step, _prompts = _reordering_adjudication(
        sup, obligation, on_reask=False,
        rewritten=[_finding("blocking", "petition draft")])

    async def review(prompt, transcript, **kw):
        if REASK in prompt or "Mid-run petition adjudication episode" in prompt:
            return adjudication_step(prompt)
        result = review_step(prompt)
        sup.run.findings_file.write_bytes(_NOT_UTF8)
        return result

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._run_one_review_dispatch())
    sidecar_before = sup.run.findings_json_file.read_text()
    _bounded(sup._maybe_run_midrun_adjudication_episode())
    assert sup.run.findings_file.read_bytes() == _NOT_UTF8
    assert "petition draft" not in sup.run.findings_json_file.read_text()
    _assert_accepted_review_still_cured(sup, accepted, sidecar_before)


def test_a_contract_repair_of_findings_that_are_not_utf8_still_reasks(
        tmp_path):
    """Verify's second case: the original reply's sidecar holds a byte that
    is not UTF-8, so it is an invalid findings channel and the ladder
    re-asks. The restore before the re-ask copies those bytes back without
    decoding them, the re-ask (a second runner start) writes a valid
    sidecar, and its repaired cure carries the re-ask's probe."""
    sup = _supervisor(tmp_path / "run")
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})
    starts: list[Path] = []

    async def review(prompt, transcript, **kw):
        starts.append(_probe_dir(prompt))
        if REASK in prompt:
            _drop(starts[-1], 1, "repaired_probe.py")
            findings.write_findings_json(sup.run.findings_json_file,
                                         [_finding("blocking", "rule A")])
            return _result(json.dumps({"verdict": "rejected", "reason": "no"}))
        sup.run.findings_json_file.write_bytes(b'[{"clause": "\xff"}]\n')
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._step_review())
    assert len(starts) == 2 and starts[0].name != starts[1].name
    (cure,) = _cures(sup)
    assert cure["title"] == "rule A"
    assert _listed(cure) == [str(starts[1] / "1" / "repaired_probe.py")]
    assert not (sup.run.artifacts_dir / "review-reask-origin").exists()


def test_an_exhausted_ladder_puts_back_findings_that_are_not_utf8_byte_for_byte(
        tmp_path):
    """A case of the same rule verify did not list: every re-ask fails and
    rewrites both files; the original wrote a Markdown report that is not
    UTF-8. The ladder ends on the original's bytes in both files."""
    sup = _supervisor(tmp_path / "run")
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})

    async def review(prompt, transcript, **kw):
        if REASK in prompt:
            findings.write_findings_json(sup.run.findings_json_file,
                                         [_finding("blocking", "draft")])
            sup.run.findings_file.write_text("# a draft\n")
            return _result("no payload again")
        findings.write_findings_json(sup.run.findings_json_file,
                                     [_finding("blocking", "rule A")])
        sup.run.findings_file.write_bytes(_NOT_UTF8)
        return _result("no payload")

    sup.runner.run = review  # type: ignore[method-assign]
    original_json: list[bytes] = []

    async def one_pass():
        dispatched = await sup._run_one_review_dispatch()
        original_json.append(sup.run.findings_json_file.read_bytes())
        return await sup._review_contract_ladder(dispatched)

    _bounded(one_pass())
    assert sup.run.findings_json_file.read_bytes() == original_json[0]
    assert sup.run.findings_file.read_bytes() == _NOT_UTF8
    assert not (sup.run.artifacts_dir / "review-reask-origin").exists()


def test_a_killed_ladders_snapshot_that_is_not_utf8_is_put_back_at_restart(
        tmp_path):
    """Another unlisted case: a ladder killed mid-re-ask left a snapshot
    whose Markdown is not UTF-8, and the findings as the unfinished re-ask
    wrote them. The next engine start puts both original files back byte
    for byte and drops the snapshot."""
    sup = _supervisor(tmp_path / "run")
    findings.write_findings_json(sup.run.findings_json_file,
                                 [_finding("blocking", "rule B")])
    sup.run.findings_file.write_bytes(_NOT_UTF8)
    original_json = sup.run.findings_json_file.read_bytes()
    sup._snapshot_review_channel(sup.REVIEW_REASK_ORIGIN_DIRNAME)
    _insert_a_blocker_ahead(sup)
    sup.run.findings_file.write_text("# the unfinished re-ask's report\n")
    sup._release_review_channel()
    assert sup.run.findings_json_file.read_bytes() == original_json
    assert sup.run.findings_file.read_bytes() == _NOT_UTF8
    assert not (sup.run.artifacts_dir / "review-reask-origin").exists()


def test_a_file_that_cannot_be_put_back_leaves_the_other_restored_and_the_snapshot_kept(
        tmp_path, monkeypatch):
    """One file failing to restore (an OSError) does not stop the other:
    the sidecar is still put back, and the snapshot stays on disk so the
    next engine start tries again instead of losing the original."""
    sup = _supervisor(tmp_path / "run")
    findings.write_findings_json(sup.run.findings_json_file,
                                 [_finding("blocking", "rule B")])
    sup.run.findings_file.write_bytes(_NOT_UTF8)
    original_json = sup.run.findings_json_file.read_bytes()
    sup._snapshot_review_channel(sup.REVIEW_REASK_ORIGIN_DIRNAME)
    _insert_a_blocker_ahead(sup)
    real_copy = shutil.copyfile

    def copy(src, dst, *a, **kw):
        if Path(src).name == "findings.md":
            raise PermissionError("denied")
        return real_copy(src, dst, *a, **kw)

    monkeypatch.setattr(shutil, "copyfile", copy)
    sup._restore_review_channel(sup.REVIEW_REASK_ORIGIN_DIRNAME)
    assert sup.run.findings_json_file.read_bytes() == original_json
    assert (sup.run.artifacts_dir / "review-reask-origin" / "held.json").is_file()
    monkeypatch.setattr(shutil, "copyfile", real_copy)
    sup._release_review_channel()
    assert sup.run.findings_file.read_bytes() == _NOT_UTF8
    assert not (sup.run.artifacts_dir / "review-reask-origin").exists()


# -- the accepted review's evidence is the engine's own (A.2.1) -------------------
#
# A finding-derived cure reads the findings, positions and probes of the review
# the engine accepted from the engine's own record of them, not from the shared
# sidecar: a petition draft written into it -- by a cancelled runner still
# unwinding after the restore, or after a restore that failed -- reaches no cure.

DRAFT = _finding("blocking", "petition draft")


def _accepted_then_petition_run(tmp_path, adjudication):
    """The `_petition_isolation_run` setup (blocker at position 2, probe in
    `2/`) with `adjudication(sup, prompt)` as the fake hat's answer to every
    petition-only dispatch. Returns the supervisor and the accepted dir."""
    obligation = "Task 1: thing 1"
    sup = _adjudicating_run(tmp_path, obligation)
    items = [_finding("residual", "rule R", curable=False),
             _finding("blocking", "rule B")]
    accepted: list[Path] = []
    review_step = _accepted_review(sup, items, {2: "accepted_probe.py"},
                                   accepted)

    async def review(prompt, transcript, **kw):
        if REASK in prompt or "Mid-run petition adjudication episode" in prompt:
            return await adjudication(sup, prompt, obligation)
        return review_step(prompt)

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._run_one_review_dispatch())
    (accepted_dir,) = accepted
    return sup, accepted_dir


def _assert_original_cure(sup, accepted_dir):
    sup._approach = 1
    sup._take_cure_pass(1)
    (cure,) = [t for t in _cures(sup) if not t.get("remedyFor")]
    assert cure["title"] == "rule B"
    assert _listed(cure) == [str(accepted_dir / "2" / "accepted_probe.py")]
    dumped = json.dumps(sup.run.read_tasks())
    assert "petition draft" not in dumped and "draft_probe" not in dumped


def _fresh_started(tmp_path, monkeypatch):
    """A fresh supervisor over the same run directory, started as far as the
    resume point."""
    from tests.conftest import make_supervisor
    fresh = make_supervisor(
        tmp_path, run_id="review-probes-adjudication", cfg_defaults=False,
        run_root="run", workspace="workspace", status={"state": "running"},
        max_approaches=3, iterations=10)

    def resume_point():
        raise _StopAtResume

    monkeypatch.setattr(fresh, "_resume_point", resume_point)
    try:
        _bounded(fresh._run_job_core())
    except _StopAtResume:
        pass
    return fresh


def _unwinding_reask(unwind_write):
    """A fake hat that confirms nothing in prose, then blocks in its re-ask
    until the engine cancels it and writes `unwind_write(sup, prompt)` while
    it unwinds. `started` is set from inside the running loop."""
    holder: dict = {}

    async def adjudication(sup, prompt, obligation):
        if REASK in prompt:
            holder["started"].set()
            try:
                await asyncio.Future()
            finally:
                unwind_write(sup, prompt)
        return _result("I confirm the petition, in prose only")

    return adjudication, holder


def _cancel_the_episode(sup, holder):
    async def drive():
        holder["started"] = asyncio.Event()
        episode = asyncio.ensure_future(
            sup._maybe_run_midrun_adjudication_episode())
        await asyncio.wait_for(holder["started"].wait(), 10)
        episode.cancel()
        try:
            await episode
        except asyncio.CancelledError:
            pass
    _bounded(drive())


def _write_the_draft(sup, prompt):
    findings.write_findings_json(sup.run.findings_json_file,
                                 [DRAFT, _finding("blocking", "rule B")])
    _drop(_probe_dir(prompt), 1, "draft_probe.py")


def test_a_cancelled_petition_reask_whose_runner_writes_while_unwinding_derives_no_cure(
        tmp_path, monkeypatch):
    """Verify's case: the engine cancels the petition re-ask and puts the
    findings back at once, and the runner -- scheduled on its own -- writes a
    draft while it unwinds, after that restore. A fresh supervisor starts
    over the run directory; the cure is still built from the accepted
    findings at their original positions with their original probe, and none
    from the draft."""
    adjudication, holder = _unwinding_reask(_write_the_draft)
    sup, accepted_dir = _accepted_then_petition_run(tmp_path, adjudication)
    _cancel_the_episode(sup, holder)
    assert "petition draft" in sup.run.findings_json_file.read_text()
    fresh = _fresh_started(tmp_path, monkeypatch)
    _assert_original_cure(fresh, accepted_dir)


def test_a_cancelled_petition_reask_whose_runner_deletes_the_findings_derives_the_same_cure(
        tmp_path, monkeypatch):
    """The same rule, another unwind write: the runner removes both findings
    files. The accepted review's findings are not the sidecar's, so the cure
    is unchanged."""
    def delete(sup, prompt):
        sup.run.findings_json_file.unlink(missing_ok=True)
        sup.run.findings_file.unlink(missing_ok=True)

    adjudication, holder = _unwinding_reask(delete)
    sup, accepted_dir = _accepted_then_petition_run(tmp_path, adjudication)
    _cancel_the_episode(sup, holder)
    assert not sup.run.findings_json_file.exists()
    fresh = _fresh_started(tmp_path, monkeypatch)
    _assert_original_cure(fresh, accepted_dir)


def _draft_adjudication(obligation_prompt_unused=None):
    async def adjudication(sup, prompt, obligation):
        _write_the_draft(sup, prompt)
        return _confirming(obligation)
    return adjudication


def _failing_sidecar_replacement(monkeypatch, sup, times: int):
    real = os.replace
    left = [times]

    def replace(src, dst, *a, **kw):
        if (Path(dst) == sup.run.findings_json_file
                and str(src).endswith(".restore.tmp") and left[0] > 0):
            left[0] -= 1
            raise OSError("transient failure replacing the findings sidecar")
        return real(src, dst, *a, **kw)

    monkeypatch.setattr(os, "replace", replace)


def test_a_transient_failure_putting_the_findings_back_leaves_the_cure_on_the_accepted_ones(
        tmp_path, monkeypatch):
    """Verify's case: one replacement of the findings sidecar fails when the
    petition episode ends, so the draft stays in it. The cure of the same
    supervisor is built from the accepted findings, and so is the cure of a
    fresh one started after the retry put the sidecar back."""
    sup, accepted_dir = _accepted_then_petition_run(
        tmp_path, _draft_adjudication())
    before = sup.run.findings_json_file.read_text()
    _failing_sidecar_replacement(monkeypatch, sup, 1)
    _bounded(sup._maybe_run_midrun_adjudication_episode())
    assert "petition draft" in sup.run.findings_json_file.read_text()
    assert (sup.run.artifacts_dir / "review-channel-hold").exists()
    _assert_original_cure(sup, accepted_dir)
    monkeypatch.undo()
    fresh = _fresh_started(tmp_path, monkeypatch)
    assert fresh.run.findings_json_file.read_text() == before


def test_a_findings_sidecar_that_can_never_be_put_back_still_leaves_the_accepted_cure(
        tmp_path, monkeypatch):
    """The same rule when the restore keeps failing and the draft is not even
    valid JSON: neither the cure nor the rejection's curability reads it."""
    sup, accepted_dir = _accepted_then_petition_run(
        tmp_path, _draft_adjudication())
    _failing_sidecar_replacement(monkeypatch, sup, 100)
    _bounded(sup._maybe_run_midrun_adjudication_episode())
    sup.run.findings_json_file.write_text("{ not json")
    assert sup._review_findings() is None
    assert sup._review_findings(accepted=True) is not None
    assert sup._review_rejection_curable_ignoring_ceiling(1)
    _assert_original_cure(sup, accepted_dir)


def test_a_phase_review_record_holds_the_accepted_findings_not_the_drafts(
        tmp_path):
    """The same rule at phase scope: the record a phase review writes (what a
    park resumes the cure from) takes the accepted review's findings, even
    with a petition draft in the sidecar when it is written."""
    sup, _accepted_dir = _accepted_then_petition_run(
        tmp_path, _draft_adjudication())
    findings.write_findings_json(sup.run.findings_json_file, [DRAFT])
    sup.run.findings_file.write_text("# the draft\n")
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": [],
                                           "phases": [{"id": "one"}]})
    paths = sup._write_phase_review_records(
        "one", 1, "review", verdict="rejected", payload={"reason": "no"},
        start_head=None, head_reviewed=None, iteration=1)
    record = json.loads((sup.run.root / paths[0]).read_text())
    assert [f["clause"] for f in record["findings"]] == ["rule R", "rule B"]
    assert "the draft" not in (sup.run.root / paths[1]).read_text()


# -- the accepted record never falls back to a sidecar that changed (A.2.1) ---------
#
# The engine records each accepted findings file's digest in status.json and hands a
# cure only bytes that match it: its own copy, else the sidecar while it still holds
# the same bytes. When neither does -- the copy could not be written and a draft is in
# the sidecar -- no finding-derived cure is built at all; the sidecar is never read.

def _failing_record_copy(monkeypatch, sup, *, manifest: bool = False):
    """Every write of the engine's copy of the accepted findings files fails
    (and of its manifest too, when `manifest`)."""
    real = os.replace
    base = sup.run.artifacts_dir / "review-accepted"

    def replace(src, dst, *a, **kw):
        if Path(dst).parent == base and (
                manifest or Path(dst).name != "held.json"):
            raise OSError("the accepted record cannot be written")
        return real(src, dst, *a, **kw)

    monkeypatch.setattr(os, "replace", replace)


def _no_draft_cure(sup):
    """No finding-derived cure at all: the cure pass derives none, the
    rejection is not curable, and the reader names why."""
    sup._approach = 1
    listed, errors = sup._review_findings_channel(accepted=True)
    assert listed is None and errors
    assert "no cure is derived" in errors[0]
    assert not sup._review_rejection_curable_ignoring_ceiling(1)
    sup._take_cure_pass(1)
    assert [t for t in _cures(sup) if not t.get("remedyFor")] == []
    assert "petition draft" not in json.dumps(sup.run.read_tasks())


def test_an_accepted_record_whose_copy_failed_cures_from_the_sidecar_only_while_it_is_unchanged(
        tmp_path, monkeypatch):
    """The copy of the accepted findings cannot be written; nothing has
    touched the sidecar since, so its bytes still match the recorded digest
    and the cure is the original one, with its probe."""
    obligation = "Task 1: thing 1"
    sup = _adjudicating_run(tmp_path, obligation)
    items = [_finding("residual", "rule R", curable=False),
             _finding("blocking", "rule B")]
    accepted: list[Path] = []
    review_step = _accepted_review(sup, items, {2: "accepted_probe.py"},
                                   accepted)

    async def review(prompt, transcript, **kw):
        return review_step(prompt)

    sup.runner.run = review  # type: ignore[method-assign]
    _failing_record_copy(monkeypatch, sup)
    _bounded(sup._run_one_review_dispatch())
    assert not (sup.run.artifacts_dir / "review-accepted" / "findings.json"
                ).exists()
    _assert_original_cure(sup, accepted[0])


async def _async(value):
    return value


def test_a_petition_draft_over_an_accepted_record_whose_copy_failed_derives_no_cure(
        tmp_path, monkeypatch):
    """Verify's case: the copy cannot be written, and the petition episode's
    draft stays in the sidecar because putting the findings back fails. The
    sidecar no longer matches the record, so no cure is derived from it --
    neither by this supervisor nor by a fresh one."""
    obligation = "Task 1: thing 1"
    sup = _adjudicating_run(tmp_path, obligation)
    _failing_record_copy(monkeypatch, sup)
    items = [_finding("residual", "rule R", curable=False),
             _finding("blocking", "rule B")]
    accepted: list[Path] = []
    review_step = _accepted_review(sup, items, {2: "accepted_probe.py"},
                                   accepted)
    adjudication = _draft_adjudication()

    async def review(prompt, transcript, **kw):
        if REASK in prompt or "Mid-run petition adjudication episode" in prompt:
            return await adjudication(sup, prompt, obligation)
        return review_step(prompt)

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._run_one_review_dispatch())
    _failing_sidecar_replacement(monkeypatch, sup, 100)
    _bounded(sup._maybe_run_midrun_adjudication_episode())
    assert "petition draft" in sup.run.findings_json_file.read_text()
    _no_draft_cure(sup)


def test_a_cancelled_petition_runner_writing_over_an_uncopied_record_derives_no_cure_after_restart(
        tmp_path, monkeypatch):
    """The same rule after a cancel and a fresh supervisor: the runner writes
    its draft while unwinding, the copy was never written, and the fresh
    supervisor derives no cure from the sidecar."""
    adjudication, holder = _unwinding_reask(_write_the_draft)
    obligation = "Task 1: thing 1"
    sup = _adjudicating_run(tmp_path, obligation)
    _failing_record_copy(monkeypatch, sup)
    items = [_finding("residual", "rule R", curable=False),
             _finding("blocking", "rule B")]
    accepted: list[Path] = []
    review_step = _accepted_review(sup, items, {2: "accepted_probe.py"},
                                   accepted)

    async def review(prompt, transcript, **kw):
        if REASK in prompt or "Mid-run petition adjudication episode" in prompt:
            return await adjudication(sup, prompt, obligation)
        return review_step(prompt)

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._run_one_review_dispatch())
    _cancel_the_episode(sup, holder)
    monkeypatch.undo()
    fresh = _fresh_started(tmp_path, monkeypatch)
    _no_draft_cure(fresh)


def test_a_copy_overwritten_after_it_was_recorded_is_not_read(tmp_path):
    """The same rule for the copy itself: bytes in `review-accepted/` that
    no longer match the recorded digest are passed over for the sidecar,
    which still holds the accepted bytes."""
    sup, accepted_dir = _accepted_then_petition_run(
        tmp_path, lambda sup, prompt, obligation: _async(
            _confirming(obligation)))
    copy = sup.run.artifacts_dir / "review-accepted" / "findings.json"
    findings.write_findings_json(copy, [DRAFT])
    _assert_original_cure(sup, accepted_dir)


def _failing_nth_restore(monkeypatch, sup, skip: int):
    """The put-back of `findings.json` fails from its `skip + 1`th try on."""
    real = os.replace
    seen = [0]

    def replace(src, dst, *a, **kw):
        if (Path(dst) == sup.run.findings_json_file
                and str(src).endswith(".restore.tmp")):
            seen[0] += 1
            if seen[0] > skip:
                raise OSError("the findings sidecar cannot be put back")
        return real(src, dst, *a, **kw)

    monkeypatch.setattr(os, "replace", replace)


def test_an_accepted_reask_that_ran_over_findings_that_could_not_be_put_back_derives_no_cure(
        tmp_path, monkeypatch):
    """The ordinary ladder's case: re-ask 1 inserts a blocker ahead and is
    discarded, putting the original findings back before re-ask 2 fails,
    and re-ask 2 answers a valid rejection without rewriting them. What the
    sidecar holds is the discarded reply's list, so no cure is built from it
    -- none for its blocker, none at its moved positions."""
    def failing_second(sup):
        _insert_a_blocker_ahead(sup)
        _failing_nth_restore(monkeypatch, sup, 0)

    sup, _first, _reasks = _two_reask_final_review(
        tmp_path, lambda d: None, channel=failing_second)
    assert "rule X" in sup.run.findings_json_file.read_text()
    assert _cures(sup) == []
    assert "rule X" not in json.dumps(sup.run.read_tasks())
    assert sup._review_findings_channel(accepted=True)[0] is None


def test_an_exhausted_ladder_whose_put_back_fails_cures_the_original_findings(
        tmp_path, monkeypatch):
    """Every re-ask fails, each writes a draft, and every put-back fails: the
    engine acts on the original reply, and the cure is the original's from
    the record the ladder took of it, whatever the sidecar holds."""
    sup = _supervisor(tmp_path / "run")
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})

    async def review(prompt, transcript, **kw):
        if REASK in prompt:
            findings.write_findings_json(sup.run.findings_json_file,
                                         [_finding("blocking", "draft")])
            return _result("no payload again")
        findings.write_findings_json(sup.run.findings_json_file,
                                     [_finding("blocking", "rule A")])
        return _result("no payload")

    sup.runner.run = review  # type: ignore[method-assign]
    _failing_nth_restore(monkeypatch, sup, 0)

    async def one_pass():
        return await sup._review_contract_ladder(
            await sup._run_one_review_dispatch())

    _bounded(one_pass())
    assert "draft" in sup.run.findings_json_file.read_text()
    sup._take_cure_pass(1)
    assert [t["title"] for t in _cures(sup)] == ["rule A"]


def test_a_run_directory_with_no_record_adopts_its_findings_before_a_petition_writes(
        tmp_path, monkeypatch):
    """A run directory an older engine wrote has findings and no record. The
    first petition-only dispatch records them before it runs, so its draft --
    left behind by a put-back that fails -- reaches no cure."""
    obligation = "Task 1: thing 1"
    sup = _adjudicating_run(tmp_path, obligation)
    findings.write_findings_json(sup.run.findings_json_file, [
        _finding("residual", "rule R", curable=False),
        _finding("blocking", "rule B")])
    assert "reviewAcceptedFindings" not in sup.run.read_status()
    adjudication = _draft_adjudication()
    sup.runner.run = (  # type: ignore[method-assign]
        lambda prompt, transcript, **kw: adjudication(sup, prompt, obligation))
    _failing_sidecar_replacement(monkeypatch, sup, 100)
    _bounded(sup._maybe_run_midrun_adjudication_episode())
    assert "petition draft" in sup.run.findings_json_file.read_text()
    sup._take_cure_pass(1)
    (cure,) = [t for t in _cures(sup) if not t.get("remedyFor")]
    assert cure["title"] == "rule B"
    assert "petition draft" not in json.dumps(sup.run.read_tasks())


def test_an_accepted_record_with_no_manifest_derives_no_cure_even_from_an_unchanged_sidecar(
        tmp_path, monkeypatch):
    """When not even the manifest of the record can be written, the engine
    knows no digest to check the sidecar against: it derives no cure from
    it, unchanged or not, and says so with an event."""
    sup = _review_run(tmp_path, [_finding("residual", "rule R", curable=False),
                                 _finding("blocking", "rule B")],
                      {2: ["accepted_probe.py"]})
    _failing_record_copy(monkeypatch, sup, manifest=True)
    _bounded(sup._run_one_review_dispatch())
    assert state.read_events(
        sup.run.root, types={"review.accepted_findings_unavailable"})
    _no_draft_cure(sup)


def test_a_petition_draft_after_a_phase_review_cleared_the_record_derives_no_cure(
        tmp_path, monkeypatch):
    """The same rule after a phase review cleared the findings files and the
    record with them: the next petition-only dispatch records the (empty)
    files before it runs, so the draft its cancelled runner writes while
    unwinding is not a review a cure is built from -- in this supervisor or
    in a fresh one."""
    adjudication, holder = _unwinding_reask(_write_the_draft)
    sup, _accepted_dir = _accepted_then_petition_run(tmp_path, adjudication)
    sup._clear_review_channel_files()
    _cancel_the_episode(sup, holder)
    assert "petition draft" in sup.run.findings_json_file.read_text()
    fresh = _fresh_started(tmp_path, monkeypatch)
    for each in (sup, fresh):
        each._approach = 1
        assert each._review_findings(accepted=True) is None
        each._take_cure_pass(1)
        assert "petition draft" not in json.dumps(each.run.read_tasks())


# -- a dispatch is credited only with the findings it wrote itself -------------
# PRD v0.43 A.2.1 (operator steer 009): a finding-derived cure is built only
# from findings the accepted ordinary review dispatch itself supplied. A
# rejection that writes no findings files inherits none -- not an interrupted
# attempt's, not a cancelled petition runner's unwind write, not a leftover a
# killed process left -- in the same supervisor or after a restart.

def _untouched_rejection(starts):
    """A fake review hat that rejects without writing any findings file."""
    async def review(prompt, transcript, **kw):
        starts.append(_probe_dir(prompt))
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))
    return review


@pytest.mark.parametrize("restart", [False, True],
                         ids=["in-process", "restart"])
def test_an_interrupted_review_cannot_supply_findings_to_the_next_rejection(
        tmp_path, restart):
    """The first ordinary review writes a blocker and a probe, then is cut
    short (or the engine dies under it). The review that answers next
    rejects without writing findings: no cure is built, and the leftover
    sidecar is gone."""
    root = tmp_path / "run"
    first = _supervisor(root)
    first._approach = 1
    atomic_write_json(first.run.tasks_file, {"version": 1, "tasks": []})
    attempts: list[Path] = []

    async def review(prompt, transcript, **kw):
        directory = _probe_dir(prompt)
        attempts.append(directory)
        if len(attempts) == 1:
            findings.write_findings_json(first.run.findings_json_file, [
                _finding("blocking", "unaccepted interrupted blocker")])
            _drop(directory, 1, "interrupted_probe.py")
            if restart:
                raise _EngineKilled()
            return _crashed()
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))

    first.runner.run = review  # type: ignore[method-assign]
    if restart:
        with pytest.raises(_EngineKilled):
            _bounded(first._step_review())
        sup = _supervisor(root)
        sup._approach = 1
        sup.runner.run = review  # type: ignore[method-assign]
    else:
        sup = first
    _bounded(sup._step_review())
    interrupted, accepted = attempts
    assert interrupted != accepted
    assert (interrupted / "1" / "interrupted_probe.py").is_file()
    assert _cures(sup) == []
    assert not sup.run.findings_json_file.exists()
    assert sup._review_findings(accepted=True) is None
    assert "interrupted" not in json.dumps(sup.run.read_tasks())


@pytest.mark.parametrize("restart", [False, True],
                         ids=["in-process", "restart"])
def test_a_cancelled_petition_reask_cannot_supply_findings_to_the_next_rejection(
        tmp_path, monkeypatch, restart):
    """A petition re-ask is cancelled and its runner writes a draft while it
    unwinds, after the hold was put back. The next ordinary review rejects
    without writing findings: neither the draft nor the earlier review's
    blocker is a finding this dispatch supplied, so no finding-derived cure
    is built and no draft probe is listed."""
    adjudication, holder = _unwinding_reask(_write_the_draft)
    sup, accepted_dir = _accepted_then_petition_run(tmp_path, adjudication)
    _cancel_the_episode(sup, holder)
    assert "petition draft" in sup.run.findings_json_file.read_text()
    if restart:
        sup = _fresh_started(tmp_path, monkeypatch)
    sup._approach = 1
    starts: list[Path] = []
    sup.runner.run = _untouched_rejection(starts)  # type: ignore[method-assign]
    _bounded(sup._step_review())
    (directory,) = starts
    assert directory.is_dir() and directory != accepted_dir
    assert [t for t in _cures(sup) if not t.get("remedyFor")] == []
    dumped = json.dumps(sup.run.read_tasks())
    assert "petition draft" not in dumped and "draft_probe" not in dumped
    assert sup._review_findings(accepted=True) is None


def test_an_infra_retried_start_cannot_supply_findings_to_the_retry(tmp_path):
    """The same rule inside one dispatch: its first runner start writes a
    blocker and fails on a refused connection; the retry rejects without
    writing findings. The crashed start's findings derive no cure."""
    sup = _supervisor(tmp_path / "run")
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})
    attempts: list[Path] = []

    async def review(prompt, transcript, **kw):
        attempts.append(_probe_dir(prompt))
        if len(attempts) == 1:
            findings.write_findings_json(sup.run.findings_json_file, [
                _finding("blocking", "crashed start blocker")])
            _drop(attempts[-1], 1, "crashed_probe.py")
            return _infra_refused()
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._step_review())
    assert len(attempts) == 2
    assert _cures(sup) == []
    assert "crashed" not in json.dumps(sup.run.read_tasks())


def test_a_contract_reask_never_starts_from_findings_the_original_did_not_write(
        tmp_path):
    """A leftover blocker sits in the sidecar when an ordinary review
    replies in prose without writing findings; its contract re-ask answers a
    valid rejection, also writing nothing. The re-ask starts from what the
    original reply supplied -- no findings files -- and no cure is built
    from the leftover."""
    sup = _supervisor(tmp_path / "run")
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})
    (sup.run.artifacts_dir / state.REVIEW_PROBES_DIRNAME).mkdir(parents=True)
    findings.write_findings_json(sup.run.findings_json_file, [
        _finding("blocking", "leftover blocker")])
    seen_at_reask: list[bool] = []

    async def review(prompt, transcript, **kw):
        if REASK in prompt:
            seen_at_reask.append(sup.run.findings_json_file.exists())
            return _result(json.dumps({"verdict": "rejected", "reason": "no"}))
        return _result("rejected, in prose only")

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._step_review())
    assert seen_at_reask == [False]
    assert _cures(sup) == []
    assert "leftover" not in json.dumps(sup.run.read_tasks())


def test_a_review_that_rewrites_only_its_markdown_supplies_no_stale_json(
        tmp_path):
    """An interrupted attempt wrote both findings files; the accepted review
    rewrites only the markdown. The structured sidecar it left untouched is
    not its findings, so no cure is built from it -- the markdown it wrote is
    kept."""
    sup = _supervisor(tmp_path / "run")
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})
    calls: list[int] = []

    async def review(prompt, transcript, **kw):
        calls.append(1)
        if len(calls) == 1:
            findings.write_findings_json(sup.run.findings_json_file, [
                _finding("blocking", "stale structured blocker")])
            sup.run.findings_file.write_text("# stale\n")
            return _crashed()
        sup.run.findings_file.write_text("# accepted markdown\n")
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._step_review())
    assert _cures(sup) == []
    assert not sup.run.findings_json_file.exists()
    assert sup.run.findings_file.read_text() == "# accepted markdown\n"


def test_a_review_that_rewrites_the_same_findings_is_still_credited_with_them(
        tmp_path):
    """The rule never drops what the accepted dispatch did write: an
    interrupted attempt and the accepted one write byte-identical findings,
    and the cure is built from the accepted one's, with its probe."""
    sup = _supervisor(tmp_path / "run")
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})
    attempts: list[Path] = []
    item = _finding("blocking", "rule A")

    async def review(prompt, transcript, **kw):
        attempts.append(_probe_dir(prompt))
        findings.write_findings_json(sup.run.findings_json_file, [item])
        if len(attempts) == 1:
            _drop(attempts[-1], 1, "interrupted_probe.py")
            return _crashed()
        _drop(attempts[-1], 1, "accepted_probe.py")
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._step_review())
    (cure,) = _cures(sup)
    assert cure["title"] == "rule A"
    assert _listed(cure) == [str(attempts[1] / "1" / "accepted_probe.py")]


def test_a_finding_producing_prompt_says_only_its_own_findings_files_count(
        tmp_path):
    """The rule as the built prompts state it: an ordinary review dispatch
    is told that only the findings files it writes count; a contract re-ask
    of it and a petition-only adjudication are not (their own lines say
    what happens to their files)."""
    line = "Only the findings files this attempt writes are its findings"
    prompts: list[str] = []
    sup = _supervisor(tmp_path / "run")
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})

    async def review(prompt, transcript, **kw):
        prompts.append(prompt)
        if REASK in prompt:
            return _result(json.dumps({"verdict": "rejected", "reason": "no"}))
        return _result("rejected, in prose only")

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._step_review())
    original, reask = prompts
    assert line in original and REASK not in original
    assert REASK in reask and line not in reask

    obligation = "Task 1: thing 1"
    adjudicating = _adjudicating_run(tmp_path / "adj", obligation)
    seen: list[str] = []

    async def adjudication(prompt, transcript, **kw):
        seen.append(prompt)
        return _confirming(obligation)

    adjudicating.runner.run = adjudication  # type: ignore[method-assign]
    _bounded(adjudicating._maybe_run_midrun_adjudication_episode())
    assert seen and PETITION_ONLY_LINE in seen[0] and line not in seen[0]


def test_a_042_run_directorys_findings_are_read_as_they_stand_by_its_first_review(
        tmp_path):
    """A run directory no review dispatch of this engine has run in (no
    `review-probes/`, no record: one a 0.42 engine wrote) holds its last
    review's findings, and they are read as they stand -- the 0.42 run
    directory stays loadable as before."""
    sup = _supervisor(tmp_path / "run")
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})
    findings.write_findings_json(sup.run.findings_json_file, [
        _finding("blocking", "rule from 0.42")])
    starts: list[Path] = []
    sup.runner.run = _untouched_rejection(starts)  # type: ignore[method-assign]
    _bounded(sup._step_review())
    assert [t["title"] for t in _cures(sup)] == ["rule from 0.42"]


def test_after_a_phase_review_cleared_the_findings_an_interrupted_draft_supplies_none(
        tmp_path):
    """The same rule after a phase review cleared the findings files and
    the record: an ordinary review is cut short after writing a draft, and
    the review that answers next writes nothing. The draft is no finding the
    accepted dispatch supplied, so no cure is built from it."""
    sup = _supervisor(tmp_path / "run")
    sup._approach = 1
    atomic_write_json(sup.run.tasks_file, {"version": 1, "tasks": []})
    (sup.run.artifacts_dir / state.REVIEW_PROBES_DIRNAME).mkdir(parents=True)
    sup._clear_review_channel_files()
    calls: list[int] = []

    async def review(prompt, transcript, **kw):
        calls.append(1)
        if len(calls) == 1:
            findings.write_findings_json(sup.run.findings_json_file, [
                _finding("blocking", "draft after a clear")])
            return _crashed()
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))

    sup.runner.run = review  # type: ignore[method-assign]
    _bounded(sup._step_review())
    assert len(calls) == 2
    assert _cures(sup) == []
    assert "draft after a clear" not in json.dumps(sup.run.read_tasks())


# -- no dispatch is credited with what another live writer may have written ---
# PRD v0.43 A.2.1 (operator steer 009): a cancelled petition re-ask's runner
# is not stopped by the cancel -- it is scheduled on its own -- and may write
# the shared findings files while the next ordinary review runs. While any
# other writer of those files (a review runner start, a contract re-ask, a
# contract ladder's thread) is alive, what changes in them is not known to be
# the accepted dispatch's own, so it supplies no finding-derived cure.

def _still_running_reask(write, *, reply=None):
    """A fake hat that answers a petition dispatch in prose, then -- in its
    contract re-ask -- keeps running after the engine cancels the episode,
    calls `write(sup, prompt)` once the next ordinary review has started,
    and returns `reply` (a valid adjudication when not given). `events`
    carries `reask_started`, `ordinary_started` and `reask_done`."""
    events: dict = {}
    reasks: list[Path] = []

    async def adjudication(sup, prompt, obligation):
        if REASK in prompt:
            reasks.append(_probe_dir(prompt))
            events["reask_started"].set()
            await events["ordinary_started"].wait()
            write(sup, prompt)
            events["reask_done"].set()
            return _result(reply if reply is not None
                           else json.dumps({"verdict": "adjudicated"}))
        return _result("I confirm the petition, in prose only")

    return adjudication, events, reasks


async def _cancel_the_running_episode(sup, events):
    for name in ("reask_started", "ordinary_started", "reask_done"):
        events[name] = asyncio.Event()
    episode = asyncio.ensure_future(
        sup._maybe_run_midrun_adjudication_episode())
    await asyncio.wait_for(events["reask_started"].wait(), 10)
    episode.cancel()
    with pytest.raises(asyncio.CancelledError):
        await episode


async def _fresh_started_here(tmp_path, monkeypatch):
    """`_fresh_started`, on the event loop already running -- the one the
    earlier supervisor's still-running runner lives on."""
    from tests.conftest import make_supervisor
    fresh = make_supervisor(
        tmp_path, run_id="review-probes-adjudication", cfg_defaults=False,
        run_root="run", workspace="workspace", status={"state": "running"},
        max_approaches=3, iterations=10)

    def resume_point():
        raise _StopAtResume

    monkeypatch.setattr(fresh, "_resume_point", resume_point)
    try:
        await fresh._run_job_core()
    except _StopAtResume:
        pass
    return fresh


def _late_draft(sup, prompt):
    findings.write_findings_json(sup.run.findings_json_file, [
        _finding("blocking", "late petition draft")])
    _drop(_probe_dir(prompt), 1, "late_draft_probe.py")


def _no_finding_cures(sup) -> list[str]:
    return [t["title"] for t in _cures(sup) if not t.get("remedyFor")]


async def _the_cancelled_ladder_returned(sup, reasks):
    """Wait until the cancelled petition ladder's thread has returned (no
    writer of the run's findings files is left alive), or -- an engine that
    lets that ladder carry on -- until it has started a second re-ask."""
    registry = getattr(engine_loop, "_review_writer_registry", None)

    def returned():
        if len(reasks) >= 2:
            return True
        if registry is None:
            return None
        return None if registry(sup.run.root).writers else True

    await wait_for_event_async(
        returned, what="the cancelled petition ladder's thread returned")


@pytest.mark.parametrize("restart", [False, True],
                         ids=["in-process", "restart"])
def test_a_still_running_cancelled_petition_reask_cannot_supply_findings_to_the_next_rejection(
        tmp_path, monkeypatch, restart):
    """Verify's case at ca4509bf3: the episode is cancelled while its re-ask
    runs; that runner writes a draft after the next ordinary review started
    (on a supervisor started afresh over the run directory, in the restart
    case), and that review rejects without writing findings. The draft is
    not this dispatch's: no finding-derived cure, no draft probe listed."""
    adjudication, events, reasks = _still_running_reask(_late_draft)
    sup, accepted_dir = _accepted_then_petition_run(tmp_path, adjudication)
    starts: list[Path] = []

    async def ordinary(prompt, transcript, **kw):
        starts.append(_probe_dir(prompt))
        events["ordinary_started"].set()
        await events["reask_done"].wait()
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))

    async def drive():
        await _cancel_the_running_episode(sup, events)
        judge = (await _fresh_started_here(tmp_path, monkeypatch)
                 if restart else sup)
        judge._approach = 1
        judge.runner.run = ordinary  # type: ignore[method-assign]
        await judge._step_review()
        return judge

    judge = _bounded(drive())
    (reask,) = reasks
    (start,) = starts
    assert (reask / "1" / "late_draft_probe.py").is_file()
    assert len({accepted_dir, reask, start}) == 3
    assert _no_finding_cures(judge) == []
    dumped = json.dumps(judge.run.read_tasks())
    assert "late petition draft" not in dumped
    assert "late_draft_probe" not in dumped
    assert judge._review_findings(accepted=True) is None


def test_a_rejection_that_writes_findings_beside_a_still_running_reask_derives_no_cure(
        tmp_path):
    """The same rule when the ordinary review does write findings: the
    still-running re-ask writes its draft after them, while that review runs.
    Which writer's bytes the files hold is not known, so neither list is the
    accepted dispatch's verified findings and no finding-derived cure is
    built from either."""
    adjudication, events, _reasks = _still_running_reask(_late_draft)
    sup, _accepted_dir = _accepted_then_petition_run(tmp_path, adjudication)

    async def ordinary(prompt, transcript, **kw):
        findings.write_findings_json(sup.run.findings_json_file, [
            _finding("blocking", "ordinary blocker")])
        _drop(_probe_dir(prompt), 1, "ordinary_probe.py")
        events["ordinary_started"].set()
        await events["reask_done"].wait()
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))

    async def drive():
        await _cancel_the_running_episode(sup, events)
        sup._approach = 1
        sup.runner.run = ordinary  # type: ignore[method-assign]
        await sup._step_review()

    _bounded(drive())
    assert _no_finding_cures(sup) == []
    assert "late petition draft" not in json.dumps(sup.run.read_tasks())
    assert sup._review_findings(accepted=True) is None


def test_a_still_running_reask_cannot_supply_findings_to_a_repaired_contract_reask(
        tmp_path):
    """The same rule one step later: the ordinary review replies in prose
    and writes nothing; while its own contract re-ask runs, the cancelled
    petition re-ask writes its draft; the contract re-ask answers a valid
    rejection without writing findings. The repaired ladder's files are not
    known to be its re-ask's, so no finding-derived cure is built."""
    adjudication, events, _reasks = _still_running_reask(_late_draft)
    sup, _accepted_dir = _accepted_then_petition_run(tmp_path, adjudication)
    calls: list[str] = []

    async def ordinary(prompt, transcript, **kw):
        if REASK in prompt:
            calls.append("reask")
            events["ordinary_started"].set()
            await events["reask_done"].wait()
            return _result(json.dumps({"verdict": "rejected", "reason": "no"}))
        calls.append("dispatch")
        return _result("I reject this approach, in prose only")

    async def drive():
        await _cancel_the_running_episode(sup, events)
        sup._approach = 1
        sup.runner.run = ordinary  # type: ignore[method-assign]
        await sup._step_review()

    _bounded(drive())
    assert calls == ["dispatch", "reask"]
    assert _no_finding_cures(sup) == []
    assert "late petition draft" not in json.dumps(sup.run.read_tasks())


def test_a_cancelled_petition_ladder_starts_no_further_reask(tmp_path):
    """A ladder cut short by a cancel starts no further re-ask, so nothing
    it puts back or dispatches later can land in another dispatch's files:
    the still-running re-ask returns another invalid reply after the next
    ordinary review has begun, and no second petition re-ask follows."""
    adjudication, events, reasks = _still_running_reask(
        lambda sup, prompt: None, reply="still prose, no contract payload")
    sup, _accepted_dir = _accepted_then_petition_run(tmp_path, adjudication)

    async def ordinary(prompt, transcript, **kw):
        events["ordinary_started"].set()
        await events["reask_done"].wait()
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))

    async def drive():
        await _cancel_the_running_episode(sup, events)
        sup._approach = 1
        sup.runner.run = ordinary  # type: ignore[method-assign]
        await sup._step_review()
        await _the_cancelled_ladder_returned(sup, reasks)

    _bounded(drive())
    assert len(reasks) == 1
    assert _no_finding_cures(sup) == []


def test_once_the_cancelled_reask_has_ended_the_next_review_is_credited_again(
        tmp_path):
    """The rule never outlives the writer: after the still-running re-ask
    has written its draft and returned, the next ordinary review writes its
    own blocker and probe, and the cure is built from exactly those, with
    the draft left out."""
    adjudication, events, reasks = _still_running_reask(_late_draft)
    sup, _accepted_dir = _accepted_then_petition_run(tmp_path, adjudication)
    starts: list[Path] = []

    async def ordinary(prompt, transcript, **kw):
        starts.append(_probe_dir(prompt))
        findings.write_findings_json(sup.run.findings_json_file, [
            _finding("blocking", "own blocker")])
        _drop(starts[-1], 1, "own_probe.py")
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))

    async def drive():
        await _cancel_the_running_episode(sup, events)
        events["ordinary_started"].set()
        await asyncio.wait_for(events["reask_done"].wait(), 10)
        await _the_cancelled_ladder_returned(sup, reasks)
        sup._approach = 1
        sup.runner.run = ordinary  # type: ignore[method-assign]
        await sup._step_review()

    _bounded(drive())
    (cure,) = [t for t in _cures(sup) if not t.get("remedyFor")]
    assert cure["title"] == "own blocker"
    assert _listed(cure) == [str(starts[0] / "1" / "own_probe.py")]
    assert "late petition draft" not in json.dumps(sup.run.read_tasks())


# -- a hat a dead supervisor left running ----------------------------------------
#
# A hat runs in a session of its own (`start_new_session`), so it can outlive
# the engine process that started it. The engine's death is simulated the way
# a SIGKILL leaves things: the writer leases on disk stay exactly as they were
# when the hat started (`review-writers/`), while the process's in-memory
# writer registry and its identity are gone -- the next supervisor is a new
# process as far as the engine can tell.

_ORPHAN = (
    "import os, sys\n"
    "sys.stdin.read()\n"
    "target, text, probe = sys.argv[1], sys.argv[2], sys.argv[3]\n"
    "if text:\n"
    "    with open(target + '.orphan', 'w') as fh:\n"
    "        fh.write(text)\n"
    "    os.replace(target + '.orphan', target)\n"
    "    os.makedirs(os.path.dirname(probe), exist_ok=True)\n"
    "    with open(probe, 'w') as fh:\n"
    "        fh.write('orphan')\n")


class _Orphan:
    """A hat child in a session of its own that, once told to go (its stdin
    closed), writes `text` over the findings sidecar and a probe into the
    attempt directory it was started for, then exits."""

    def __init__(self, sup, directory: Path, text: str):
        import subprocess
        import sys
        self.child = subprocess.Popen(
            [sys.executable, "-I", "-c", _ORPHAN,
             str(sup.run.findings_json_file), text,
             str(directory / "1" / "orphan_probe.py")],
            stdin=subprocess.PIPE, start_new_session=True)

    def go_and_wait(self, *, reap: bool = True) -> None:
        """Let it write, then wait for it to exit -- left a zombie, still in
        its process group, when not `reap`."""
        self.child.stdin.close()
        if reap:
            self.child.wait(timeout=30)
        else:
            os.waitid(os.P_PID, self.child.pid, os.WEXITED | os.WNOWAIT)

    def reap(self) -> None:
        if self.child.poll() is None:
            self.child.kill()
            self.child.wait(timeout=30)


def _findings_text(tmp_path, clause: str) -> str:
    path = tmp_path / f"{clause.replace(' ', '-')}.json"
    findings.write_findings_json(path, [_finding("blocking", clause)])
    return path.read_text()


def _dead_supervisor_left_an_orphan(tmp_path, monkeypatch, *, text: str,
                                    recorded: bool):
    """The first supervisor's ordinary review starts a hat child (handing
    its process group to the runner hook, as `_ChildProcessRunner` does,
    when `recorded`) and the engine process dies under it. Returns the
    second supervisor -- a new process over the same run directory -- the
    orphan, and the dead review's probe directory."""
    from ralphd.engine import runner as engine_runner
    root = tmp_path / "run"
    first = _supervisor(root)
    first._approach = 1
    atomic_write_json(first.run.tasks_file, {"version": 1, "tasks": []})
    leases = first.run.artifacts_dir / "review-writers"
    at_death = tmp_path / "leases-at-death"
    held: dict = {}

    async def review(prompt, transcript, **kw):
        directory = _probe_dir(prompt)
        held["dir"] = directory
        held["orphan"] = _Orphan(first, directory, text)
        if recorded:
            engine_runner.note_child_spawned(held["orphan"].child.pid)
        at_death.mkdir()
        if leases.is_dir():
            shutil.copytree(leases, at_death, dirs_exist_ok=True)
        raise _EngineKilled()

    first.runner.run = review  # type: ignore[method-assign]
    with pytest.raises(_EngineKilled):
        _bounded(first._step_review())
    shutil.rmtree(leases, ignore_errors=True)
    if any(at_death.iterdir()):
        shutil.copytree(at_death, leases)
    monkeypatch.setattr(engine_loop, "_REVIEW_WRITER_REGISTRIES", {})
    monkeypatch.setattr(engine_loop, "_REVIEW_WRITER_PROCESS",
                        "a-new-engine-process", raising=False)
    second = _supervisor(root)
    second._approach = 1
    return second, held["orphan"], held["dir"]


@pytest.mark.parametrize("recorded", [False, True],
                         ids=["group-unrecorded", "group-recorded"])
def test_a_dead_supervisors_orphaned_hat_cannot_supply_findings_to_the_next_rejection(
        tmp_path, monkeypatch, recorded):
    """Verify's case at 572d3c0d1: the hat a dead supervisor left running
    writes a blocker and a probe while the next supervisor's ordinary review
    runs, and that review rejects without writing findings. The blocker is
    not this dispatch's: no finding-derived cure, no orphan probe listed."""
    sup, orphan, dead_dir = _dead_supervisor_left_an_orphan(
        tmp_path, monkeypatch, recorded=recorded,
        text=_findings_text(tmp_path, "orphaned ordinary draft"))
    starts: list[Path] = []

    async def review(prompt, transcript, **kw):
        starts.append(_probe_dir(prompt))
        await asyncio.to_thread(orphan.go_and_wait)
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))

    sup.runner.run = review  # type: ignore[method-assign]
    try:
        _bounded(sup._step_review())
    finally:
        orphan.reap()
    (start,) = starts
    assert start != dead_dir
    assert (dead_dir / "1" / "orphan_probe.py").is_file()
    assert _cures(sup) == []
    dumped = json.dumps(sup.run.read_tasks())
    assert "orphaned ordinary draft" not in dumped
    assert "orphan_probe" not in dumped
    assert sup._review_findings(accepted=True) is None


@pytest.mark.parametrize("recorded", [False, True],
                         ids=["group-unrecorded", "group-recorded"])
def test_findings_written_beside_a_dead_supervisors_live_hat_derive_no_cure(
        tmp_path, monkeypatch, recorded):
    """The same rule when the review does write findings while that hat is
    still alive (it writes nothing here): the files may be either writer's,
    so they are not the accepted dispatch's verified findings."""
    sup, orphan, _dead_dir = _dead_supervisor_left_an_orphan(
        tmp_path, monkeypatch, recorded=recorded, text="")

    async def review(prompt, transcript, **kw):
        findings.write_findings_json(sup.run.findings_json_file, [
            _finding("blocking", "written beside the orphan")])
        _drop(_probe_dir(prompt), 1, "beside_probe.py")
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))

    sup.runner.run = review  # type: ignore[method-assign]
    try:
        _bounded(sup._step_review())
    finally:
        orphan.reap()
    assert _cures(sup) == []
    assert "written beside the orphan" not in json.dumps(sup.run.read_tasks())
    assert sup._review_findings(accepted=True) is None


@pytest.mark.parametrize("reaped", [True, False], ids=["reaped", "zombie"])
def test_once_a_dead_supervisors_recorded_hat_has_exited_the_next_review_is_credited(
        tmp_path, monkeypatch, reaped):
    """The rule never outlives the hat: once every process group the dead
    supervisor's lease recorded is gone -- or holds only a zombie nobody has
    reaped yet, which can write nothing -- its lease is dropped and the next
    review's own blocker and probe are its findings again."""
    sup, orphan, _dead_dir = _dead_supervisor_left_an_orphan(
        tmp_path, monkeypatch, recorded=True,
        text=_findings_text(tmp_path, "orphaned ordinary draft"))
    orphan.go_and_wait(reap=reaped)
    starts: list[Path] = []

    async def review(prompt, transcript, **kw):
        starts.append(_probe_dir(prompt))
        findings.write_findings_json(sup.run.findings_json_file, [
            _finding("blocking", "own blocker")])
        _drop(starts[-1], 1, "own_probe.py")
        return _result(json.dumps({"verdict": "rejected", "reason": "no"}))

    sup.runner.run = review  # type: ignore[method-assign]
    try:
        _bounded(sup._step_review())
    finally:
        orphan.reap()
    (cure,) = _cures(sup)
    assert cure["title"] == "own blocker"
    assert _listed(cure) == [str(starts[0] / "1" / "own_probe.py")]
    assert "orphaned ordinary draft" not in json.dumps(sup.run.read_tasks())
    leases = sup.run.artifacts_dir / "review-writers"
    assert not leases.exists()


def test_the_runner_hands_each_hat_childs_process_group_to_the_spawn_hook(
        tmp_path):
    """What a writer lease records comes from the runner itself: the agent
    child `_ChildProcessRunner` spawns, in a session of its own, is handed to
    `runner.CHILD_SPAWNED` as its process group."""
    import sys
    from ralphd.engine import runner as engine_runner
    group_file = tmp_path / "child.pgid"
    script = tmp_path / "fake-agent"
    script.write_text(
        f"#!{sys.executable}\nimport os\n"
        f"open({str(group_file)!r}, 'w').write(str(os.getpgid(0)))\n")
    script.chmod(0o755)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    seen: list[int] = []

    async def go():
        hook = engine_runner.CHILD_SPAWNED.set(seen.append)
        try:
            await engine_runner.PiRunner(workspace, pi_bin=str(script)).run(
                "prompt", tmp_path / "output.jsonl", timeout_s=30,
                startup_timeout_s=30)
        finally:
            engine_runner.CHILD_SPAWNED.reset(hook)

    _bounded(go())
    assert seen == [int(group_file.read_text())]
