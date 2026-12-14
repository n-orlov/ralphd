"""Tests for `ralphctl start --skills <dir>` validation.

Drives `ralphctl` in process (the install conftest's `ctl`) over the in-process
docker (tests/docker_boundary.py) and a tmp registry,
then asserts on what landed in the job's config dir (`<registry>/configs/
<run-id>/skills/`).
"""

from __future__ import annotations

from pathlib import Path

from tests.covers import covers

pytestmark = covers("SPEC §6.5")


def _make_single_skill(base: Path, name: str = "git") -> Path:
    src = base / name
    src.mkdir()
    (src / "SKILL.md").write_text(f"# {name} skill\n")
    (src / "helper.sh").write_text("#!/bin/sh\necho hi\n")
    return src


def _make_skills_folder(base: Path) -> Path:
    src = base / "skills"
    src.mkdir()
    for name in ("git", "playwright"):
        child = src / name
        child.mkdir()
        (child / "SKILL.md").write_text(f"# {name} skill\n")
    return src


def test_start_skills_single_skill_dir(ctl, tmp_path):
    src = _make_single_skill(tmp_path)
    res = ctl.run("start", "--prd", str(ctl.prd), "--llm", "none",
                  "--run-id", "tst-skill-one", "--skills", str(src))
    assert res.returncode == 0, res.stderr

    dest = ctl.config_dir("tst-skill-one") / "skills"
    assert {p.name for p in dest.iterdir()} == {"git"}
    assert (dest / "git" / "SKILL.md").is_file()
    assert (dest / "git" / "helper.sh").is_file()


def test_start_skills_directory_of_skills_expands(ctl, tmp_path):
    src = _make_skills_folder(tmp_path)
    res = ctl.run("start", "--prd", str(ctl.prd), "--llm", "none",
                  "--run-id", "tst-skill-many", "--skills", str(src))
    assert res.returncode == 0, res.stderr

    dest = ctl.config_dir("tst-skill-many") / "skills"
    assert {p.name for p in dest.iterdir()} == {"git", "playwright"}
    assert (dest / "git" / "SKILL.md").is_file()
    assert (dest / "playwright" / "SKILL.md").is_file()


def test_start_skills_invalid_dir_exits_2(ctl, tmp_path):
    bad = tmp_path / "bad"
    bad.mkdir()
    # neither SKILL.md itself, nor every child having one
    (bad / "child_ok").mkdir()
    (bad / "child_ok" / "SKILL.md").write_text("# ok\n")
    (bad / "child_bad").mkdir()
    (bad / "child_bad" / "notes.txt").write_text("no skill here\n")

    res = ctl.run("start", "--prd", str(ctl.prd), "--llm", "none",
                  "--run-id", "tst-skill-bad", "--skills", str(bad))
    assert res.returncode == 2
    assert str(bad) in res.stderr


def test_start_skills_repeatable(ctl, tmp_path):
    one = _make_single_skill(tmp_path, "git")
    two = _make_single_skill(tmp_path, "sonar")
    res = ctl.run("start", "--prd", str(ctl.prd), "--llm", "none",
                  "--run-id", "tst-skill-rep", "--skills", str(one),
                  "--skills", str(two))
    assert res.returncode == 0, res.stderr

    dest = ctl.config_dir("tst-skill-rep") / "skills"
    assert {p.name for p in dest.iterdir()} == {"git", "sonar"}
