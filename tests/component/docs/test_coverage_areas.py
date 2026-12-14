"""Per-area coverage (docs/ci.md "Coverage by area"): ci/coveragerc turns branch coverage on,
ci/jenkins-coverage.sh writes coverage/areas.json next to coverage/report.txt, and
ci/coverage_areas.py splits the combined data file over the area table, longest prefix first.

The measurement is proven over a planted coverage data file (written through coverage's own data
API, no code runs under it) and two planted sources whose statements and branches are counted by
hand below.
"""

from __future__ import annotations

import configparser
import importlib.util
import json
from pathlib import Path

import pytest

coverage = pytest.importorskip("coverage")

REPO = Path(__file__).resolve().parents[3]


def _load():
    spec = importlib.util.spec_from_file_location("coverage_areas", REPO / "ci" / "coverage_areas.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ca = _load()

# engine/loop.py: statements are lines 1, 2, 3, 4, 5, 6 (six). Branches: line 2 goes to 3 or 4,
# line 4 goes to 5 or 6 (four). The planted run took 2->3, 2->4 and 4->6, so it ran lines
# 1, 2, 3, 4 and 6 (five of six, line 5 missed) and three of the four branches.
LOOP = """def tick(n):
    if n > 0:
        return "up"
    if n < 0:
        return "down"
    return "flat"
"""
LOOP_ARCS = [(-1, 1), (1, -1), (-1, 2), (2, 3), (3, -1), (2, 4), (4, 6), (6, -1)]

# engine/petitions.py: statements are lines 1, 2, 3, 4 (four). One branch line, 2, goes to 3 or 4
# (two branches). The planted run took 2->3 only: lines 1, 2 and 3 (three of four), one of two
# branches. Its path is also under the table's `src/ralphd/engine/` (engine) key; the longer
# `src/ralphd/engine/petitions.py` key (judges) wins, so it must not count under engine at all.
PETITIONS = """def gate(a):
    if a:
        return 1
    return 2
"""
PETITIONS_ARCS = [(-1, 1), (1, -1), (-1, 2), (2, 3), (3, -1)]

RCFILE = "[run]\nbranch = True\nrelative_files = True\n"


def _plant(root: Path) -> Path:
    for rel, source in (("src/ralphd/engine/loop.py", LOOP), ("src/ralphd/engine/petitions.py", PETITIONS)):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    (root / "rc").write_text(RCFILE, encoding="utf-8")
    data = coverage.CoverageData(basename=str(root / "planted.cov"))
    data.add_arcs({"src/ralphd/engine/loop.py": LOOP_ARCS,
                   "src/ralphd/engine/petitions.py": PETITIONS_ARCS})
    data.write()
    return root / "planted.cov"


TABLE = {
    "src/ralphd/": "engine",
    "src/ralphd/engine/": "engine",
    "src/ralphd/engine/petitions.py": "judges",
}


def test_gate_coveragerc_turns_branch_coverage_on():
    parser = configparser.ConfigParser()
    parser.read(REPO / "ci" / "coveragerc")
    assert parser.getboolean("run", "branch") is True


def test_controller_writes_areas_json_next_to_the_report():
    script = (REPO / "ci" / "jenkins-coverage.sh").read_text(encoding="utf-8")
    assert "coverage/report.txt" in script
    assert "coverage/areas.json" in script
    assert "ci/coverage_areas.py" in script
    jenkinsfile = (REPO / "Jenkinsfile").read_text(encoding="utf-8")
    assert "coverage/areas.json" in jenkinsfile.split("archiveArtifacts", 1)[1].split("\n", 2)[0]


def test_petitions_counts_under_judges_only_and_loop_under_engine(tmp_path, monkeypatch):
    data = _plant(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = ca.measure(data, tmp_path / "rc", tmp_path, TABLE)
    assert result["unmapped"] == []
    assert result["areas"] == {
        "engine": {
            "files": 1,
            "lines": {"covered": 5, "total": 6, "percent": 83.3},
            "branches": {"covered": 3, "total": 4, "percent": 75.0},
        },
        "judges": {
            "files": 1,
            "lines": {"covered": 3, "total": 4, "percent": 75.0},
            "branches": {"covered": 1, "total": 2, "percent": 50.0},
        },
    }


def test_the_real_area_table_resolves_the_planted_files_the_same_way(tmp_path, monkeypatch):
    data = _plant(tmp_path)
    monkeypatch.chdir(tmp_path)
    table = json.loads((REPO / "tests" / "data" / "layers" / "area-table.json").read_text(encoding="utf-8"))
    areas = ca.measure(data, tmp_path / "rc", tmp_path, table)["areas"]
    assert sorted(areas) == ["engine", "judges"]
    assert areas["judges"]["lines"]["total"] == 4
    assert areas["engine"]["lines"]["total"] == 6


def test_main_writes_areas_json_and_reports_each_area(tmp_path, capsys):
    data = _plant(tmp_path)
    table = tmp_path / "table.json"
    table.write_text(json.dumps(TABLE), encoding="utf-8")
    out = tmp_path / "coverage" / "areas.json"
    out.parent.mkdir()
    code = ca.main(["--data", str(data), "--rcfile", str(tmp_path / "rc"), "--root", str(tmp_path),
                    "--table", str(table), "--out", str(out)])
    assert code == 0
    written = json.loads(out.read_text(encoding="utf-8"))
    assert written["areas"]["judges"]["branches"]["percent"] == 50.0
    assert written["areas"]["engine"]["lines"]["percent"] == 83.3
    shown = capsys.readouterr().out
    assert "coverage: judges: lines 75.0% branches 50.0%" in shown


def test_longest_prefix_wins_and_unmapped_files_are_listed():
    files = {
        "src/ralphd/engine/pricing.py": {"summary": {"covered_lines": 1, "num_statements": 2,
                                                     "covered_branches": 0, "num_branches": 2}},
        "src/ralphd/engine/loop.py": {"summary": {"covered_lines": 4, "num_statements": 4,
                                                  "covered_branches": 0, "num_branches": 0}},
        "elsewhere/x.py": {"summary": {"covered_lines": 1, "num_statements": 1}},
    }
    table = {"src/ralphd/": "engine", "src/ralphd/engine/pricing.py": "spend"}
    result = ca.aggregate(files, table)
    assert result["unmapped"] == ["elsewhere/x.py"]
    assert result["areas"]["spend"]["lines"] == {"covered": 1, "total": 2, "percent": 50.0}
    assert result["areas"]["spend"]["branches"] == {"covered": 0, "total": 2, "percent": 0.0}
    # an area with no branches has nothing to miss: fully covered, still a number
    assert result["areas"]["engine"]["branches"] == {"covered": 0, "total": 0, "percent": 100.0}
    assert result["areas"]["engine"]["lines"]["percent"] == 100.0
