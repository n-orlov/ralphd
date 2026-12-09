"""The rise-only coverage floor (docs/ci.md "Coverage floor"): `ci/coverage-floor.json` holds a line
and a branch floor per area, `ci/coverage_floor.py check` holds each gate's `coverage/areas.json`
to it with 0.1 pp of rounding allowance and refuses a floor file that lowers a number against
origin/main's copy, and `raise` only ever moves a floor up.

Every case runs over planted `areas.json` and floor files in a tmp dir: the tool is a plain script
whose `main` is called in-process, so no coverage data and no git repository is needed.
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]


def _load():
    spec = importlib.util.spec_from_file_location("coverage_floor", REPO / "ci" / "coverage_floor.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cf = _load()


def _areas(tmp_path: Path, **numbers: tuple[float, float]) -> Path:
    """A `coverage/areas.json` whose areas carry (lines, branches) percentages."""
    body = {"areas": {area: {"files": 1,
                             "lines": {"covered": 1, "total": 1, "percent": lines},
                             "branches": {"covered": 1, "total": 1, "percent": branches}}
                      for area, (lines, branches) in numbers.items()}, "unmapped": []}
    path = tmp_path / "areas.json"
    path.write_text(json.dumps(body))
    return path


def _floor(tmp_path: Path, name: str = "floor.json", **numbers: tuple[float, float]) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps({"areas": {area: {"lines": lines, "branches": branches}
                                          for area, (lines, branches) in numbers.items()}}))
    return path


def _run(capsys, *argv: str) -> tuple[int, str]:
    code = cf.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def _check(capsys, areas, floor, *extra: str) -> tuple[int, str]:
    return _run(capsys, "check", "--areas", str(areas), "--floor", str(floor), *extra)


def test_a_measurement_within_the_rounding_allowance_passes(tmp_path, capsys):
    floor = _floor(tmp_path, judges=(90.0, 80.0), spend=(95.0, 90.0))
    areas = _areas(tmp_path, judges=(89.95, 80.0), spend=(95.0, 89.9))
    code, out = _check(capsys, areas, floor)
    assert code == 0, out
    assert "passed" in out


@pytest.mark.parametrize("kind, measured", [("lines", (89.8, 80.0)), ("branches", (90.0, 79.8))])
def test_a_measurement_beyond_the_allowance_fails_naming_the_area(tmp_path, capsys, kind, measured):
    floor = _floor(tmp_path, judges=(90.0, 80.0), spend=(95.0, 90.0))
    areas = _areas(tmp_path, judges=measured, spend=(95.0, 90.0))
    code, out = _check(capsys, areas, floor)
    assert code != 0
    failing = [line for line in out.splitlines() if "FAIL" in line]
    assert len(failing) == 1 and "judges" in failing[0] and kind in failing[0]
    assert "spend" not in failing[0]


def test_an_area_the_measurement_lacks_fails_unless_the_build_was_limited(tmp_path, capsys):
    floor = _floor(tmp_path, judges=(90.0, 80.0), spend=(95.0, 90.0))
    areas = _areas(tmp_path, judges=(90.0, 80.0))
    code, out = _check(capsys, areas, floor)
    assert code != 0 and "spend" in out
    code, out = _check(capsys, areas, floor, "--only-stages", "unit-01")
    assert code == 0 and "skipped" in out


def test_a_floor_file_that_lowers_a_number_against_the_base_fails_naming_the_area(tmp_path, capsys):
    base = _floor(tmp_path, "base.json", judges=(90.0, 80.0), spend=(95.0, 90.0))
    floor = _floor(tmp_path, judges=(90.0, 80.0), spend=(95.0, 89.9))
    areas = _areas(tmp_path, judges=(99.0, 99.0), spend=(99.0, 99.0))
    code, out = _check(capsys, areas, floor, "--base", str(base))
    assert code != 0
    failing = [line for line in out.splitlines() if "FAIL" in line]
    assert len(failing) == 1 and "spend" in failing[0] and "branches" in failing[0]


def test_a_floor_file_that_drops_an_area_of_the_base_fails(tmp_path, capsys):
    base = _floor(tmp_path, "base.json", judges=(90.0, 80.0), spend=(95.0, 90.0))
    floor = _floor(tmp_path, judges=(90.0, 80.0))
    code, out = _check(capsys, _areas(tmp_path, judges=(90.0, 80.0)), floor, "--base", str(base))
    assert code != 0 and "spend" in out


def test_a_floor_file_that_only_rises_against_the_base_passes(tmp_path, capsys):
    base = _floor(tmp_path, "base.json", judges=(90.0, 80.0))
    floor = _floor(tmp_path, judges=(90.5, 80.0), spend=(95.0, 90.0))
    areas = _areas(tmp_path, judges=(90.5, 80.0), spend=(95.0, 90.0))
    code, out = _check(capsys, areas, floor, "--base", str(base))
    assert code == 0, out
    assert "no number lowered" in out


@pytest.mark.parametrize("have_base", [False, True])
def test_no_comparison_is_reported_when_the_base_has_no_floor_file(tmp_path, capsys, have_base):
    floor = _floor(tmp_path, judges=(90.0, 80.0))
    areas = _areas(tmp_path, judges=(90.0, 80.0))
    extra = ["--base", str(tmp_path / "missing-base.json")] if have_base else []
    code, out = _check(capsys, areas, floor, *extra)
    assert code == 0, out
    assert "no comparison with the base" in out


def test_the_check_skips_with_a_message_when_the_coverage_step_produced_no_data(tmp_path, capsys):
    floor = _floor(tmp_path, judges=(90.0, 80.0))
    code, out = _check(capsys, tmp_path / "absent" / "areas.json", floor)
    assert code == 0, out
    assert "skipped the measurement" in out and "no data" in out


def test_only_stages_skips_the_measurement_but_not_the_comparison_with_the_base(tmp_path, capsys):
    base = _floor(tmp_path, "base.json", judges=(90.0, 80.0))
    areas = _areas(tmp_path, judges=(10.0, 10.0))
    code, out = _check(capsys, areas, _floor(tmp_path, judges=(90.0, 80.0)), "--only-stages", "unit-01 l2-02")
    assert code == 0 and "ONLY_STAGES (unit-01 l2-02)" in out
    code, out = _check(capsys, areas, _floor(tmp_path, judges=(89.0, 80.0)), "--base", str(base),
                       "--only-stages", "unit-01")
    assert code != 0 and "judges" in out


@pytest.mark.parametrize("bad", ['{"areas": []}', "not json", '{"areas": {"x": {"lines": 90.55}}}',
                                 '{"areas": {"x": {"lines": 101.0}}}', '{"areas": {"x": {"words": 1.0}}}'])
def test_a_floor_file_that_is_not_a_floor_file_is_an_error_not_a_pass(tmp_path, capsys, bad):
    path = tmp_path / "floor.json"
    path.write_text(bad)
    code, out = _check(capsys, _areas(tmp_path, x=(100.0, 100.0)), path)
    assert code == 2 and "floor file" in out


def test_raise_moves_a_floor_up_to_the_measurement_and_never_down(tmp_path, capsys):
    floor = _floor(tmp_path, judges=(90.0, 80.0), spend=(95.0, 90.0))
    areas = _areas(tmp_path, judges=(89.5, 79.0), spend=(96.2, 90.0), hub=(70.0, 60.0))
    code, out = _run(capsys, "raise", "--areas", str(areas), "--floor", str(floor))
    assert code == 0, out
    after = json.loads(floor.read_text())["areas"]
    assert after["judges"] == {"lines": 90.0, "branches": 80.0}, "a lower measurement leaves the floor"
    assert after["spend"] == {"lines": 96.2, "branches": 90.0}, "a higher one raises only that number"
    assert after["hub"] == {"lines": 70.0, "branches": 60.0}, "an area the file lacks is added"
    assert "spend lines: 95.0 -> 96.2" in out


def test_raise_over_a_lower_and_a_higher_area_is_the_example_of_the_criterion(tmp_path, capsys):
    floor = _floor(tmp_path, low=(90.0, 80.0), high=(50.0, 40.0))
    areas = _areas(tmp_path, low=(85.0, 70.0), high=(60.0, 45.5))
    assert _run(capsys, "raise", "--areas", str(areas), "--floor", str(floor))[0] == 0
    after = json.loads(floor.read_text())["areas"]
    assert after["low"] == {"lines": 90.0, "branches": 80.0}
    assert after["high"] == {"lines": 60.0, "branches": 45.5}


def test_a_raised_file_passes_check_against_the_floor_it_rose_from(tmp_path, capsys):
    old = _floor(tmp_path, "old.json", a=(90.0, 80.0), b=(50.0, 40.0))
    new = _floor(tmp_path, "new.json", a=(90.0, 80.0), b=(50.0, 40.0))
    areas = _areas(tmp_path, a=(95.0, 85.0), b=(49.0, 39.0))
    assert _run(capsys, "raise", "--areas", str(areas), "--floor", str(new))[0] == 0
    code, out = _check(capsys, _areas(tmp_path, a=(95.0, 85.0), b=(50.0, 40.0)), new, "--base", str(old))
    assert code == 0, out


def test_the_checked_in_floor_names_every_area_in_one_decimal():
    floor = json.loads((REPO / "ci" / "coverage-floor.json").read_text())["areas"]
    table = json.loads((REPO / "tests" / "data" / "layers" / "area-table.json").read_text())
    areas = set(table.values())
    assert set(floor) >= areas, f"areas without a floor: {sorted(areas - set(floor))}"
    for area, row in floor.items():
        assert set(row) == {"lines", "branches"}, area
        for kind, value in row.items():
            assert 0.0 <= value <= 100.0 and round(value, 1) == value, (area, kind, value)
    assert cf.read_floor(REPO / "ci" / "coverage-floor.json")


def test_the_gate_checks_the_floor_against_the_copy_on_origin_main():
    """The controller's coverage step fetches main, takes ci/coverage-floor.json from it as the
    base and runs `check` in the step's container with the build's ONLY_STAGES."""
    script = (REPO / "ci" / "jenkins-coverage.sh").read_text()
    assert "git show refs/remotes/origin/main:ci/coverage-floor.json" in script
    check = re.search(r"coverage_floor\.py check [^\n]*", script)
    assert check, "the coverage step never runs the floor check"
    for flag in ("--areas coverage/areas.json", "--floor ci/coverage-floor.json",
                 "--base coverage/base-floor.json", "--only-stages"):
        assert flag in check.group(0)
    assert "-e ONLY_STAGES" in script
