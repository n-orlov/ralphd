"""The rise-only coverage floor (docs/ci.md "Coverage floor"): `ci/coverage-floor.json` holds a line
and a branch floor per area, `ci/coverage_floor.py check` holds each gate's `coverage/areas.json`
to it with 0.1 pp of rounding allowance and refuses a floor file that lowers a number against
origin/main's copy, and `raise` only ever moves a floor up.

Every case of the tool runs over planted `areas.json` and floor files in a tmp dir: the tool is a
plain script whose `main` is called in-process, so no coverage data and no git repository is needed.
The gate's own step, `ci/jenkins-coverage.sh`, runs for real in a tmp git checkout whose fixture
`origin/main` carries a floor file, with no shard data, under a `docker` stub that records its
arguments and runs the container's command locally (never the real daemon): the comparison with
origin/main's copy runs even when the coverage step produced no data. A full gate (no ONLY_STAGES,
or one the Jenkinsfile's splitWords finds no stage name in) with no data fails; only a build limited
by ONLY_STAGES may skip the measurement.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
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


def test_no_coverage_data_fails_a_full_gate_and_only_an_only_stages_build_may_skip_it(tmp_path, capsys):
    """Named checkpoints over one absent measurement: a full gate (no ONLY_STAGES, a blank one, or
    one of commas and whitespace only, which the Jenkinsfile reads as no stage) fails, with or without a base and alongside a lowered floor; a build limited by ONLY_STAGES
    skips the measurement with an explanation and still enforces the comparison with the base;
    present data is judged against the floor as before."""
    absent = tmp_path / "absent" / "areas.json"
    base = _floor(tmp_path, "base.json", judges=(90.0, 80.0), spend=(95.0, 90.0))
    holds = _floor(tmp_path, "holds.json", judges=(90.0, 80.0), spend=(95.0, 90.0))
    lowers = _floor(tmp_path, "lowers.json", judges=(90.0, 80.0), spend=(94.0, 90.0))
    (tmp_path / "ok").mkdir()
    (tmp_path / "low").mkdir()
    present = _areas(tmp_path / "ok", judges=(90.0, 80.0), spend=(95.0, 90.0))
    below = _areas(tmp_path / "low", judges=(80.0, 80.0), spend=(95.0, 90.0))
    # (checkpoint, areas, floor, extra argv, exit code, lines the output must carry, lines it must not)
    table = [
        ("full gate, no base", absent, holds, [], 1,
         ["FAIL no measurement", "no data", str(absent), "failed (1)"], ["skipped the measurement", "floor: passed"]),
        ("full gate, blank ONLY_STAGES", absent, holds, ["--only-stages", "   ", "--base", str(base)], 1,
         ["FAIL no measurement", "no number lowered", "failed (1)"], ["skipped the measurement", "floor: passed"]),
        ("full gate, separators-only ONLY_STAGES", absent, holds, ["--only-stages", " , , ", "--base", str(base)],
         1, ["FAIL no measurement", "no number lowered", "failed (1)"], ["skipped the measurement", "floor: passed"]),
        ("full gate, tabs newlines and commas", absent, holds, ["--only-stages", ",\t,\n\r,", "--base", str(base)],
         1, ["FAIL no measurement", "failed (1)"], ["skipped the measurement", "floor: passed"]),
        ("full gate, separators-only and a lowered floor", absent, lowers, ["--only-stages", ",", "--base", str(base)],
         1, ["FAIL no measurement", "lowers the base", "failed (2)"], ["skipped the measurement"]),
        ("full gate, floor lowered", absent, lowers, ["--base", str(base)], 1,
         ["FAIL no measurement", "lowers the base", "failed (2)"], ["floor: passed"]),
        ("limited build holds", absent, holds, ["--only-stages", "unit-01", "--base", str(base)], 0,
         ["skipped the measurement: ONLY_STAGES (unit-01)", "no number lowered", "floor: passed"], ["FAIL"]),
        ("limited build lowers", absent, lowers, ["--only-stages", "l2-02", "--base", str(base)], 1,
         ["skipped the measurement", "FAIL spend lines"], ["FAIL no measurement"]),
        ("limited build, commas and no spaces", absent, holds, ["--only-stages", ",unit-01,,l2-02,", "--base", str(base)],
         0, ["skipped the measurement: ONLY_STAGES (unit-01 l2-02)", "no number lowered", "floor: passed"], ["FAIL"]),
        ("full gate, data at the floor", present, holds, [], 0, ["floor: passed"], ["skipped", "FAIL"]),
        ("full gate, data below the floor", below, holds, [], 1, ["FAIL judges lines"], ["skipped"]),
    ]
    for name, areas, floor, extra, want_code, carries, lacks in table:
        code, out = _check(capsys, areas, floor, *extra)
        assert code == want_code, f"checkpoint '{name}': exit {code}: {out}"
        for needle in carries:
            assert needle in out, f"checkpoint '{name}': {needle!r} missing from {out}"
        for needle in lacks:
            assert needle not in out, f"checkpoint '{name}': {needle!r} present in {out}"


def test_only_stages_is_read_as_the_jenkinsfile_reads_it_and_skips_only_the_measurement(tmp_path, capsys):
    """`stage_words` is the Jenkinsfile's splitWords (split on runs of commas and ASCII whitespace,
    empty pieces dropped); `stages` exits 0 for a limited build and 1 for a full gate, so the shell
    asks it instead of testing the raw string. A limited build skips the measurement and still
    compares the floor file with the base."""
    # (checkpoint, selector, the stage names it holds)
    table = [
        ("empty", "", []), ("blank", "   ", []), ("separators only", " , , ", []),
        ("every ASCII separator", ",\t,\n\r,\x0b\f", []),
        ("one stage", "unit-01", ["unit-01"]), ("space separated", "unit-01 l2-02", ["unit-01", "l2-02"]),
        ("commas, no spaces", ",unit-01,,l2-02,", ["unit-01", "l2-02"]), ("tab", "gate\textended", ["gate", "extended"]),
        # Java's \s is ASCII: a no-break space is part of a word in the Jenkinsfile, so it is here too
        ("no-break space", "\u00a0", ["\u00a0"]),
    ]
    for name, selector, words in table:
        assert cf.stage_words(selector) == words, f"checkpoint '{name}': {cf.stage_words(selector)}"
        code, out = _run(capsys, "stages", "--only-stages", selector)
        assert code == (0 if words else 1), f"checkpoint '{name}': exit {code}: {out}"
        assert ("full gate" in out) == (not words), f"checkpoint '{name}': {out}"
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
    base and runs `check` in the step's container with the build's ONLY_STAGES, which only
    coverage_floor.py interprets, the way the Jenkinsfile does."""
    script = (REPO / "ci" / "jenkins-coverage.sh").read_text()
    assert "git show refs/remotes/origin/main:ci/coverage-floor.json" in script
    check = re.search(r"coverage_floor\.py check [^\n]*", script)
    assert check, "the coverage step never runs the floor check"
    for flag in ("--areas coverage/areas.json", "--floor ci/coverage-floor.json",
                 "--base coverage/base-floor.json", "--only-stages"):
        assert flag in check.group(0)
    assert "-e ONLY_STAGES" in script
    # Every limited-or-full decision in the step goes through coverage_floor.py (check or stages): a
    # shell test of the raw string would call " , , " limited where the Jenkinsfile ran the full gate.
    code = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))
    assert not re.search(r"\[\s+-[nz]\s+\"?\$\{?ONLY_STAGES", code), "a shell test of the raw ONLY_STAGES"
    assert re.search(r"if \S*python ci/coverage_floor\.py stages --only-stages \"\$\{ONLY_STAGES:-\}\"", code)
    # That reading matches the Jenkinsfile only while it still splits ONLY_STAGES on `/[\\s,]+/`
    # through splitWords and drops empty pieces: a change there must change STAGE_SEPARATORS too.
    jenkinsfile = (REPO / "Jenkinsfile").read_text(encoding="utf-8")
    split = re.search(r"def splitWords\(String v\) \{(.*?)\n\}", jenkinsfile, re.S)
    assert split, "the Jenkinsfile has no splitWords"
    assert "v.split(/[\\s,]+/)" in split.group(1) and "if (parts[i])" in split.group(1), split.group(1)
    assert re.search(r"def onlyStages\(\) \{\s*return splitWords\(params\.ONLY_STAGES \?: ''\)", jenkinsfile)
    assert all(cf.STAGE_SEPARATORS.fullmatch(c) for c in " \t\n\x0b\f\r,")
    assert not any(cf.STAGE_SEPARATORS.fullmatch(c) for c in "\u00a0\u2003\x1c-_")


# A `docker` that records `run` and executes the container's command here, with the container's
# own PATH (its python is this interpreter): the step's flags are parsed the way docker reads them.
DOCKER_STUB = f"""#!{sys.executable}
import json, os, subprocess, sys
args = sys.argv[1:]
with open(os.environ["FAKE_DOCKER_LOG"], "a") as fh:
    fh.write(json.dumps(args) + "\\n")
if args[:1] != ["run"]:
    sys.exit(0)
i, env, cwd = 1, dict(os.environ), None
while args[i].startswith("-"):
    flag = args[i]
    if flag in ("--user", "-e", "-v", "-w", "--name", "--label"):
        value = args[i + 1]
        i += 2
        if flag == "-e":
            key, _, val = value.partition("=")
            env[key] = val if "=" in value else os.environ.get(key, "")
        elif flag == "-w":
            cwd = value
    else:
        i += 1
env["PATH"] = os.environ["FAKE_CONTAINER_PATH"]
sys.exit(subprocess.run(args[i + 1:], env=env, cwd=cwd).returncode)
"""


@pytest.fixture
def checkout(tmp_path):
    """A controller checkout of a branch, cloned from a bare origin whose main carries a floor file
    (written by the test through `push_main_floor`), and an environment with the docker stub."""
    git_env = {"GIT_CONFIG_NOSYSTEM": "1", "HOME": str(tmp_path / "home"),
               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    origin, seed, ws = tmp_path / "origin.git", tmp_path / "seed", tmp_path / "ws"
    base_env = {**os.environ, **git_env}

    def run(cwd, *args):
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, timeout=60, env=base_env)

    run(tmp_path, "init", "--quiet", "--bare", "--initial-branch=main", str(origin))
    run(tmp_path, "clone", "--quiet", str(origin), str(seed))
    (seed / "README").write_text("x")
    run(seed, "add", "README")
    run(seed, "commit", "--quiet", "-m", "first")
    run(seed, "push", "--quiet", "origin", "HEAD:main")

    def push_main_floor(**numbers):
        (seed / "ci").mkdir(exist_ok=True)
        _floor(seed / "ci", "coverage-floor.json", **numbers)
        run(seed, "add", "ci/coverage-floor.json")
        run(seed, "commit", "--quiet", "-m", "floor")
        run(seed, "push", "--quiet", "origin", "HEAD:main")

    run(tmp_path, "clone", "--quiet", "--single-branch", "--branch", "main", str(origin), str(ws))
    run(ws, "checkout", "--quiet", "-b", "feature")
    (ws / "ci").mkdir()
    shutil.copy(REPO / "ci" / "coverage_floor.py", ws / "ci" / "coverage_floor.py")
    bindir, container = tmp_path / "agent-bin", tmp_path / "container-bin"
    bindir.mkdir()
    container.mkdir()
    docker = bindir / "docker"
    docker.write_text(DOCKER_STUB)
    docker.chmod(docker.stat().st_mode | stat.S_IXUSR)
    for name in ("python", "python3"):
        (container / name).symlink_to(sys.executable)
    env = {**base_env, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
           "FAKE_CONTAINER_PATH": f"{container}{os.pathsep}/usr/bin{os.pathsep}/bin",
           "FAKE_DOCKER_LOG": str(tmp_path / "docker.log"), "WHEELHOUSE": str(tmp_path / "wheelhouse"),
           "WORKSPACE": str(ws)}
    env.pop("ONLY_STAGES", None)
    return ws, env, push_main_floor


def _coverage_step(ws: Path, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(["sh", str(REPO / "ci" / "jenkins-coverage.sh"), "python:3.12.3"], cwd=ws,
                          env=env, capture_output=True, text=True, timeout=120)


def test_a_limited_gate_step_compares_with_origin_mains_floor_when_no_shard_left_data(checkout):
    """A build limited by ONLY_STAGES and no shard data file, and the checkout's floor file lowers
    origin/main's: the step still fetches main, runs the check (in the step's container), skips the
    measurement with a message and fails naming the area the floor file lowers."""
    ws, env, push_main_floor = checkout
    push_main_floor(judges=(90.0, 80.0), spend=(95.0, 90.0))
    _floor(ws / "ci", "coverage-floor.json", judges=(90.0, 80.0), spend=(94.0, 90.0))
    proc = _coverage_step(ws, {**env, "ONLY_STAGES": "unit-01"})
    out = proc.stdout + proc.stderr
    assert proc.returncode != 0, out
    assert "no shard left a coverage data file" in out
    assert "base is ci/coverage-floor.json of origin/main" in out
    assert "skipped the measurement: ONLY_STAGES (unit-01)" in out
    failing = [line for line in out.splitlines() if "FAIL" in line]
    assert len(failing) == 1 and "spend" in failing[0] and "lines" in failing[0], out
    runs = [json.loads(line) for line in Path(env["FAKE_DOCKER_LOG"]).read_text().splitlines()]
    assert [r[:4] for r in runs] == [["run", "--rm", "--user", "1000:1000"]], runs
    assert not (ws / "coverage" / "areas.json").exists()
    # the same limited build, with a floor that holds against origin/main: the measurement is skipped, it passes
    _floor(ws / "ci", "coverage-floor.json", judges=(90.5, 80.0), spend=(95.0, 90.0))
    proc = _coverage_step(ws, {**env, "ONLY_STAGES": "unit-01 l2-02"})
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "skipped the measurement: ONLY_STAGES (unit-01 l2-02)" in out
    assert "no number lowered" in out and "coverage floor: passed" in out


def test_a_full_gate_step_fails_when_no_shard_left_data_even_if_the_floor_holds(checkout):
    """No ONLY_STAGES, or one the Jenkinsfile's splitWords finds no stage name in (it then runs every
    stage): the controller took the no-data path with every shard expected, so the build fails naming
    the missing measurement, whether the floor file agrees with origin/main or lowers it."""
    ws, env, push_main_floor = checkout
    push_main_floor(judges=(90.0, 80.0))
    _floor(ws / "ci", "coverage-floor.json", judges=(90.5, 80.0))
    proc = _coverage_step(ws, env)
    out = proc.stdout + proc.stderr
    assert proc.returncode != 0, out
    assert "no shard left a coverage data file" in out
    assert "no number lowered" in out
    assert "FAIL no measurement" in out and "no data" in out
    assert "skipped the measurement" not in out and "coverage floor: passed" not in out
    for name, selector in (("blank", "   "), ("separators only", " , , "), ("tab newline comma", ",\t,\n")):
        proc = _coverage_step(ws, {**env, "ONLY_STAGES": selector})
        out = proc.stdout + proc.stderr
        assert proc.returncode != 0, f"checkpoint '{name}': {out}"
        assert "no number lowered" in out and "FAIL no measurement" in out, f"checkpoint '{name}': {out}"
        assert "skipped the measurement" not in out and "floor: passed" not in out, f"checkpoint '{name}': {out}"
    _floor(ws / "ci", "coverage-floor.json", judges=(89.0, 80.0))
    proc = _coverage_step(ws, env)
    out = proc.stdout + proc.stderr
    assert proc.returncode != 0 and "FAIL no measurement" in out and "lowers the base" in out, out
