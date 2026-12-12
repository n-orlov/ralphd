"""The area guards of the ratchet data files (PRD E.1 and E.2, tests/ratchet_areas.py).

The real tree is held to them with the checked-in drained-areas set, and both guards are proven
on planted trees with a fixture drained set: the covers guard on an untagged entry and on an entry
tagged with a drained area, the allowlist guard on a fake-clock, nested-pytest or stub-env entry
for a module of a drained area with and without `# needs: engine-clock`.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from tests import below_e2e_ratchets, ratchet_areas as guard, tier_layers

REPO = Path(__file__).resolve().parents[3]
DATA = guard.DATA_DIR


def _tree(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / DATA / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


# --- the real tree ---------------------------------------------------------

def test_the_repository_obeys_the_area_guards():
    assert guard.area_problems(REPO) == []


def test_every_covers_baseline_line_carries_one_of_the_nine_area_tags():
    lines = guard.data_lines(REPO, guard.COVERS_FILE)
    assert lines
    for line in lines:
        assert line.text.count("# area:") == 1, line
        assert line.text.rsplit("# area:", 1)[1].strip() in tier_layers.AREAS, line


def test_the_drained_set_names_only_drainable_areas():
    assert set(guard.drained_areas(REPO)) <= set(guard.DRAINABLE)
    assert set(guard.DRAINABLE) <= set(tier_layers.AREAS)


def test_a_drained_set_line_that_is_not_a_t2a_area_fails(tmp_path):
    _tree(tmp_path, {guard.DRAINED_FILE: "# comment\nengine\n"})
    problems = guard.drained_problems(tmp_path)
    assert len(problems) == 1 and ":2:" in problems[0] and "'engine'" in problems[0]


# --- the readers keep their meaning with a tag on the line -----------------------

def test_a_tagged_entry_is_read_as_its_key():
    assert tier_layers.entry_key("SPEC §4.1  # area: engine") == "SPEC §4.1"
    assert tier_layers.entry_key("tests/component/hub/test_a.py # needs: engine-clock") == (
        "tests/component/hub/test_a.py")


def test_a_tagged_allowlist_entry_is_still_an_entry_of_its_ratchet(tmp_path):
    _tree(tmp_path, {"fake-clock-allowlist.txt": "tests/component/hub/test_a.py  # needs: engine-clock\n"})
    assert below_e2e_ratchets.allowlist(tmp_path, below_e2e_ratchets.FAKE_CLOCK) == [
        "tests/component/hub/test_a.py"]


# --- the covers guard ----------------------------------------------------------

def test_a_covers_entry_without_a_tag_fails_naming_its_line(tmp_path):
    _tree(tmp_path, {guard.COVERS_FILE: "SPEC §1  # area: docs\nSPEC §2\nSPEC §3  # area: engine\n"})
    problems = guard.covers_area_problems(tmp_path, set())
    assert len(problems) == 1
    assert problems[0].startswith("tests/data/ratchets/covers-baseline.txt:2: SPEC §2 has no")


def test_a_covers_entry_tagged_with_an_unknown_area_fails(tmp_path):
    _tree(tmp_path, {guard.COVERS_FILE: "SPEC §1  # area: kitchen\n"})
    problems = guard.covers_area_problems(tmp_path, set())
    assert len(problems) == 1 and ":1:" in problems[0] and "'kitchen'" in problems[0]


def test_a_covers_entry_tagged_with_a_drained_area_fails_naming_its_line(tmp_path):
    _tree(tmp_path, {guard.COVERS_FILE: "SPEC §1  # area: docs\nSPEC §2  # area: hub\nSPEC §3  # area: engine\n"})
    problems = guard.covers_area_problems(tmp_path, {"hub"})
    assert len(problems) == 1
    assert problems[0].startswith("tests/data/ratchets/covers-baseline.txt:2: SPEC §2 is tagged '# area: hub'")


def test_the_drained_set_is_read_from_the_tree_when_not_given(tmp_path):
    _tree(tmp_path, {guard.COVERS_FILE: "SPEC §1  # area: docs\nSPEC §2  # area: hub\n",
                     guard.DRAINED_FILE: "# the drained areas\ndocs\n"})
    problems = guard.covers_area_problems(tmp_path)
    assert len(problems) == 1 and ":1:" in problems[0]


def test_an_engine_or_cli_covers_entry_survives_every_drained_area(tmp_path):
    _tree(tmp_path, {guard.COVERS_FILE: "SPEC §1  # area: engine\nSPEC §2  # area: cli\n"})
    assert guard.covers_area_problems(tmp_path, set(guard.DRAINABLE)) == []


# --- the allowlist guard ---------------------------------------------------------

@pytest.mark.parametrize("name", guard.ALLOWLIST_FILES)
def test_an_allowlist_entry_of_a_drained_area_without_the_tag_fails_naming_its_line(tmp_path, name):
    _tree(tmp_path, {name: "tests/component/cli/test_a.py\ntests/component/hub/test_b.py\n"})
    problems = guard.allowlist_area_problems(tmp_path, {"hub"})
    assert len(problems) == 1
    assert problems[0].startswith(f"tests/data/ratchets/{name}:2: tests/component/hub/test_b.py")
    assert "needs: engine-clock" in problems[0]


@pytest.mark.parametrize("name", guard.ALLOWLIST_FILES)
def test_an_allowlist_entry_of_a_drained_area_with_the_tag_passes(tmp_path, name):
    _tree(tmp_path, {name: "tests/component/hub/test_b.py  # needs: engine-clock\n"})
    assert guard.allowlist_area_problems(tmp_path, {"hub"}) == []


def test_an_allowlist_entry_of_an_area_not_drained_passes_untagged(tmp_path):
    _tree(tmp_path, {"fake-clock-allowlist.txt": "tests/component/hub/test_b.py\ntests/unit/test_c.py\n"})
    assert guard.allowlist_area_problems(tmp_path, {"judges", "docs"}) == []


def test_a_different_tag_does_not_excuse_a_drained_area_entry(tmp_path):
    _tree(tmp_path, {"nested-pytest-allowlist.txt": "tests/component/docs/test_a.py  # area: docs\n"})
    assert len(guard.allowlist_area_problems(tmp_path, {"docs"})) == 1


# --- the command line --------------------------------------------------------------

def test_main_exits_non_zero_naming_the_line_and_zero_when_clean(tmp_path, capsys):
    _tree(tmp_path, {guard.COVERS_FILE: "SPEC §1  # area: docs\nSPEC §2\n"})
    assert guard.main(["--root", str(tmp_path)]) == 1
    assert "covers-baseline.txt:2: SPEC §2 has no" in capsys.readouterr().out
    _tree(tmp_path, {guard.COVERS_FILE: "SPEC §1  # area: docs\nSPEC §2  # area: cli\n"})
    assert guard.main(["--root", str(tmp_path)]) == 0
    assert capsys.readouterr().out == ""


def test_the_module_runs_as_a_command_and_its_exit_code_follows_the_problems(tmp_path):
    _tree(tmp_path, {guard.COVERS_FILE: "SPEC §1\n", guard.DRAINED_FILE: ""})
    run = subprocess.run([sys.executable, "-m", "tests.ratchet_areas", "--root", str(tmp_path)],
                         cwd=REPO, capture_output=True, text=True, timeout=60, check=False)
    assert run.returncode == 1
    assert "covers-baseline.txt:1: SPEC §1 has no" in run.stdout
