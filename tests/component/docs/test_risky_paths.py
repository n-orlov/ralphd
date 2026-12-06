"""The risky-path rule (PRD E.5, docs/ci.md "The risky-path rule"): ci/risky-paths lists the globs
whose change needs the full matrix, ci/risky_paths.py reports `full matrix required` on a match
against main, and the Jenkinsfile's last stage runs it. The matching is proven over planted path
lists and a planted git history that match and that do not, and the Jenkinsfile check against planted
bad files."""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
from pathlib import Path

import pytest

from tests.jenkinsfile_text import _without_docker_auth

REPO = Path(__file__).resolve().parents[3]
JENKINSFILE = REPO / "Jenkinsfile"
TABLE = REPO / "ci" / "risky-paths"
STAGE_SCRIPT = REPO / "ci" / "jenkins-risky.sh"


def _load():
    spec = importlib.util.spec_from_file_location("risky_paths", REPO / "ci" / "risky_paths.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rp = _load()
GLOBS = rp.read_table(TABLE.read_text())

# One representative path per kind of risky change the PRD names.
RISKY = {
    "install and packaging": ["pyproject.toml", "skills/ralphd/SKILL.md",
                              "src/ralphd/cli/image.py", "src/ralphd/engine/skills.py"],
    "container and privsep": ["container/Dockerfile", "container/entrypoint.sh",
                              "src/ralphd/engine/privsep.py", "src/ralphd/siblings.py"],
    "the distributed transport": ["src/ralphd/testing/l2/control/transport.py",
                                  "src/ralphd/testing/l2/placement.py",
                                  "src/ralphd/testing/l2/docker.py"],
    "the CI and harness files": ["Jenkinsfile", "ci/jenkins-tier.sh", "ci/risky-paths",
                                 "ci/browser/Dockerfile", "src/ralphd/testing/mockagent/cli.py",
                                 "scripts/run_bounded.sh"],
}
SAFE = ["docs/api.md", "README.md", "SPEC.md", "src/ralphd/engine/loop.py",
        "src/ralphd/cli/main.py", "src/ralphd/prompts/review.md", "tests/unit/test_x.py",
        "tests/component/engine/test_loop.py", "examples/llm-profiles/bedrock.yaml"]


# --- the table ---------------------------------------------------------------------------------

@pytest.mark.parametrize("kind", sorted(RISKY))
def test_the_table_lists_each_kind_of_risky_path(kind):
    for path in RISKY[kind]:
        found = rp.risky_matches([path], GLOBS)
        assert found, f"{kind}: {path} matches no glob of ci/risky-paths"


def test_the_table_names_the_ci_and_harness_files_by_directory_and_by_name():
    for want in ("Jenkinsfile", "ci/**", "src/ralphd/testing/**"):
        assert want in GLOBS, want


def test_a_path_the_rule_does_not_list_is_not_risky():
    assert rp.risky_matches(SAFE, GLOBS) == []


def test_every_glob_of_the_table_names_a_path_the_repository_holds():
    tracked = subprocess.run(["git", "-C", str(REPO), "ls-files"], capture_output=True, text=True,
                             check=True).stdout.splitlines()
    for glob in GLOBS:
        assert rp.risky_matches(tracked, [glob]), f"{glob} matches no tracked path"


# --- the matcher ---------------------------------------------------------------------------------

@pytest.mark.parametrize("glob,path,matches", [
    ("ci/**", "ci/a/b/c.sh", True),
    ("ci/**", "ci", False),
    ("ci/**", "cix/a.sh", False),
    ("ci/", "ci/a.sh", True),
    ("ci/*.sh", "ci/a.sh", True),
    ("ci/*.sh", "ci/sub/a.sh", False),
    ("**/Dockerfile", "container/Dockerfile", True),
    ("**/Dockerfile", "Dockerfile", True),
    ("Jenkinsfile", "Jenkinsfile", True),
    ("Jenkinsfile", "sub/Jenkinsfile", False),
    ("a?c", "abc", True),
    ("a?c", "a/c", False),
    ("pyproject.toml", "pyprojectxtoml", False),
])
def test_glob_matching(glob, path, matches):
    assert bool(rp.glob_regex(glob).match(path)) is matches


def test_a_table_ignores_comments_and_blank_lines():
    assert rp.read_table("# c\n\n a/** \n  # d\nb\n") == ["a/**", "b"]


def test_the_verdict_lines_name_the_matching_path_and_glob():
    lines = rp.verdict_lines(["docs/x.md", "ci/shard_plan.py"], GLOBS)
    assert lines == ["risky: ci/shard_plan.py matches ci/**", "full matrix required"]
    assert rp.verdict_lines(SAFE, GLOBS) == ["full matrix not required"]
    assert rp.verdict_lines([], GLOBS) == ["full matrix not required"]


# --- the script over a planted history -------------------------------------------------------------

def _git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env,
                          check=True).stdout


def _repo(tmp_path: Path, changed: dict[str, str], main_moves_on: dict[str, str] | None = None):
    """A repository with `main`, and a branch `work` that adds `changed` on top of it. When
    `main_moves_on` is given, main gains those files after the branch left it."""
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
    if main_moves_on:
        _git(repo, "switch", "-q", "main")
        for name, text in main_moves_on.items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(text)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "main moves")
        _git(repo, "switch", "-q", "work")
    return repo


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [os.sys.executable, str(REPO / "ci" / "risky_paths.py"), "--root", str(repo),
         "--table", str(TABLE), *args], capture_output=True, text=True)


@pytest.mark.parametrize("planted", [
    {"Jenkinsfile": "x\n"},
    {"ci/new-step.sh": "x\n"},
    {"container/Dockerfile": "x\n"},
    {"pyproject.toml": "x\n"},
    {"src/ralphd/engine/privsep.py": "x\n"},
    {"src/ralphd/testing/l2/control/transport.py": "x\n"},
    {"docs/a.md": "x\n", "src/ralphd/testing/mockagent/new.py": "x\n"},
])
def test_a_planted_diff_that_matches_reports_full_matrix_required(tmp_path, planted):
    done = _run(_repo(tmp_path, planted), "--base", "main")
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[-1] == "full matrix required"
    for path in planted:
        if rp.risky_matches([path], GLOBS):
            assert f"risky: {path} matches" in done.stdout


@pytest.mark.parametrize("planted", [
    {"docs/a.md": "x\n"},
    {"src/ralphd/engine/loop.py": "x\n"},
    {"tests/unit/test_new.py": "x\n", "README.md": "y\n"},
])
def test_a_planted_diff_that_does_not_match_reports_not_required(tmp_path, planted):
    done = _run(_repo(tmp_path, planted), "--base", "main")
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == ["full matrix not required"]


def test_only_the_branchs_own_changes_count_not_what_main_gained_since(tmp_path):
    repo = _repo(tmp_path, {"docs/a.md": "x\n"}, main_moves_on={"Jenkinsfile": "y\n"})
    done = _run(repo, "--base", "main")
    assert done.stdout.splitlines() == ["full matrix not required"], done.stdout


def test_a_working_tree_change_counts_before_it_is_committed(tmp_path):
    repo = _repo(tmp_path, {"docs/a.md": "x\n"})
    (repo / "ci").mkdir()
    (repo / "ci" / "wip.sh").write_text("x\n")
    done = _run(repo, "--base", "main")
    assert done.stdout.splitlines()[-1] == "full matrix required"


def test_the_default_base_is_main_and_a_missing_base_is_a_usage_error(tmp_path):
    repo = _repo(tmp_path, {"ci/a.sh": "x\n"})
    assert _run(repo).stdout.splitlines()[-1] == "full matrix required"
    done = _run(repo, "--base", "no-such-ref")
    assert done.returncode == 2 and "no base ref" in done.stderr


def test_paths_can_come_from_a_file_or_standard_input(tmp_path):
    listing = tmp_path / "paths.txt"
    listing.write_text("docs/a.md\nJenkinsfile\n")
    done = _run(REPO, "--paths-file", str(listing))
    assert done.stdout.splitlines() == ["risky: Jenkinsfile matches Jenkinsfile",
                                        "full matrix required"]
    piped = subprocess.run([os.sys.executable, str(REPO / "ci" / "risky_paths.py"),
                            "--paths-file", "-"], input="docs/a.md\n", capture_output=True,
                           text=True)
    assert piped.stdout.splitlines() == ["full matrix not required"]


# --- the gate's last stage ---------------------------------------------------------------------------

def _code(text: str) -> str:
    return _without_docker_auth("\n".join(l for l in text.splitlines() if not l.strip().startswith("//")))


def _braces(text: str, start: int) -> str:
    depth = 0
    first = text.index("{", start)
    for i in range(first, len(text)):
        depth += {"{": 1, "}": -1}.get(text[i], 0)
        if depth == 0:
            return text[first + 1:i]
    return text[first + 1:]


def check_the_last_stage_reports_the_risky_paths(jenkinsfile: Path, stage_script: Path) -> list[str]:
    """The Jenkinsfile's last declarative stage is `Risky paths`: on a node of the AGENT_LABEL
    parameter, bounded, running ci/jenkins-risky.sh, whose script runs ci/risky_paths.py against
    origin/main."""
    code = _code(jenkinsfile.read_text())
    problems = []
    names = re.findall(r"^    stage\('([^']+)'\)\s*\{", code, re.M)
    if not names or names[-1] != "Risky paths":
        problems.append(f"the last stage is {names[-1:] or None}, want 'Risky paths'")
    m = re.search(r"stage\('Risky paths'\)\s*\{", code)
    body = _braces(code, m.start()) if m else ""
    for want in ("agent { label agentLabel() }", "ci/jenkins-risky.sh", "timeout(time:"):
        if want not in body:
            problems.append(f"the Risky paths stage lacks {want!r}")
    script = stage_script.read_text()
    if "ci/risky_paths.py --base origin/main" not in script:
        problems.append("ci/jenkins-risky.sh does not run ci/risky_paths.py against origin/main")
    if "+refs/heads/main:refs/remotes/origin/main" not in script:
        problems.append("ci/jenkins-risky.sh does not fetch main")
    return problems


def _plant(tmp_path: Path, source: Path, old: str, new: str, name: str) -> Path:
    text = source.read_text()
    if source.name == "Jenkinsfile":
        text = _without_docker_auth(text)  # the anchors are the pipeline's structure, not its login wrapper
    assert old in text, f"{name}: anchor {old!r} not found"
    out = tmp_path / f"{name}-{source.name}"
    out.write_text(text.replace(old, new, 1))
    return out


def test_the_last_stage_reports_the_risky_paths():
    assert check_the_last_stage_reports_the_risky_paths(JENKINSFILE, STAGE_SCRIPT) == []


@pytest.mark.parametrize("name,old,new", [
    ("renamed", "stage('Risky paths')", "stage('Report')"),
    ("no-script", "sh 'ci/jenkins-risky.sh \"$PY_IMAGE\"'", "sh 'true'"),
    ("literal-label", "agent { label agentLabel() }\n      steps {\n        timeout(time: 10",
     "agent { label 'x' }\n      steps {\n        timeout(time: 10"),
    ("unbounded", "timeout(time: 10, unit: 'MINUTES') {\n          catchError(buildResult: 'UNSTABLE'",
     "retry(1) {\n          catchError(buildResult: 'UNSTABLE'"),
])
def test_a_planted_jenkinsfile_whose_last_stage_does_not_report_fails(tmp_path, name, old, new):
    planted = _plant(tmp_path, JENKINSFILE, old, new, name)
    assert check_the_last_stage_reports_the_risky_paths(planted, STAGE_SCRIPT), name


def test_a_planted_stage_after_risky_paths_fails(tmp_path):
    text = JENKINSFILE.read_text()
    tail = "      }\n    }\n  }\n\n  post {"
    assert tail in text
    planted = tmp_path / "Jenkinsfile"
    planted.write_text(text.replace(tail, "      }\n    }\n\n    stage('After') {\n      steps { echo 'x' }\n    }\n  }\n\n  post {", 1))
    assert check_the_last_stage_reports_the_risky_paths(planted, STAGE_SCRIPT)


@pytest.mark.parametrize("name,old,new", [
    ("other-base", "--base origin/main", "--base HEAD~1"),
    ("no-fetch", "git fetch --quiet origin '+refs/heads/main:refs/remotes/origin/main'", "true"),
])
def test_a_planted_stage_script_that_does_not_diff_against_main_fails(tmp_path, name, old, new):
    planted = _plant(tmp_path, STAGE_SCRIPT, old, new, name)
    assert check_the_last_stage_reports_the_risky_paths(JENKINSFILE, planted), name
