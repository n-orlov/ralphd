"""The computed risky category (docs/ci.md "The risky-path rule"): a source file the extended
build's tests mostly cover, and the gate's do not, must be in `ci/risky-paths`.

Proven over two planted coverage data files (the gate's and the extended build's, written through
coverage's own data API, no code runs under them) and a planted risky table. The union of what the
two ran is compared with what the gate ran: more than half of a file's union-covered lines only in
the extended data makes it extended-mainly.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

coverage = pytest.importorskip("coverage")

REPO = Path(__file__).resolve().parents[3]


def _load():
    spec = importlib.util.spec_from_file_location("risky_computed", REPO / "ci" / "risky_computed.py")
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(REPO / "ci"))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(REPO / "ci"))
    return module


rc = _load()

TRANSPORT = "src/ralphd/sample_transport.py"
LOOPER = "src/ralphd/sample_loop.py"
BORDER = "src/ralphd/sample_border.py"
TABLE = "# risky table\nsrc/ralphd/other.py\n"


def _data(path: Path, files: dict[str, list[int]]) -> Path:
    data = coverage.CoverageData(basename=str(path))
    data.add_lines(files)
    data.write()
    return path


def _plant(tmp_path: Path, gate: dict[str, list[int]], extended: dict[str, list[int]],
           table: str = TABLE) -> list[str]:
    risky = tmp_path / "risky-paths"
    risky.write_text(table, encoding="utf-8")
    return ["--gate", str(_data(tmp_path / "gate.cov", gate)),
            "--extended", str(_data(tmp_path / "extended.cov", extended)),
            "--risky", str(risky)]


# TRANSPORT: the gate ran 2 lines, the extended build 10 (the gate's two among them); the union is
# ten lines and eight of them ran in the extended data alone.
EXTENDED_MAINLY = ({TRANSPORT: [1, 2], LOOPER: [1, 2, 3, 4]},
                   {TRANSPORT: list(range(1, 11)), LOOPER: [1]})


def test_a_file_the_extended_data_mostly_covers_and_the_table_lacks_fails_the_check(tmp_path, capsys):
    argv = _plant(tmp_path, *EXTENDED_MAINLY)
    code = rc.main(argv)
    out = capsys.readouterr().out
    assert code == 1
    assert f"risky-computed: {TRANSPORT}: 8 of 10 union-covered lines" in out
    assert LOOPER not in out


def test_the_same_file_listed_in_the_risky_table_passes(tmp_path, capsys):
    argv = _plant(tmp_path, *EXTENDED_MAINLY, table=TABLE + f"{TRANSPORT}\n")
    assert rc.main(argv) == 0
    assert "none extended-mainly" in capsys.readouterr().out


def test_a_glob_of_the_table_covers_the_file_too(tmp_path):
    argv = _plant(tmp_path, *EXTENDED_MAINLY, table="src/ralphd/sample_*.py\n")
    assert rc.main(argv) == 0


def test_a_file_the_gate_mostly_covers_passes(tmp_path, capsys):
    gate = {LOOPER: [1, 2, 3, 4, 5, 6, 7, 8]}
    extended = {LOOPER: [1, 2, 9]}
    assert rc.main(_plant(tmp_path, gate, extended)) == 0
    assert "none extended-mainly" in capsys.readouterr().out


def test_a_file_only_the_gate_measured_passes(tmp_path):
    assert rc.main(_plant(tmp_path, {LOOPER: [1, 2, 3]}, {TRANSPORT: []})) == 0


@pytest.mark.parametrize(("gate_lines", "extended_lines", "failing"), [
    # union 4: the gate ran 2, so two (exactly half) ran in the extended data alone: not most
    ([1, 2], [1, 2, 3, 4], False),
    # union 5: the gate ran 2, three (more than half) in the extended data alone
    ([1, 2], [1, 2, 3, 4, 5], True),
    # nothing ran in either: nothing to be risky about
    ([], [], False),
    # the extended data alone ran everything the file's lines have
    ([], [1], True),
])
def test_more_than_half_of_the_union_is_the_boundary(tmp_path, gate_lines, extended_lines, failing):
    argv = _plant(tmp_path, {BORDER: gate_lines}, {BORDER: extended_lines})
    assert (rc.main(argv) == 1) is failing


def test_branch_arcs_count_as_their_lines(tmp_path):
    gate = tmp_path / "gate.cov"
    ext = tmp_path / "extended.cov"
    data = coverage.CoverageData(basename=str(gate))
    data.add_arcs({TRANSPORT: [(-1, 1), (1, -1)]})
    data.write()
    data = coverage.CoverageData(basename=str(ext))
    data.add_arcs({TRANSPORT: [(-1, 1), (1, 2), (2, 3), (3, 4), (4, -1)]})
    data.write()
    risky = tmp_path / "risky-paths"
    risky.write_text(TABLE, encoding="utf-8")
    assert rc.main(["--gate", str(gate), "--extended", str(ext), "--risky", str(risky)]) == 1


def test_a_missing_data_file_is_a_usage_problem_not_a_verdict(tmp_path, capsys):
    argv = _plant(tmp_path, {LOOPER: [1]}, {LOOPER: [1]})
    argv[1] = str(tmp_path / "absent.cov")
    assert rc.main(argv) == 2
    assert "no such coverage data file" in capsys.readouterr().err


def test_the_script_runs_as_a_command_and_exits_non_zero_naming_the_file(tmp_path):
    argv = _plant(tmp_path, *EXTENDED_MAINLY)
    done = subprocess.run([sys.executable, str(REPO / "ci" / "risky_computed.py"), *argv],
                          capture_output=True, text=True, check=False)
    assert done.returncode == 1
    assert TRANSPORT in done.stdout


def test_the_controller_runs_the_check_on_the_two_combined_data_files():
    script = (REPO / "ci" / "jenkins-coverage.sh").read_text(encoding="utf-8")
    assert "ci/risky_computed.py" in script
    assert "--gate" in script
    assert "--extended" in script
    ci_doc = (REPO / "docs" / "ci.md").read_text(encoding="utf-8")
    assert "ci/risky_computed.py" in ci_doc


def test_the_controller_splits_gate_and_extended_data_before_any_coverage_command():
    # `coverage report` and `coverage xml` combine the data files beside the combined file and
    # delete them, so the controller copies the extended shards' files apart first.
    script = (REPO / "ci" / "jenkins-coverage.sh").read_text(encoding="utf-8")
    split = script.index(".coverage.*-ext-*) cp")
    assert split < script.index("covenv/bin/coverage combine")
    assert split < script.index("covenv/bin/coverage report")
    assert split < script.index("covenv/bin/coverage xml")
