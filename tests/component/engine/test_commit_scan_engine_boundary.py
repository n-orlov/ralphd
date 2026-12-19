"""Task 029 (PRD requirement I.2's content, filed as "I.1" in `tasks.json`):
the ENGINE's own task boundary scans the commits this run created.

`tests/test_commit_scan_boundary.py` pins the detector and the push gate as a
module (`ralphd.engine.commit_scan`). This module pins the thing the
requirement actually asks for: that `LoopSupervisor` -- the engine running a
real worker iteration -- reaches that scan at the task boundary, over exactly
the commits THAT iteration created (`head_before..head_after`, the bracketing
`_step_worker` already takes for its progress witness), and that on a hit no
push subprocess is ever started.

Everything here uses SYNTHETIC secret values only (PRD requirement I.9), and
reaches the live redaction map the way production does -- an env var with a
secret-shaped NAME plus `redact.refresh_redaction_map(home=<a fake home>)`,
so no real credential file is ever read, let alone matched. Nothing here ever
writes a matched value into an assertion message.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import os
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from ralphd.engine import commit_scan, privsep, redact
from ralphd.engine.config import JobConfig
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.runner import IterationResult
from ralphd.engine.state import RunDir, atomic_write_json

SYNTHETIC_VALUE = "sk-synthetic-engine-0123456789abcdefSYNTH"
SYNTHETIC_NAME = "SYNTHETIC_ENGINE_API_TOKEN"

# A string that LOOKS like a secret (long, mixed-case, `sk-`-shaped) but is
# never itself a configured value -- the shape-vs-value distinction PRD
# requirement I.4 draws, carried through the engine boundary here.
TOKEN_SHAPED_BUT_UNKNOWN = "sk-lookalike-8888888888yyyyyySHAPE"

# One of the three corpora this task's criteria name: this contract's own PRD
# text (requirement I.4's literal wording), which must pass unflagged.
PRD_I4_TEXT = (
    "**I.4 \u2014 the matcher keys on values, never on shapes.** It matches "
    "actual redaction-map values. It must\n"
    "**not** match a \"looks like a token\" pattern. A diff or a doc that "
    "merely discusses a token's shape, a\n"
    "test fixture containing a synthetic value, and this very PRD must all "
    "pass. Name these as tests, not as\n"
    "hopes.\n"
)


@pytest.fixture
def live_synthetic_map(monkeypatch, tmp_path):
    """Make one SYNTHETIC value live in the engine's real in-memory redaction
    map, the same way production does (`refresh_redaction_map`, called at
    engine startup after creds placement) -- via an env var whose NAME is
    secret-shaped. `home` points at an empty scratch directory so the refresh
    reads NO real `~/.creds/*.env`, `~/.git-credentials` or `~/.netrc` (PRD
    requirement I.9: synthetic values only, never a real credential read to
    test the matcher). Restored on the way out, the idiom
    `tests/test_self_inflicted_abort.py` already uses.
    """
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setenv(SYNTHETIC_NAME, SYNTHETIC_VALUE)
    redact.refresh_redaction_map(home=fake_home)
    assert redact.live_redaction_map().get(SYNTHETIC_VALUE) == f"env:{SYNTHETIC_NAME}"
    try:
        yield
    finally:
        monkeypatch.delenv(SYNTHETIC_NAME, raising=False)
        redact.refresh_redaction_map(home=fake_home)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _init_repo(workspace: Path) -> str:
    workspace.mkdir(parents=True, exist_ok=True)
    _git(workspace, "init", "-q")
    _git(workspace, "config", "user.email", "t@example.com")
    _git(workspace, "config", "user.name", "t")
    (workspace / "seed.txt").write_text("seed\n")
    _git(workspace, "add", "-A")
    _git(workspace, "commit", "-q", "-m", "seed")
    return _head(workspace)


def _head(workspace: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(workspace), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True).stdout.strip()


def _commit(workspace: Path, name: str, content: str, message: str,
           *, no_verify: bool = False) -> str:
    path = workspace / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    _git(workspace, "add", name)
    args = ["commit", "-q"]
    if no_verify:
        args.append("--no-verify")
    args += ["-m", message]
    _git(workspace, *args)
    return _head(workspace)


def _sup(tmp_path: Path, name: str, **cfg_kw) -> tuple[LoopSupervisor, RunDir, Path]:
    """A supervisor over a REAL git workspace, with the run dir and the
    workspace as separate directories (as in production, SPEC.md 3.3)."""
    root = tmp_path / name / "run"
    workspace = tmp_path / name / "workspace"
    root.mkdir(parents=True)
    run = RunDir(root=root)
    run.update_status(state="running")
    atomic_write_json(run.tasks_file, {"version": 1, "tasks": [
        {"id": "029t", "title": "the task this worker iteration was assigned",
         "status": "in-progress", "successCriteria": "n/a"},
    ]})
    kw = {"iterations": 1, "max_approaches": 3, "vigilant": False,
          "on_complete": "exit", "infra_retry_backoff_s": [0.0],
          "infra_retry_backoff_max_s": 0.0, "infra_outage_budget_s": 1000.0,
          **cfg_kw}
    cfg = JobConfig(run_id=f"task029-{name}", **kw)
    sup = LoopSupervisor(cfg, run, workspace)
    sup._approach = 1
    return sup, run, workspace


def _events(run: RunDir, type_: str) -> list[dict]:
    path = run.root / "events.jsonl"
    if not path.exists():
        return []
    events = [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
    return [e for e in events if e.get("type") == type_]


def _ok(text: str) -> IterationResult:
    r = IterationResult(exit_code=0)
    r.final_text = text
    r.duration_s = 1.0
    r.usage = {"input": 1, "output": 1, "totalTokens": 2}
    return r


class _CommittingWorker:
    """A worker iteration that makes a REAL commit in the workspace before it
    returns -- the production shape of "the commits this run created", landing
    strictly between `_step_worker`'s `head_before` and `head_after` reads.

    Commits `--no-verify` (task 031, PRD requirement I.1): since the very
    same `_install_commit_scan_push_gate` call this class's own tests drive
    through `_step_worker` now also installs the `commit-msg`/`pre-commit`
    LOCAL hooks, a synthetic leak committed the plain way would be refused
    right here rather than reaching git history at all -- which is a real
    property (I.1 catches it earlier), but not the one THIS module tests
    (the task-boundary scan, I.2, which is exactly the layer that survives
    `--no-verify` and is meant to be exercised on a commit that already
    exists). `tests/test_commit_hooks.py` is where the local hook's own
    interception is pinned."""

    def __init__(self, workspace: Path, name: str, content: str, message: str,
                 final_text: str):
        self.workspace = workspace
        self.name = name
        self.content = content
        self.message = message
        self.final_text = final_text
        self.calls = 0
        self.sha: str | None = None

    def interrupt(self) -> bool:
        return False

    async def run(self, prompt, transcript, **kw) -> IterationResult:
        if self.calls == 0:
            self.sha = _commit(self.workspace, self.name, self.content,
                               self.message, no_verify=True)
        self.calls += 1
        return _ok(self.final_text)


# ---------------------------------------------------------------------------
# The engine boundary, driven through the REAL production call site
# (`LoopSupervisor._step_worker`): a worker iteration that commits a leak.
# ---------------------------------------------------------------------------

def test_a_real_worker_iterations_leaking_commit_is_caught_at_the_task_boundary(
        tmp_path, live_synthetic_map):
    sup, run, workspace = _sup(tmp_path, "step-worker")
    _init_repo(workspace)
    sup.runner = _CommittingWorker(  # type: ignore[assignment]
        workspace, "diagnostics.log",
        f"connection ok, token={SYNTHETIC_VALUE}\n",
        "diagnostics: capture what the retry saw",
        json.dumps({"verdict": "no_verdict"}))

    asyncio.run(sup._step_worker())

    hits = _events(run, LoopSupervisor.COMMIT_SECRET_SCAN_EVENT)
    assert len(hits) == 1, "the engine's task boundary never scanned the commit"
    assert hits[0]["variable"] == SYNTHETIC_NAME
    assert hits[0]["part"] == "diff"
    assert hits[0]["sha"] == sup.runner.sha
    assert hits[0]["pushed"] is False
    recorded = sup.run.read_status().get(
        LoopSupervisor.COMMIT_SECRET_SCAN_STATUS_KEY)
    assert recorded is not None, "no commitSecretScanHit recorded in status.json"
    assert recorded["variable"] == SYNTHETIC_NAME
    # The whole event/status record, serialised, never carries the value.
    assert SYNTHETIC_VALUE not in json.dumps(hits[0])
    assert SYNTHETIC_VALUE not in json.dumps(recorded)


def test_on_a_hit_the_task_is_faulted_and_the_operator_pause_is_raised(
        tmp_path, live_synthetic_map):
    """Task 030 (PRD requirement I.3, #210): the three observables a single
    synthetic hit must produce TOGETHER -- the commit refused (I.2's own
    deliverable), the ASSIGNED task faulted straight to `failed`, and the
    run's `operator_input_needed` pause raised -- with no push and no
    silent retry: only one worker iteration ever ran, despite the worker's
    own report on that same iteration claiming the task `"complete"`.
    """
    sup, run, workspace = _sup(tmp_path, "fault-and-pause")
    _init_repo(workspace)
    sup.runner = _CommittingWorker(  # type: ignore[assignment]
        workspace, "diagnostics.log",
        f"connection ok, token={SYNTHETIC_VALUE}\n",
        "diagnostics: capture what the retry saw",
        json.dumps({"verdict": "complete", "task_id": "029t"}))

    asyncio.run(sup._step_worker())

    # (a) the commit is refused: the hit is recorded and nothing pushed.
    hits = _events(run, LoopSupervisor.COMMIT_SECRET_SCAN_EVENT)
    assert len(hits) == 1
    assert hits[0]["pushed"] is False

    # (b) the assigned task is faulted to `failed` -- never left
    # `in-progress` and never moved to `completed` by the worker's own
    # `"complete"` verdict, reported on this exact same iteration.
    tasks = run.read_tasks()["tasks"]
    task = next(t for t in tasks if t["id"] == "029t")
    assert task["status"] == "failed"

    # (c) the run's operator_input_needed pause is raised.
    status = run.read_status()
    # v0.36 F.6/C.5: a secret in a commit parks in `awaiting_input` with a
    # `secret` question (never `paused`); `ralphctl answer --secret-handled`
    # releases it once the commit scan of the range is clean.
    assert status.get("state") == "awaiting_input"
    assert status.get("pauseReason") == "commit_secret"
    assert status["inputQuestion"]["kind"] == "secret"
    assert status["inputQuestion"]["expiresAt"] is None

    # No push, and no silent retry loop: exactly one worker iteration ran.
    assert sup.runner.calls == 1
    assert SYNTHETIC_VALUE not in json.dumps(status)


def test_a_real_worker_iterations_clean_commit_leaves_the_boundary_silent(
        tmp_path, live_synthetic_map):
    sup, run, workspace = _sup(tmp_path, "step-worker-clean")
    _init_repo(workspace)
    sup.runner = _CommittingWorker(  # type: ignore[assignment]
        workspace, "notes.md", "nothing secret here\n",
        "docs: write a note", json.dumps({"verdict": "no_verdict"}))

    asyncio.run(sup._step_worker())

    assert _events(run, LoopSupervisor.COMMIT_SECRET_SCAN_EVENT) == []
    assert sup.run.read_status().get(
        LoopSupervisor.COMMIT_SECRET_SCAN_STATUS_KEY) is None


# ---------------------------------------------------------------------------
# The two hits the criteria name, at the engine boundary: a commit MESSAGE and
# a staged (then committed) DIFF.
# ---------------------------------------------------------------------------

def test_the_boundary_catches_a_map_value_in_a_commit_message(
        tmp_path, live_synthetic_map):
    sup, _run, workspace = _sup(tmp_path, "message-hit")
    base = _init_repo(workspace)
    head = _commit(workspace, "notes.txt", "nothing secret in the file\n",
                   f"debug: dumped env, {SYNTHETIC_VALUE} looked fine to me")

    hit = sup._scan_task_boundary_commits(base, head)

    assert hit is not None
    assert hit["part"] == "message"
    assert hit["variable"] == SYNTHETIC_NAME
    assert hit["sha"] == head


def test_the_boundary_catches_a_map_value_in_a_staged_diff(
        tmp_path, live_synthetic_map):
    sup, _run, workspace = _sup(tmp_path, "diff-hit")
    base = _init_repo(workspace)
    # The value lands only in the file content that was staged and committed;
    # the commit message names nothing.
    head = _commit(workspace, "diagnostics.log",
                   f"connection ok, token={SYNTHETIC_VALUE}\n",
                   "diagnostics: capture what the retry saw")

    hit = sup._scan_task_boundary_commits(base, head)

    assert hit is not None
    assert hit["part"] == "diff"
    assert hit["variable"] == SYNTHETIC_NAME
    assert hit["sha"] == head


# ---------------------------------------------------------------------------
# The three corpora that must pass UNFLAGGED, through the engine boundary.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name,filename,content,message", [
    ("shape-talk", "shape-notes.md",
     "Tokens from this provider look like `sk-` followed by 32 hex "
     "characters; they are never printed here.\n",
     "docs: describe the provider's token shape"),
    ("fixture", "tests/fixture_data.py",
     f'SAMPLE_TOKEN = "{TOKEN_SHAPED_BUT_UNKNOWN}"\n',
     "tests: add a synthetic token-shaped fixture value"),
    ("prd", "docs/requirement-i4.md", PRD_I4_TEXT,
     "docs: land requirement I.4's own text"),
])
def test_the_boundary_passes_the_three_named_corpora_unflagged(
        tmp_path, live_synthetic_map, name, filename, content, message):
    sup, run, workspace = _sup(tmp_path, f"unflagged-{name}")
    base = _init_repo(workspace)
    head = _commit(workspace, filename, content, message)

    assert sup._scan_task_boundary_commits(base, head) is None
    assert _events(run, LoopSupervisor.COMMIT_SECRET_SCAN_EVENT) == []
    assert sup.run.read_status().get(
        LoopSupervisor.COMMIT_SECRET_SCAN_STATUS_KEY) is None


# ---------------------------------------------------------------------------
# On a hit the run does not push -- observed as the absence of a push
# subprocess, with the clean case proving the observation is not vacuous.
# ---------------------------------------------------------------------------

def _push_spy():
    """Record every git argv the boundary starts, and never let a real `git
    push` reach a network/remote."""
    calls: list[list[str]] = []
    real_run = subprocess.run

    def _spy(args, **kwargs):
        calls.append([str(a) for a in args])
        if "push" in [str(a) for a in args]:
            return subprocess.CompletedProcess(list(args), 0, "", "")
        return real_run(args, **kwargs)

    return calls, _spy


def test_on_a_hit_the_boundary_starts_no_push_subprocess(
        tmp_path, live_synthetic_map):
    # The engine is configured to own the push here (`workspace_push_remote`),
    # so a push subprocess is exactly what WOULD happen on a clean scan --
    # which is what makes its absence on a hit a real observation.
    sup, run, workspace = _sup(tmp_path, "hit-no-push",
                               workspace_push_remote="origin",
                               workspace_push_branch="main")
    base = _init_repo(workspace)
    head = _commit(workspace, "leak.txt", f"oops: {SYNTHETIC_VALUE}\n",
                   "chore: paste a diagnostic value")
    calls, spy = _push_spy()

    with mock.patch("ralphd.engine.commit_scan.subprocess.run", side_effect=spy):
        hit = sup._scan_task_boundary_commits(base, head)

    assert hit is not None
    assert not any("push" in call for call in calls), (
        "a push subprocess was started despite the hit")
    assert _events(run, LoopSupervisor.COMMIT_SECRET_SCAN_EVENT)[0]["pushed"] is False


def test_on_a_clean_scan_the_boundary_does_push_exactly_once(
        tmp_path, live_synthetic_map):
    sup, _run, workspace = _sup(tmp_path, "clean-push",
                                workspace_push_remote="origin",
                                workspace_push_branch="main")
    base = _init_repo(workspace)
    head = _commit(workspace, "clean.txt", "nothing secret here\n",
                   "chore: clean commit")
    calls, spy = _push_spy()

    with mock.patch("ralphd.engine.commit_scan.subprocess.run", side_effect=spy):
        assert sup._scan_task_boundary_commits(base, head) is None

    pushes = [c for c in calls if "push" in c]
    assert len(pushes) == 1
    assert pushes[0][-2:] == ["origin", "main"]


def test_with_no_push_remote_configured_the_boundary_pushes_nothing_either_way(
        tmp_path, live_synthetic_map):
    """The shipped default (`workspace_push_remote is None`): the WORKER
    pushes its own commit from its own shell, so the engine's boundary only
    ever scans and records -- it starts no push subprocess even on a clean
    scan."""
    sup, _run, workspace = _sup(tmp_path, "no-remote")
    base = _init_repo(workspace)
    head = _commit(workspace, "clean.txt", "nothing secret here\n",
                   "chore: clean commit")
    calls, spy = _push_spy()

    with mock.patch("ralphd.engine.commit_scan.subprocess.run", side_effect=spy):
        assert sup._scan_task_boundary_commits(base, head) is None

    assert JobConfig().workspace_push_remote is None
    assert not any("push" in call for call in calls)


# ---------------------------------------------------------------------------
# The refusal text: the variable NAME only, never the matched value.
# ---------------------------------------------------------------------------

def test_the_boundarys_refusal_names_the_variable_only_and_never_the_value(
        tmp_path, live_synthetic_map):
    sup, run, workspace = _sup(tmp_path, "refusal-text")
    base = _init_repo(workspace)
    head = _commit(workspace, "leak2.txt", f"leaked={SYNTHETIC_VALUE}\n",
                   "chore: another leak")

    assert sup._scan_task_boundary_commits(base, head) is not None

    refusal = sup.run.read_status()[
        LoopSupervisor.COMMIT_SECRET_SCAN_STATUS_KEY]["refusal"]
    assert SYNTHETIC_VALUE not in refusal
    assert SYNTHETIC_NAME in refusal
    # The label's source prefix is stripped too -- the variable NAME only.
    assert "env:" not in refusal
    assert _events(run, LoopSupervisor.COMMIT_SECRET_SCAN_EVENT)[0]["refusal"] == refusal


def test_the_scan_is_controllable_by_one_named_config_field_defaulting_on(
        tmp_path, live_synthetic_map):
    assert JobConfig().commit_secret_scan is True
    sup, run, workspace = _sup(tmp_path, "scan-off", commit_secret_scan=False)
    base = _init_repo(workspace)
    head = _commit(workspace, "leak3.txt", f"leaked={SYNTHETIC_VALUE}\n",
                   "chore: a leak nobody scans for")

    assert sup._scan_task_boundary_commits(base, head) is None
    assert _events(run, LoopSupervisor.COMMIT_SECRET_SCAN_EVENT) == []


def test_the_boundary_uses_the_live_redaction_map_not_a_rebuilt_one(
        tmp_path, live_synthetic_map, monkeypatch):
    """The engine keys on `redact.live_redaction_map()` -- what
    `refresh_redaction_map` made live in THIS process -- not on a fresh
    `build_redaction_map()` of its own: drop the env var WITHOUT refreshing
    and the still-live value is still caught."""
    sup, _run, workspace = _sup(tmp_path, "live-map")
    base = _init_repo(workspace)
    head = _commit(workspace, "leak4.txt", f"leaked={SYNTHETIC_VALUE}\n",
                   "chore: a leak whose env var is already gone")
    monkeypatch.delenv(SYNTHETIC_NAME, raising=False)
    assert SYNTHETIC_VALUE not in commit_scan.redact.build_redaction_map(
        home=tmp_path / "empty-home")

    hit = sup._scan_task_boundary_commits(base, head)

    assert hit is not None
    assert hit["variable"] == SYNTHETIC_NAME


# ---------------------------------------------------------------------------
# "On a hit the run does not push" -- of the RUN, not merely of the engine's
# own push subprocess.
#
# Under the shipped division of labour (`workspace_push_remote is None`) the
# WORKER pushes its own commit from its own shell, DURING the iteration: the
# task-boundary scan above runs only once `_run_worker_iteration` has already
# returned, and this sink is irrevocable, so a gate that guarded the engine's
# own `git push` alone would watch the leak leave over its shoulder. The
# engine therefore installs git's OWN `pre-push` hook -- engine-owned,
# outside the workspace -- before the worker is spawned, running the very
# same scanner. These tests drive the real `_step_worker` against a worker
# that pushes to a local bare remote THIS TEST owns, and assert the leaking
# commit never arrives there.
# ---------------------------------------------------------------------------


@pytest.fixture
def live_synthetic_map_for_subprocesses(monkeypatch, tmp_path):
    """`live_synthetic_map`, plus `HOME` pointed at the same empty scratch
    home -- so the SUBPROCESS the pre-push hook runs in rebuilds a map that
    holds the synthetic value and reads no real `~/.creds/*.env`,
    `~/.git-credentials` or `~/.netrc` either (PRD requirement I.9). The
    hook is a separate process by construction and cannot be handed the
    engine's live map: a hook file or an argv carrying secret VALUES would
    itself be a new sink.
    """
    fake_home = tmp_path / "hook-home"
    fake_home.mkdir()
    monkeypatch.setenv(SYNTHETIC_NAME, SYNTHETIC_VALUE)
    monkeypatch.setenv("HOME", str(fake_home))
    redact.refresh_redaction_map(home=fake_home)
    assert redact.live_redaction_map().get(SYNTHETIC_VALUE) == f"env:{SYNTHETIC_NAME}"
    try:
        yield fake_home
    finally:
        monkeypatch.delenv(SYNTHETIC_NAME, raising=False)
        redact.refresh_redaction_map(home=fake_home)


def _bare_remote(workspace: Path, path: Path) -> str:
    """A bare remote THIS TEST owns (a local directory -- no network, no
    credential), wired as `origin` and already holding the workspace's
    pre-iteration `main`."""
    subprocess.run(["git", "init", "-q", "--bare", str(path)],
                   check=True, capture_output=True)
    # `git init`'s default branch name varies by git version/config; the
    # worker below pushes `main`, as this repository's own workers do.
    _git(workspace, "branch", "-M", "main")
    _git(workspace, "remote", "add", "origin", str(path))
    _git(workspace, "push", "-q", "origin", "main")
    return str(path)


def _remote_main(remote: str) -> str:
    """The sha `main` points at ON THE REMOTE, or `""` when the remote has
    no such ref at all."""
    out = subprocess.run(
        ["git", "-C", remote, "rev-parse", "-q", "--verify", "refs/heads/main"],
        capture_output=True, text=True).stdout.strip()
    return out


class _CommittingPushingWorker(_CommittingWorker):
    """The production shape of a worker iteration under the shipped config:
    it commits AND pushes from its own shell, before it returns -- so the
    push is attempted strictly inside the iteration, long before the task
    boundary reads `head_after`."""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.push_returncode: int | None = None
        self.push_stderr = ""

    async def run(self, prompt, transcript, **kw) -> IterationResult:
        if self.calls == 0:
            self.sha = _commit(self.workspace, self.name, self.content,
                               self.message, no_verify=True)
            pushed = subprocess.run(
                ["git", "-C", str(self.workspace), "push", "origin", "main"],
                capture_output=True, text=True)
            self.push_returncode = pushed.returncode
            self.push_stderr = pushed.stderr
        self.calls += 1
        return _ok(self.final_text)


def test_a_worker_shells_push_of_a_leaking_commit_never_reaches_the_remote(
        tmp_path, live_synthetic_map_for_subprocesses):
    sup, run, workspace = _sup(tmp_path, "worker-push-hit")
    seed = _init_repo(workspace)
    remote = _bare_remote(workspace, tmp_path / "worker-push-hit" / "remote.git")
    assert _remote_main(remote) == seed
    sup.runner = _CommittingPushingWorker(  # type: ignore[assignment]
        workspace, "diagnostics.log",
        f"connection ok, token={SYNTHETIC_VALUE}\n",
        "diagnostics: capture what the retry saw",
        json.dumps({"verdict": "no_verdict"}))

    asyncio.run(sup._step_worker())

    # THE deliverable: the leaking commit is not on the remote, and the push
    # the worker attempted from its own shell failed.
    assert _remote_main(remote) == seed, (
        "the leaking commit reached the remote before the task boundary ran")
    assert sup.runner.push_returncode != 0
    assert SYNTHETIC_NAME in sup.runner.push_stderr
    assert SYNTHETIC_VALUE not in sup.runner.push_stderr
    # ...and the authoritative layer recorded it anyway, naming the variable.
    hits = _events(run, LoopSupervisor.COMMIT_SECRET_SCAN_EVENT)
    assert len(hits) == 1 and hits[0]["variable"] == SYNTHETIC_NAME
    assert SYNTHETIC_VALUE not in json.dumps(hits[0])


def test_a_worker_shells_push_of_a_clean_commit_does_reach_the_remote(
        tmp_path, live_synthetic_map_for_subprocesses):
    """Non-vacuity for the test above: the same worker, the same gate, a
    commit with no map value in it -- and the push goes through."""
    sup, run, workspace = _sup(tmp_path, "worker-push-clean")
    seed = _init_repo(workspace)
    remote = _bare_remote(workspace, tmp_path / "worker-push-clean" / "remote.git")
    sup.runner = _CommittingPushingWorker(  # type: ignore[assignment]
        workspace, "diagnostics.log",
        f"connection ok, token shaped like {TOKEN_SHAPED_BUT_UNKNOWN}\n",
        "diagnostics: name the variable, not its value",
        json.dumps({"verdict": "no_verdict"}))

    asyncio.run(sup._step_worker())

    assert sup.runner.push_returncode == 0, sup.runner.push_stderr
    assert _remote_main(remote) == sup.runner.sha != seed
    assert _events(run, LoopSupervisor.COMMIT_SECRET_SCAN_EVENT) == []


class _CommittingPushingWorkerStrippedEnv(_CommittingWorker):
    """The same production push shape as `_CommittingPushingWorker`, except
    the `git push` subprocess's own environment no longer carries the
    secret's env var -- e.g. it was already forwarded/consumed elsewhere in
    the worker's own shell session, or simply never present in that
    particular shell -- while the value is still perfectly live in the
    ENGINE's own process (`redact.live_redaction_map()`). Task cure-01-01
    (PRD requirement I.2, DoD 9): the authoritative no-push bound must not
    depend on the pushing process's own environment, only on what the
    engine itself already knows.
    """

    def __init__(self, *args, drop_env_name: str, **kw):
        super().__init__(*args, **kw)
        self.drop_env_name = drop_env_name
        self.push_returncode: int | None = None
        self.push_stderr = ""

    async def run(self, prompt, transcript, **kw) -> IterationResult:
        if self.calls == 0:
            self.sha = _commit(self.workspace, self.name, self.content,
                               self.message, no_verify=True)
            env = os.environ.copy()
            env.pop(self.drop_env_name, None)
            pushed = subprocess.run(
                ["git", "-C", str(self.workspace), "push", "origin", "main"],
                env=env, capture_output=True, text=True)
            self.push_returncode = pushed.returncode
            self.push_stderr = pushed.stderr
        self.calls += 1
        return _ok(self.final_text)


def test_a_worker_shells_push_survives_a_stripped_push_time_environment(
        tmp_path, live_synthetic_map_for_subprocesses):
    """Task cure-01-01 (PRD requirement I.2, DoD 9): the authoritative
    no-push bound holds even when the worker's own push-time shell no
    longer carries the secret's env var -- exactly the gap a hook process
    that only rebuilds `redact.build_redaction_map()` from ITS OWN
    (inherited) environment would miss, since that process is a child of
    whatever environment the triggering `git push` was given, not the
    engine's. The pre-push hook must still refuse using the engine's own
    install-time snapshot of its live map.
    """
    sup, run, workspace = _sup(tmp_path, "worker-push-stripped-env")
    seed = _init_repo(workspace)
    remote = _bare_remote(
        workspace, tmp_path / "worker-push-stripped-env" / "remote.git")
    assert _remote_main(remote) == seed
    sup.runner = _CommittingPushingWorkerStrippedEnv(  # type: ignore[assignment]
        workspace, "diagnostics.log",
        f"connection ok, token={SYNTHETIC_VALUE}\n",
        "diagnostics: capture what the retry saw",
        json.dumps({"verdict": "no_verdict"}), drop_env_name=SYNTHETIC_NAME)

    asyncio.run(sup._step_worker())

    # THE deliverable: even with the secret's env var stripped from the
    # push-time environment, the leaking commit never reaches the remote.
    assert _remote_main(remote) == seed, (
        "the leaking commit reached the remote despite the push-time "
        "environment no longer carrying the secret's own env var")
    assert sup.runner.push_returncode != 0
    assert SYNTHETIC_NAME in sup.runner.push_stderr
    assert SYNTHETIC_VALUE not in sup.runner.push_stderr
    hits = _events(run, LoopSupervisor.COMMIT_SECRET_SCAN_EVENT)
    assert len(hits) == 1 and hits[0]["variable"] == SYNTHETIC_NAME
    assert SYNTHETIC_VALUE not in json.dumps(hits[0])


def test_the_push_gate_is_engine_owned_and_lives_outside_the_workspace(
        tmp_path, live_synthetic_map):
    """A hook the worker can edit is not a bound: the hooks path is in the
    RUN directory, and neither it nor the hook file is group- or
    world-writable."""
    sup, run, workspace = _sup(tmp_path, "gate-ownership")
    _init_repo(workspace)

    hook = sup._install_commit_scan_push_gate(_head(workspace))

    assert hook is not None and hook.is_file()
    hooks_dir = hook.parent
    assert hooks_dir == run.root / LoopSupervisor.COMMIT_SCAN_HOOKS_DIRNAME
    assert workspace not in hooks_dir.parents and hooks_dir != workspace
    configured = subprocess.run(
        ["git", "-C", str(workspace), "config", "core.hooksPath"],
        capture_output=True, text=True, check=True).stdout.strip()
    assert Path(configured) == hooks_dir
    assert hook.stat().st_mode & 0o022 == 0, "the hook is writable by others"
    assert hook.stat().st_mode & 0o111, "the hook is not executable"
    assert hooks_dir.stat().st_mode & 0o022 == 0, "the hooks dir is writable by others"
    # The hook file itself never carries a secret VALUE -- it rebuilds the
    # map in its own process instead.
    assert SYNTHETIC_VALUE not in hook.read_text()


def test_the_push_gates_own_refusal_names_the_variable_only_and_never_the_value(
        tmp_path, live_synthetic_map_for_subprocesses):
    sup, _run, workspace = _sup(tmp_path, "gate-refusal")
    base = _init_repo(workspace)
    head = _commit(workspace, "leak.txt", f"leaked={SYNTHETIC_VALUE}\n",
                   "chore: a leak the hook itself must refuse")
    hook = sup._install_commit_scan_push_gate(base)
    assert hook is not None

    ran = subprocess.run(
        [str(hook), "origin", "/dev/null"], cwd=str(workspace),
        input=f"refs/heads/main {head} refs/heads/main {'0' * 40}\n",
        capture_output=True, text=True)

    assert ran.returncode == 1, "the hook did not refuse the push"
    assert SYNTHETIC_NAME in ran.stderr
    assert SYNTHETIC_VALUE not in ran.stderr
    assert SYNTHETIC_VALUE not in ran.stdout


def test_the_push_gate_follows_the_same_config_field_as_the_scan(
        tmp_path, live_synthetic_map):
    sup, _run, workspace = _sup(tmp_path, "gate-off", commit_secret_scan=False)
    _init_repo(workspace)

    assert sup._install_commit_scan_push_gate(_head(workspace)) is None
    assert subprocess.run(
        ["git", "-C", str(workspace), "config", "core.hooksPath"],
        capture_output=True, text=True).returncode != 0


def test_the_push_gate_scans_a_pushed_range_and_skips_a_ref_deletion(
        tmp_path, live_synthetic_map):
    """`gate_push_refs` reads git's own pre-push stdin shape. A deletion (an
    all-zero LOCAL sha) transfers no objects, so there is nothing to scan."""
    workspace = tmp_path / "gate-refs"
    base = _init_repo(workspace)
    head = _commit(workspace, "leak.txt", f"leaked={SYNTHETIC_VALUE}\n",
                   "chore: a leak in the range being pushed")
    secrets = redact.live_redaction_map()
    zero = "0" * 40

    hit = commit_scan.gate_push_refs(
        workspace, [f"refs/heads/main {head} refs/heads/main {base}"],
        secrets=secrets)
    assert hit is not None and hit["variable"] == SYNTHETIC_NAME

    assert commit_scan.gate_push_refs(
        workspace, [f"(delete) {zero} refs/heads/main {head}"],
        secrets=secrets) is None
    # No usable remote sha and no recorded boundary base: the pushed TIP is
    # still scanned (and history the wave may not touch is not).
    assert commit_scan.gate_push_refs(
        workspace, [f"refs/heads/main {head} refs/heads/main {zero}"],
        secrets=secrets) is not None


# ---------------------------------------------------------------------------
# Task cure-01-02 (PRD requirement I.1, DoD 9, #210 -- review finding R2):
# the hooks directory itself is now behind the uid boundary, not merely
# inside the run dir with no-write-bit files. The docker-tier proof of the
# real denial lives in `tests/test_commit_scan_hooks_docker.py`; what is
# provable here, with no real boundary available, is the WIRING -- that
# `_install_commit_scan_push_gate` reaches for the protected directory and
# performs the write inside `privsep.root_for_write()` whenever
# `privsep.separated()` says there is a boundary to use, and keeps the
# pre-existing run-dir behaviour byte-for-byte otherwise (already pinned
# above by `test_the_push_gate_is_engine_owned_and_lives_outside_the_workspace`).
# ---------------------------------------------------------------------------

def test_the_push_gate_uses_the_protected_hooks_dir_and_root_for_write_when_separated(
        tmp_path, live_synthetic_map, monkeypatch):
    sup, _run, workspace = _sup(tmp_path, "gate-separated")
    _init_repo(workspace)
    protected = tmp_path / "protected-hooks"
    monkeypatch.setattr(privsep, "separated", lambda: True)
    monkeypatch.setattr(privsep, "commit_scan_hooks_dir", lambda: protected)
    calls: list[int] = []

    @contextlib.contextmanager
    def spy():
        # A real elevation needs genuine root (`os.setresuid(0, 0, 0)`),
        # which this unprivileged test process cannot perform -- that
        # actual denial/grant is `tests/test_commit_scan_hooks_docker.py`'s
        # job, against a real container. What is provable here is only
        # that the CALL happens: the write path reaches for elevation
        # whenever `separated()` says there is a boundary, rather than
        # skipping straight to an unelevated write the way the pre-fix
        # code did.
        calls.append(1)
        yield True

    monkeypatch.setattr(privsep, "root_for_write", spy)

    hook = sup._install_commit_scan_push_gate(_head(workspace))

    assert hook is not None, "install failed once wired at the protected path"
    assert hook.parent == protected, (
        "the push gate did not use privsep.commit_scan_hooks_dir() even "
        "though privsep.separated() reported a real boundary")
    assert calls, (
        "_install_commit_scan_push_gate never entered privsep.root_for_write() "
        "-- the write would run at the engine's own effective (agent) uid "
        "even under a real boundary, exactly review's R2 finding")


def test_the_push_gate_still_uses_the_run_dir_when_not_separated(
        tmp_path, live_synthetic_map, monkeypatch):
    """The documented degrade, pinned explicitly: with no boundary claimed
    (`privsep.separated()` False, the ordinary unprivileged test posture),
    the destination is unchanged from before this task."""
    sup, run, workspace = _sup(tmp_path, "gate-unseparated")
    _init_repo(workspace)
    monkeypatch.setattr(privsep, "separated", lambda: False)

    hook = sup._install_commit_scan_push_gate(_head(workspace))

    assert hook is not None
    assert hook.parent == run.root / LoopSupervisor.COMMIT_SCAN_HOOKS_DIRNAME


def test_the_keyed_hash_snapshot_files_are_agent_readable_not_writable(
        tmp_path, live_synthetic_map):
    """Task cure-01-02: under the uid boundary these two files are
    root-owned, but the `pre-push` hook process that reads them back runs
    at the AGENT uid -- so they must stay world-readable (0o644), never the
    pre-task-cure-01-02 0o600 that a root-owned copy would deny the agent
    entirely. Read access was never the property under threat; only write
    is, and 0o644 carries no write bit for anyone but the owner."""
    sup, _run, workspace = _sup(tmp_path, "gate-pepper-mode")
    _init_repo(workspace)

    hook = sup._install_commit_scan_push_gate(_head(workspace))

    assert hook is not None
    hooks_dir = hook.parent
    pepper_file = hooks_dir / commit_scan.KNOWN_SECRETS_PEPPER_FILENAME
    digests_file = hooks_dir / commit_scan.KNOWN_SECRETS_FILENAME
    for path in (pepper_file, digests_file):
        assert path.is_file(), path
        mode = path.stat().st_mode & 0o777
        assert mode == 0o644, (path, oct(mode))



def test_the_installed_layout_grants_a_non_owner_read_and_exec_but_never_write(
        tmp_path, live_synthetic_map):
    """Task cure-01-02, requirement I.1/DoD 9: the boundary this task ships
    is *not* "no write bit anywhere" -- the hook has to stay readable and
    executable by the agent uid, because git spawns the hook processes from
    the worker's own `git commit`/`git push` at that uid. What protects it
    is the OTHER-class permission of the root-owned layout: `r-x` on the
    directory and the hook (traverse, list, read, exec) and no `w` on
    either -- and since a directory-entry operation (`unlink`, `rename`,
    `replace`, create) is gated by the PARENT directory's write bit, an
    agent-uid process has no way to reach any entry in it.

    This states the permission CLASSES the installer actually produces,
    rather than only checking `mode & 0o022 == 0` the way the pre-R2 node
    above does; the syscall-level denial at a real second uid is
    `tests/test_commit_scan_hooks_docker.py`'s job."""
    sup, _run, workspace = _sup(tmp_path, "gate-permission-classes")
    _init_repo(workspace)

    hook = sup._install_commit_scan_push_gate(_head(workspace))

    assert hook is not None
    hooks_dir = hook.parent
    dir_other = hooks_dir.stat().st_mode & 0o007
    assert dir_other == 0o5, (
        "the hooks directory must grant a non-owner exactly r-x: without x "
        "the agent cannot reach the hook git is about to run, and with w it "
        f"could unlink or replace every entry in it: {oct(dir_other)}")
    hook_other = hook.stat().st_mode & 0o007
    assert hook_other == 0o5, (
        "the installed hook must grant a non-owner exactly r-x -- read and "
        "execute (git runs it at the agent uid), never write: "
        f"{oct(hook_other)}")
    for name in (commit_scan.KNOWN_SECRETS_PEPPER_FILENAME,
                 commit_scan.KNOWN_SECRETS_FILENAME):
        snapshot_other = (hooks_dir / name).stat().st_mode & 0o007
        assert snapshot_other == 0o4, (
            f"{name} must grant a non-owner read only -- the agent-uid hook "
            f"process reads it back, nothing writes it: {oct(snapshot_other)}")
    # No group-class write either: the agent is not in root's group here, but
    # a group-writable root-owned file would be one `usermod` from a hole.
    for path in (hooks_dir, hook):
        assert path.stat().st_mode & 0o022 == 0, path


def test_install_survives_an_elevated_euid_workspace_owner_mismatch(
        tmp_path, live_synthetic_map, monkeypatch):
    """Task cure-01-01-2 (review finding R2, upheld cure-01-02, #210): the
    real uid boundary runs `install_push_gate` at effective uid 0 (root, via
    `privsep.root_for_write()`) against a workspace the AGENT uid owns --
    the exact mismatch git's own "detected dubious ownership" safety check
    (>= 2.35.2) refuses by default, which is why the real container probe
    (`tests/test_commit_scan_hooks_docker.py`) measured `install_push_gate`
    returning `None` -- gate not installed -- even though every step up to
    the `git config core.hooksPath` write had succeeded.

    This sandbox has no real second uid to reproduce the mismatch with a
    genuinely different file owner, so this pins the DETECTION and its
    consequences directly: with `os.geteuid()` monkeypatched to a value
    that differs from the workspace's real owner (exactly the signal
    `install_push_gate` now reads from the plain filesystem stat, never
    from `privsep.separated()`), the `git config` call must carry
    `-c safe.directory=<workspace>` and the install must still succeed --
    where before this task it would have needed a REAL exception already
    sitting in `safe.directory` to get this far at all."""
    sup, _run, workspace = _sup(tmp_path, "gate-euid-mismatch")
    _init_repo(workspace)
    ws_uid = workspace.stat().st_uid
    real_geteuid = os.geteuid
    monkeypatch.setattr(commit_scan.os, "geteuid", lambda: ws_uid + 1)

    real_run = subprocess.run
    seen_config_cmds: list[list[str]] = []

    def spy_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and "config" in cmd and "core.hooksPath" in cmd:
            seen_config_cmds.append(cmd)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(commit_scan.subprocess, "run", spy_run)

    hook = sup._install_commit_scan_push_gate(_head(workspace))

    assert real_geteuid() == os.getuid(), "the real process euid must be untouched"
    assert hook is not None, (
        "install_push_gate returned None under a detected euid/owner "
        "mismatch -- the safe.directory exception this task adds did not "
        "reach the git config call")
    assert seen_config_cmds, "the config call was never observed by the spy"
    cmd = seen_config_cmds[0]
    assert "-c" in cmd and f"safe.directory={workspace}" in cmd, (
        "the config write did not carry the per-invocation safe.directory "
        f"exception for the mismatched workspace: {cmd}")


def test_a_real_agent_uid_probe_cannot_plant_or_replace_the_protected_hooks_entry():
    """Task cure-01-02, requirement I.1/DoD 9: a real uid-boundary probe of
    the containing path, in THIS process, at the agent uid -- no container
    needed, because `privsep.commit_scan_hooks_dir()`'s parent
    (`/var/lib/ralphd`) is already root-owned wherever the engine's uid
    boundary exists, including the job container this suite runs in.

    It proves the half of the finding that mode bits cannot: the
    `commit-scan-hooks` directory ENTRY itself (and any name beside it)
    cannot be created, written, renamed or chmod-ed from the agent uid,
    while listing the parent -- which the agent-uid hook process needs in
    order to reach the hook at all -- still succeeds. The installed hook
    file's own denial, which needs the hooks directory to have actually been
    installed by an elevated engine, is
    `tests/test_commit_scan_hooks_docker.py`'s real-container probe."""
    hooks_dir = privsep.commit_scan_hooks_dir()
    parent = hooks_dir.parent
    if os.getuid() == 0:
        pytest.skip("running as real root: no unprivileged uid to probe from")
    if not parent.is_dir() or parent.stat().st_uid != 0:
        pytest.skip(
            f"{parent} is not a root-owned directory in this environment: "
            "there is no privilege boundary here to measure")

    def denied(fn):
        try:
            fn()
        except PermissionError as exc:
            return errno.errorcode.get(exc.errno, exc.errno)
        except OSError as exc:  # pragma: no cover - any other errno is a fail
            return f"UNEXPECTED:{errno.errorcode.get(exc.errno, exc.errno)}"
        return "SUCCEEDED"

    planted = parent / "commit-scan-hooks-planted-by-the-agent"
    attempts = {
        "mkdir-a-sibling-entry": lambda: planted.mkdir(),
        "create-a-file-beside-the-hooks-dir": lambda: planted.write_text("x"),
        "rename-the-parent-away": lambda: os.rename(
            str(parent), str(parent) + "-moved-by-the-agent"),
        "chmod-the-parent-open": lambda: os.chmod(str(parent), 0o777),
    }
    results = {name: denied(fn) for name, fn in attempts.items()}

    for name, got in results.items():
        assert got in ("EACCES", "EPERM"), (
            f"{name} was not refused at the agent uid (uid={os.getuid()}): the "
            "hooks directory entry is reachable from the workspace side, "
            f"which is exactly review finding R2: {results}")
    assert not planted.exists(), results
    # ...and the read side the gate itself depends on still works.
    os.listdir(str(parent))
    assert parent.stat().st_mode & 0o007 == 0o5, oct(parent.stat().st_mode)


# ---------------------------------------------------------------------------
# C.4: a git read that outlives its bound (`subprocess.TimeoutExpired`) takes
# the same fail-open path as an `OSError`, with one warning, never an engine
# crash.
# ---------------------------------------------------------------------------

def _git_timeout_stub(real_run, *, allow: frozenset[str] = frozenset(),
                      calls: list[list[str]] | None = None):
    """A `subprocess.run` that raises `TimeoutExpired` for every `git`
    invocation whose subcommand is not in `allow`, and passes everything else
    through. Subcommand = the first argument after `-C <dir>` (and any
    `-c <k=v>` pairs)."""
    def _stub(args, **kwargs):
        argv = [str(a) for a in args]
        if argv and argv[0] == "git":
            rest = argv[1:]
            while rest and rest[0] in ("-C", "-c"):
                rest = rest[2:]
            if calls is not None:
                calls.append(rest)
            if not rest or rest[0] not in allow:
                raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 0))
        return real_run(args, **kwargs)
    return _stub


def test_git_timeout_bound_is_still_thirty_seconds():
    assert commit_scan._GIT_TIMEOUT_S == 30


def test_run_git_returns_none_on_timeout_exactly_as_on_oserror(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    with mock.patch("ralphd.engine.commit_scan.subprocess.run",
                    side_effect=subprocess.TimeoutExpired(["git"], 30)):
        assert commit_scan._run_git(ws, "log", warn=lambda _r: None) is None
    with mock.patch("ralphd.engine.commit_scan.subprocess.run",
                    side_effect=OSError("no git")):
        assert commit_scan._run_git(ws, "log") is None


def test_commit_scan_readers_return_their_read_failure_value_on_timeout(tmp_path):
    ws = tmp_path / "ws"
    base = _init_repo(ws)
    head = _commit(ws, "a.txt", "a\n", "add a")
    warnings: list[dict] = []
    stub = _git_timeout_stub(subprocess.run)

    with mock.patch("ralphd.engine.commit_scan.subprocess.run", side_effect=stub):
        assert commit_scan.commits_between(
            ws, base, head, warn=warnings.append) == []
        assert commit_scan.commit_message(
            ws, head, warn=warnings.append) == ""
        assert commit_scan.commit_diff(ws, head, warn=warnings.append) == ""

    assert [(w["subcommand"], w["ref"]) for w in warnings] == [
        ("log", f"{base}..{head}"), ("log", head), ("show", head)]
    assert all(w["timeoutS"] == 30 for w in warnings)
    assert all(w["command"][0] == "git" for w in warnings)


def test_a_timeout_without_a_warning_sink_is_logged_not_raised(tmp_path, caplog):
    ws = tmp_path / "ws"
    _init_repo(ws)
    with mock.patch("ralphd.engine.commit_scan.subprocess.run",
                    side_effect=_git_timeout_stub(subprocess.run)):
        with caplog.at_level("WARNING", logger="ralphd.commit_scan"):
            assert commit_scan.commit_message(ws, "deadbeef") == ""
    assert len([r for r in caplog.records
                if r.name == "ralphd.commit_scan"]) == 1


def test_the_boundary_scan_fails_open_on_a_timeout_with_one_warning_event(
        tmp_path, live_synthetic_map):
    sup, run, workspace = _sup(tmp_path, "timeout-scan")
    base = _init_repo(workspace)
    head = _commit(workspace, "leak.txt", f"oops: {SYNTHETIC_VALUE}\n",
                   "chore: paste a diagnostic value")

    with mock.patch("ralphd.engine.commit_scan.subprocess.run",
                    side_effect=_git_timeout_stub(subprocess.run)):
        assert sup._scan_task_boundary_commits(base, head) is None

    warned = _events(run, LoopSupervisor.GIT_TIMEOUT_EVENT)
    assert len(warned) == 1
    assert warned[0]["level"] == "warning"
    assert warned[0]["subcommand"] == "log"
    assert warned[0]["ref"] == f"{base}..{head}"
    assert _events(run, LoopSupervisor.COMMIT_SECRET_SCAN_EVENT) == []


def test_the_push_gates_caller_fails_open_on_scan_and_push_timeouts(
        tmp_path, live_synthetic_map):
    sup, run, workspace = _sup(tmp_path, "timeout-push",
                               workspace_push_remote="origin",
                               workspace_push_branch="main")
    base = _init_repo(workspace)
    head = _commit(workspace, "clean.txt", "nothing secret here\n",
                   "chore: clean commit")

    with mock.patch("ralphd.engine.commit_scan.subprocess.run",
                    side_effect=_git_timeout_stub(subprocess.run)):
        assert sup._scan_task_boundary_commits(base, head) is None

    warned = _events(run, LoopSupervisor.GIT_TIMEOUT_EVENT)
    assert [w["subcommand"] for w in warned] == ["log", "push"]
    assert warned[1]["ref"] == head


def test_push_if_clean_reports_an_unpushed_result_on_a_push_timeout(tmp_path):
    ws = tmp_path / "ws"
    base = _init_repo(ws)
    head = _commit(ws, "clean.txt", "nothing secret here\n", "chore: clean")
    warnings: list[dict] = []
    with mock.patch("ralphd.engine.commit_scan.subprocess.run",
                    side_effect=_git_timeout_stub(subprocess.run,
                                                  allow=frozenset({"log", "show"}))):
        result = commit_scan.push_if_clean(
            ws, base, head, secrets={SYNTHETIC_VALUE: f"env:{SYNTHETIC_NAME}"}, warn=warnings.append)
    assert result == (False, None, None)
    assert [w["subcommand"] for w in warnings] == ["push"]


# An invented credential in a credential-bearing push remote: the push
# timeout's warning names the subcommand and the sha, never the credential.
_REMOTE_USER = "fixture-agent"
_REMOTE_PASSWORD = "pw-c4-not-a-real-secret-7f3a9d"
_CREDENTIAL_REMOTE = (
    f"https://{_REMOTE_USER}:{_REMOTE_PASSWORD}@example.invalid/repo.git")


def test_a_push_timeout_never_records_the_remote_urls_credential(
        tmp_path, live_synthetic_map):
    sup, run, workspace = _sup(tmp_path, "timeout-push-cred",
                               workspace_push_remote=_CREDENTIAL_REMOTE,
                               workspace_push_branch="main")
    base = _init_repo(workspace)
    head = _commit(workspace, "clean.txt", "nothing secret here\n",
                   "chore: clean commit")

    with mock.patch("ralphd.engine.commit_scan.subprocess.run",
                    side_effect=_git_timeout_stub(
                        subprocess.run, allow=frozenset({"log", "show"}))):
        assert sup._scan_task_boundary_commits(base, head) is None

    warned = _events(run, LoopSupervisor.GIT_TIMEOUT_EVENT)
    assert len(warned) == 1
    assert warned[0]["subcommand"] == "push"
    assert warned[0]["ref"] == head
    assert warned[0]["command"] == [
        "git", "push", "https://***@example.invalid/repo.git", "main"]
    persisted = (run.root / "events.jsonl").read_text()
    assert _REMOTE_PASSWORD not in persisted
    assert f"{_REMOTE_USER}:" not in persisted


def test_push_if_clean_masks_a_url_credential_and_known_secrets_on_timeout(
        tmp_path):
    ws = tmp_path / "ws"
    base = _init_repo(ws)
    head = _commit(ws, "clean.txt", "nothing secret here\n", "chore: clean")
    warnings: list[dict] = []
    with mock.patch("ralphd.engine.commit_scan.subprocess.run",
                    side_effect=_git_timeout_stub(
                        subprocess.run, allow=frozenset({"log", "show"}))):
        result = commit_scan.push_if_clean(
            ws, base, head, secrets={SYNTHETIC_VALUE: f"env:{SYNTHETIC_NAME}"},
            remote=_CREDENTIAL_REMOTE, branch=f"br-{SYNTHETIC_VALUE}",
            warn=warnings.append)
    assert result == (False, None, None)
    assert len(warnings) == 1
    recorded = json.dumps(warnings[0])
    assert _REMOTE_PASSWORD not in recorded
    assert SYNTHETIC_VALUE not in recorded
    assert warnings[0]["command"][:3] == [
        "git", "push", "https://***@example.invalid/repo.git"]
    assert warnings[0]["ref"] == head


def test_redact_git_args_leaves_credential_free_arguments_unchanged():
    args = ["push", "origin", "main", "https://example.invalid/r.git",
            "a1b2c3..d4e5f6"]
    assert commit_scan.redact_git_args(args) == args
    assert commit_scan.redact_git_args(
        ["fetch", "ssh://git@example.invalid/r.git"]) == [
        "fetch", "ssh://***@example.invalid/r.git"]


def test_workspace_head_sha_and_diff_paths_return_none_on_a_timeout(
        tmp_path):
    sup, run, workspace = _sup(tmp_path, "timeout-readers")
    base = _init_repo(workspace)
    head = _commit(workspace, "a.txt", "a\n", "add a")

    with mock.patch("ralphd.engine.loop.subprocess.run",
                    side_effect=_git_timeout_stub(subprocess.run)):
        assert sup._workspace_head_sha() is None
        assert sup._workspace_diff_paths(base, head) is None

    warned = _events(run, LoopSupervisor.GIT_TIMEOUT_EVENT)
    assert [(w["subcommand"], w["ref"]) for w in warned] == [
        ("rev-parse", None), ("diff", f"{base}..{head}")]
    # the same reads are healthy without the stub: the None above is the
    # timeout's doing, not a broken fixture.
    assert sup._workspace_head_sha() == head
    assert sup._workspace_diff_paths(base, head) == ["a.txt"]


def test_the_worker_step_completes_when_the_commit_scan_times_out(
        tmp_path, live_synthetic_map):
    sup, run, workspace = _sup(tmp_path, "timeout-step")
    _init_repo(workspace)
    real_run = subprocess.run
    sup.runner = _CommittingWorker(  # type: ignore[assignment]
        workspace, "notes.md", "nothing secret here\n",
        "docs: write a note", json.dumps({"verdict": "no_verdict"}))
    calls: list[list[str]] = []
    # `rev-parse` (the boundary's head reads) and the worker's own
    # add/commit succeed; every other git read the engine takes times out.
    stub = _git_timeout_stub(
        real_run, allow=frozenset({"rev-parse", "add", "commit"}), calls=calls)

    with mock.patch("ralphd.engine.commit_scan.subprocess.run", side_effect=stub):
        asyncio.run(sup._step_worker())

    assert sup.runner.calls == 1
    assert any(c and c[0] == "log" for c in calls), "the scan never ran"
    warned = _events(run, LoopSupervisor.GIT_TIMEOUT_EVENT)
    assert [w["subcommand"] for w in warned if w["subcommand"] == "log"]
    assert _events(run, LoopSupervisor.COMMIT_SECRET_SCAN_EVENT) == []
    assert sup.run.read_status().get("state") != "failed"
