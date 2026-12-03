"""Guard (F.6): every pytest lane in the Jenkinsfile and ci/jenkins-tier.sh bounds
a lost xdist worker and a hung node.

A lane's pytest invocation must pass `--max-worker-restart=N` (a crashing worker
is restarted at most N times, then the controller stops instead of looping) and a
per-lane `--timeout=N` (the node bound the lane means, stated in the lane and not
inherited from whatever pyproject.toml says). The check returns a list of
problems; it is run against the real files (none) and against a pytest lane with
one flag planted away (some).
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JENKINSFILE = REPO / "Jenkinsfile"
TIER_SCRIPT = REPO / "ci" / "jenkins-tier.sh"

_PYTEST_RUN = re.compile(r"-m\s+pytest\b")
_MAX_RESTART = re.compile(r"--max-worker-restart[=\s]+\d+")
_TIMEOUT = re.compile(r"--timeout[=\s]+\d+")


def _commands(text: str) -> list[str]:
    """Logical command lines: continuations joined, comment lines dropped."""
    out: list[str] = []
    cur = ""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith(("#", "//")):
            continue
        if line.endswith("\\"):
            cur += line[:-1] + " "
            continue
        out.append(cur + line)
        cur = ""
    return out


def pytest_lanes(path: Path) -> list[str]:
    """The command lines that run pytest to test (not `pytest --version`)."""
    return [c for c in _commands(path.read_text())
            if _PYTEST_RUN.search(c) and "--version" not in c]


def lane_flag_problems(path: Path) -> list[str]:
    problems: list[str] = []
    for command in pytest_lanes(path):
        if not _MAX_RESTART.search(command):
            problems.append(f"{path.name}: pytest lane without --max-worker-restart: {command}")
        if not _TIMEOUT.search(command):
            problems.append(f"{path.name}: pytest lane without a per-lane --timeout: {command}")
    return problems


def test_the_tier_script_has_the_pytest_lanes_and_each_is_bounded():
    assert len(pytest_lanes(TIER_SCRIPT)) == 4
    assert lane_flag_problems(TIER_SCRIPT) == []


def test_the_jenkinsfile_runs_no_unbounded_pytest_lane():
    assert lane_flag_problems(JENKINSFILE) == []


def test_the_guard_rejects_a_planted_lane_without_max_worker_restart(tmp_path):
    planted = tmp_path / "jenkins-tier.sh"
    planted.write_text(TIER_SCRIPT.read_text().replace(" --max-worker-restart=2", "", 1))
    problems = lane_flag_problems(planted)
    assert len(problems) == 1 and "--max-worker-restart" in problems[0], problems


def test_the_guard_rejects_a_planted_lane_without_a_per_lane_timeout(tmp_path):
    planted = tmp_path / "jenkins-tier.sh"
    planted.write_text(TIER_SCRIPT.read_text().replace(" --timeout=120", "", 1))
    problems = lane_flag_problems(planted)
    assert len(problems) == 1 and "--timeout" in problems[0], problems
