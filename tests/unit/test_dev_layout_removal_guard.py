"""The dev-layout cells are gone (PRD E.2): ``ci/jenkins-devlayout.sh``, the Jenkinsfile's stage and
the cells' test module are removed, and the guard fails when one of the three files reappears or a
lane references one of them. The planted trees below show it fail, each naming the departure."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests import dev_layout_removal as guard

REPO = Path(__file__).resolve().parent.parent.parent


def plant(tmp_path: Path, *, files: dict[str, str]) -> Path:
    """A lane tree: a clean Jenkinsfile and one ci script, then ``files`` on top."""
    root = tmp_path / "tree"
    (root / "ci").mkdir(parents=True)
    (root / "Jenkinsfile").write_text("pipeline { stages { stage('Fast') { } } }\n")
    (root / "ci" / "jenkins-tier.sh").write_text("#!/usr/bin/env bash\necho tier\n")
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


def test_the_real_tree_has_none_of_the_three_files_and_no_lane_references_them():
    assert guard.removed_problems(REPO) == []


def test_a_clean_planted_tree_passes(tmp_path):
    assert guard.removed_problems(plant(tmp_path, files={})) == []


@pytest.mark.parametrize("rel", guard.REMOVED_FILES)
def test_a_removed_file_that_reappears_is_named(tmp_path, rel):
    problems = guard.removed_problems(plant(tmp_path, files={rel: "# back\n"}))
    assert any(p.startswith(f"{rel} is back") for p in problems), problems


@pytest.mark.parametrize("lane,ref", [
    ("Jenkinsfile", "sh \"CELL_MINUTES=120 ci/jenkins-devlayout.sh 'ubuntu:24.04' unset\""),
    ("Jenkinsfile", "stage('Dev-layout cells') { }"),
    ("ci/jenkins-reap.sh", "# see ci/jenkins-devlayout.sh"),
    ("ci/nightly/run.sh", "pytest tests/component/docs/test_host_like_dev_layout_script.py"),
])
def test_a_lane_that_references_a_removed_file_or_the_stage_is_named(tmp_path, lane, ref):
    root = plant(tmp_path, files={lane: ref + "\n"})
    problems = guard.removed_problems(root)
    assert any(p.startswith(f"{lane} references") for p in problems), problems


def test_the_script_the_cells_ran_is_not_a_lane_reference(tmp_path):
    """``scripts/host_like_dev_layout.sh`` stays for a developer's own host, and its mechanics
    keep an L1 module: naming it is not a cell."""
    root = plant(tmp_path, files={"ci/note.sh": "# scripts/host_like_dev_layout.sh\n"})
    assert guard.removed_problems(root) == []
