"""The product is unchanged (PRD K.2): outside `src/ralphd/testing/`, the only non-test `src/` files the
branch changes against `origin/main` are the ones this module's ALLOWLIST names, each with the reason
it may change. The check is proven over planted path lists and a planted git history, and runs over
this checkout's own branch against its `origin/main`. It never skips: a checkout without `origin/main`
fails the live check, and every CI lane's clone carries that ref (`ci/jenkins-lane.sh` fetches it)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]

# The non-test src/ files the branch may change, and why. A new entry needs a reason that is not a
# new behaviour: the product's only behaviour changes are F.1 (runner.py cleanup) and F.2 (the
# engine API's port reporting), plus the version and E.3's `--no-detach` follower fix.
ALLOWLIST: dict[str, str] = {
    "src/ralphd/__init__.py": "the version file (G)",
    "src/ralphd/engine/runner.py": "F.1: the cleanup never signals the caller's own process group",
    "src/ralphd/engine/main.py": "F.2: the API binds port 0 on request and writes `api.port`",
    "src/ralphd/cli/main.py": ("E.3: `start --no-detach` keeps retrying the event stream while "
                               "the job container runs, so a slow API bind no longer ends it "
                               "with exit 1 on a job that later verifies"),
    "src/ralphd/ambient_home_allowlist.py": ("two reasoned entries for the scripted pi body that "
                                             "moved under src/ralphd/testing/: a table a guard "
                                             "reads, not behaviour"),
}

TESTING_PREFIX = "src/ralphd/testing/"


def unexpected(changed: list[str]) -> list[str]:
    """The changed paths under src/ that are neither under src/ralphd/testing/ nor allowlisted."""
    return sorted(p for p in changed
                  if p.startswith("src/") and not p.startswith(TESTING_PREFIX) and p not in ALLOWLIST)


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env,
                          check=check)


BASE_REF = "origin/main"


class MissingBase(AssertionError):
    """The checkout has no ref to compare the branch against, so the live check cannot run."""


def require_base(root: Path, base: str = BASE_REF) -> str:
    """`base` if `root` is a git checkout that has it, else MissingBase (never a skip)."""
    found = _git(root, "rev-parse", "--verify", "-q", f"{base}^{{commit}}", check=False)
    if found.returncode != 0:
        raise MissingBase(
            f"{root} has no {base} to compare the branch against, so the product-unchanged guard "
            f"(PRD K.2) cannot run: fetch it with `git fetch origin +refs/heads/main:refs/remotes/"
            f"origin/main` (ci/jenkins-lane.sh does this for every CI lane)")
    return base


def branch_changes(root: Path, base: str) -> list[str]:
    """Paths changed since `root`'s HEAD left `base`: committed, staged and unstaged, plus untracked."""
    mb = _git(root, "merge-base", base, "HEAD").stdout.strip()
    paths = set(_git(root, "diff", "--name-only", "--no-renames", mb).stdout.split("\n"))
    paths |= set(_git(root, "ls-files", "--others", "--exclude-standard").stdout.split("\n"))
    return sorted(p for p in paths if p)


def _repo(tmp_path: Path, changed: dict[str, str]) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("x\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "switch", "-q", "-c", "work")
    for name, text in changed.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "work")
    return repo


def test_every_allowlisted_path_exists_and_is_outside_the_testing_package():
    for path in ALLOWLIST:
        assert (REPO / path).is_file(), path
        assert path.startswith("src/") and not path.startswith(TESTING_PREFIX), path


def test_the_allowlist_names_runner_the_port_reporting_and_the_version_file():
    assert {"src/ralphd/engine/runner.py", "src/ralphd/engine/main.py",
            "src/ralphd/__init__.py"} <= set(ALLOWLIST)


def test_allowlisted_testing_docs_and_test_paths_are_not_flagged():
    changed = ["src/ralphd/engine/runner.py", "src/ralphd/__init__.py",
               "src/ralphd/testing/l2/images.py", "docs/ci.md", "tests/unit/test_x.py",
               "pyproject.toml", "Jenkinsfile"]
    assert unexpected(changed) == []


@pytest.mark.parametrize("extra", [
    "src/ralphd/engine/loop.py",
    "src/ralphd/cli/hub.py",
    "src/ralphd/new_module.py",
    "src/ralphd/testing_not/x.py",
])
def test_a_planted_extra_src_path_is_flagged(extra):
    assert unexpected(["src/ralphd/engine/runner.py", extra]) == [extra]


def test_a_planted_git_history_flags_only_the_extra_product_file(tmp_path):
    repo = _repo(tmp_path, {
        "src/ralphd/engine/runner.py": "a\n",
        "src/ralphd/testing/helper.py": "a\n",
        "src/ralphd/engine/loop.py": "a\n",
        "tests/unit/test_x.py": "a\n",
    })
    assert unexpected(branch_changes(repo, "main")) == ["src/ralphd/engine/loop.py"]


def test_a_planted_unstaged_or_untracked_extra_file_is_flagged_too(tmp_path):
    repo = _repo(tmp_path, {"src/ralphd/engine/runner.py": "a\n"})
    (repo / "src/ralphd/engine/runner.py").write_text("b\n")
    (repo / "src/ralphd/judge.py").write_text("new\n")
    assert unexpected(branch_changes(repo, "main")) == ["src/ralphd/judge.py"]


def test_a_checkout_without_origin_main_fails_instead_of_skipping(tmp_path):
    repo = _repo(tmp_path, {"src/ralphd/engine/loop.py": "a\n"})
    with pytest.raises(MissingBase, match="origin/main"):
        require_base(repo)


def test_a_planted_origin_main_ref_flags_the_extra_product_file(tmp_path):
    repo = _repo(tmp_path, {"src/ralphd/engine/runner.py": "a\n",
                            "src/ralphd/engine/privsep.py": "a\n"})
    _git(repo, "update-ref", "refs/remotes/origin/main", "main")
    base = require_base(repo)
    assert unexpected(branch_changes(repo, base)) == ["src/ralphd/engine/privsep.py"]


def test_this_branch_changes_no_product_file_outside_the_allowlist():
    base = require_base(REPO)
    offenders = unexpected(branch_changes(REPO, base))
    assert offenders == [], (
        "the product is unchanged apart from F (PRD K.2): these non-test src/ files differ from "
        f"origin/main and are not in the guard's ALLOWLIST: {offenders}")
