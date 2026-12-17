"""v0.35 (#303): every Allure result carries its tier and its test module.

`tests/conftest.py` labels each result: the tier (`docker`, `browser` or `nightly` for a node of
one of those lanes, else the layer its directory names) is the Allure parent suite and the test
module is the suite. The nodes below run a child pytest (pytester) whose conftest reuses the REAL
collection hook from `tests/conftest.py`, with the allure-pytest plugin writing results to a
directory; the labels are read back out of those result files, one node per tier. A child
process, not an in-process run, so the child's listener cannot write into the results of a
parent run that itself uses `--alluredir`.

The tier names the labels carry are the ones a selection uses, so this module also holds the check that
the retired-tier guard reads a tracked recipe or pytest configuration as the real tools do:
`test_the_retired_tier_cases_match_real_bash_and_real_pytest`.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tests import retired_tier_cases
from tests.event_wait import scaled

pytest_plugins = ["pytester"]
pytestmark = pytest.mark.gate  # the gate runs these nodes, as it ran them below e2e

REPO = Path(__file__).resolve().parent.parent.parent

_BODY = "def test_node():\n    assert True\n"

# module file (relative path) -> (source, tier expected)
_CHILD_MODULES = {
    "tests/unit/test_unit_node.py": (_BODY, "unit"),
    "tests/component/engine/test_component_node.py": (_BODY, "component"),
    "tests/e2e/test_e2e_node.py": (_BODY, "e2e"),
    "tests/e2e/test_docker_flow.py": ("import pytest\n\n@pytest.mark.docker\n" + _BODY, "docker"),
    "tests/e2e/test_browser_flow.py": ("import pytest\n\n@pytest.mark.browser\n" + _BODY, "browser"),
    "tests/component/engine/test_nightly_node.py": ("import pytest\n\n@pytest.mark.nightly\n" + _BODY, "nightly"),
}


def _run_child(pytester) -> list[dict]:
    pytester.makeini(
        "[pytest]\nmarkers =\n    unit: layer\n    component: layer\n    e2e: layer\n"
        "    docker: lane\n    browser: lane\n    nightly: lane\n")
    pytester.makeconftest(
        "import sys\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "from tests.conftest import pytest_collection_modifyitems  # noqa: F401\n")
    for rel, (source, _tier) in _CHILD_MODULES.items():
        path = pytester.path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    out = pytester.path / "allure-results"
    result = pytester.runpytest_subprocess(
        "-p", "no:cacheprovider", "-p", "no:xdist", "-q", "--alluredir", str(out), "tests")
    result.assert_outcomes(passed=len(_CHILD_MODULES))
    return [json.loads(p.read_text()) for p in sorted(out.glob("*-result.json"))]


def _label(result: dict, name: str) -> list[str]:
    return [lab["value"] for lab in result["labels"] if lab["name"] == name]


def test_each_tier_node_has_its_tier_as_parent_suite_and_its_module_as_suite(pytester):
    assert sorted(t for _s, t in _CHILD_MODULES.values()) == [
        "browser", "component", "docker", "e2e", "nightly", "unit"]  # all six tiers are exercised
    results = _run_child(pytester)
    by_module = {_label(r, "suite")[0]: r for r in results}
    assert sorted(by_module) == sorted(Path(rel).stem for rel in _CHILD_MODULES)
    for rel, (_source, tier) in _CHILD_MODULES.items():
        result = by_module[Path(rel).stem]
        assert _label(result, "parentSuite") == [tier], rel
        assert _label(result, "suite") == [Path(rel).stem], rel


def test_the_dev_extra_lists_allure_pytest():
    cfg = tomllib.loads((REPO / "pyproject.toml").read_text())
    dev = cfg["project"]["optional-dependencies"]["dev"]
    assert any(d.startswith("allure-pytest") for d in dev)


# --- the retired-tier guard's recorded cases, against the real tools ----------------------------

_LANES = ("docker", "browser", "nightly")
_RETIRED = (retired_tier_cases.FAST, retired_tier_cases.SMOKE)
_EXPAND = retired_tier_cases.expand


def _items_module() -> str:
    """Items for every combination of lanes (and one docker item whose keyword value is the first
    retired name), each plain, with each retired marker bare, and with it carrying a keyword
    argument. An expression names a retired marker when its presence changes what is selected."""
    lines = ["import pytest", ""]
    bases = [tuple(lane for bit, lane in enumerate(_LANES) if mask >> bit & 1) for mask in range(8)]
    for index, lanes in enumerate([*bases, (f"docker(mode='{_RETIRED[0]}')",)]):
        variants = [("plain", None)]
        variants += [(f"{name}_{kind}", f"{name}{args}") for name in _RETIRED
                     for kind, args in (("bare", ""), ("kw", "(x=1)"))]
        for variant, mark in variants:
            lines += [f"@pytest.mark.{lane}" for lane in lanes]
            lines += [f"@pytest.mark.{mark}"] if mark else []
            lines.append(f"def test_b{index}_{variant}():\n    pass\n")
    return "\n".join(lines)


def _real_pytest(tmp: Path, *args: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "GIT_"))}
    return subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-p", "no:xdist", *args],
                          cwd=tmp, env=env, capture_output=True, text=True, timeout=scaled(120))


def _bash_argv(text: str, tmp: Path) -> list[str]:
    """The words real bash makes of the recipe's one command, the function it names printing them
    (inside a command substitution `echo` is bash's own, so the substitution yields its output)."""
    script = tmp / "recipe.sh"
    script.write_text("show() { printf '%s\\0' \"${FUNCNAME[1]}\" \"$@\"; }\n"
                      "pytest() { show \"$@\"; }\npython() { show \"$@\"; }\n"
                      "echo() { if (( BASH_SUBSHELL )); then builtin echo \"$@\"; else show \"$@\"; fi; }\n"
                      + _EXPAND(text), encoding="utf-8")
    out = subprocess.run(["bash", str(script)], cwd=tmp, capture_output=True, check=True,
                         timeout=scaled(30)).stdout
    return out.decode().split("\0")[:-1]


def _registered(tmp: Path, *args: str) -> tuple[str, ...]:
    done = _real_pytest(tmp, "--markers", *args)
    assert done.returncode == 0, (done.stdout[-300:], done.stderr[-300:])
    listed = set(re.findall(r"^@pytest\.mark\.(\w+)", done.stdout, re.MULTILINE))
    return tuple(sorted(name for name in _RETIRED if name in listed))


def _selected(argv: list[str], tmp: Path) -> tuple[str, ...]:
    """The retired names real `pytest --collect-only` over the items depends on, for `argv`."""
    args = argv[1:]
    if argv[0] == "echo":
        return ()
    if argv[0] == "python":
        assert args[:2] == ["-m", "pytest"], argv
        args = args[2:]
    registered = "".join(f"    {name}\n" for name in (*_LANES, *_RETIRED))
    (tmp / "pytest.ini").write_text(f"[pytest]\nmarkers =\n{registered}", encoding="utf-8")
    (tmp / "test_items.py").write_text(_items_module(), encoding="utf-8")
    done = _real_pytest(tmp, "--collect-only", "-c", str(tmp / "pytest.ini"), "--rootdir", str(tmp),
                        *args, "test_items.py")
    assert done.returncode in (0, 5), (argv, done.stdout[-300:], done.stderr[-300:])
    chosen = set(re.findall(r"\btest_(b\d+_[a-z_]+)", done.stdout))
    return tuple(sorted({name for index in range(9) for name in _RETIRED
                         if any((f"b{index}_{name}_{kind}" in chosen) != (f"b{index}_plain" in chosen)
                                for kind in ("bare", "kw"))}))


def test_the_retired_tier_cases_match_real_bash_and_real_pytest(tmp_path):
    """Nothing the guard's cases expect is hand-written: real bash decodes each recorded line and
    real pytest says which retired names its selection or marker registration depends on."""
    def derive_shell(item):
        number, case = item
        tmp = tmp_path / f"shell{number}"
        tmp.mkdir()
        argv = _bash_argv(case.text, tmp)
        if case.option == "-m":
            return argv, _selected(argv, tmp)
        (tmp / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
        return argv, _registered(tmp, *argv[1:])

    def derive_config(item):
        number, case = item
        tmp = tmp_path / f"config{number}"
        tmp.mkdir()
        (tmp / case.rel).write_text(_EXPAND(case.text), encoding="utf-8")
        return _registered(tmp)

    with ThreadPoolExecutor(max_workers=6) as pool:
        shell = list(pool.map(derive_shell, enumerate(retired_tier_cases.SHELL_CASES)))
        config = list(pool.map(derive_config, enumerate(retired_tier_cases.CONFIG_CASES)))
    for case, (argv, names) in zip(retired_tier_cases.SHELL_CASES, shell):
        assert (argv, names) == (list(map(_EXPAND, case.argv)), tuple(map(_EXPAND, case.names))), case.name
    for case, names in zip(retired_tier_cases.CONFIG_CASES, config):
        assert names == tuple(map(_EXPAND, case.names)), case.name
    assert any(case.names for case in retired_tier_cases.SHELL_CASES)
    assert any(not case.names for case in retired_tier_cases.SHELL_CASES)
