"""There is no rerun policy: a failing test fails once, whatever markers it carries.

The `flaky_infra` marker and the one-rerun hook that backed it are gone, and so is the
`pytest-rerunfailures` dev dependency. Each node below runs in a child pytest (pytester) whose
own conftest reuses the REAL collection hook from `tests/conftest.py` and records, at collection
finish, every marker each node carries. What is pinned is that the shipped hook adds no marker
and that nothing reruns a planted failing test: the child runs with the rerun plugin switched
off (`-p no:rerunfailures`), so the result does not depend on whether a stale environment still
has it installed.

CI's one retry of a whole node block on another agent (the Jenkinsfile's twoTries) is not a test rerun:
it runs a stage's whole session again on another agent, and a stage that passes only there is reported as
retried in the CI summary and on the build page (tests/component/docs/test_jenkinsfile_gate_guard.py).
"""
from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

pytest_plugins = ["pytester"]

REPO = Path(__file__).resolve().parent.parent.parent.parent

_TRACKED_BODY = (
    "    marker = Path('attempts.txt')\n"
    "    n = int(marker.read_text()) if marker.exists() else 0\n"
    "    marker.write_text(str(n + 1))\n"
    "    assert n >= {needed}, f'attempt {{n + 1}} fails'\n"
)

_RECORD_MARKERS = (
    "import json\n"
    "def pytest_collection_finish(session):\n"
    "    out = {item.name: [[m.name, dict(m.kwargs)] for m in item.iter_markers()]\n"
    "           for item in session.items}\n"
    "    open('markers.json', 'w').write(json.dumps(out))\n"
)


def _child(pytester, *, module_marks: str = "", class_marks: str = "",
           func_marks: str = "", in_class: bool = False, needed: int):
    """A child whose single node carries the given markers at each level."""
    body = _TRACKED_BODY.format(needed=needed)
    if in_class:
        node = f"{class_marks}class TestNode:\n{func_marks}    def test_node(self):\n"
        node += "".join("    " + line + "\n" for line in body.splitlines())
    else:
        node = f"{func_marks}def test_node():\n{body}"
    src = f"import pytest\nfrom pathlib import Path\n{module_marks}\n{node}"
    pytester.makeini("[pytest]\nmarkers =\n    docker: lane\n    browser: lane\n    nightly: lane\n")
    pytester.makeconftest(
        "import sys\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "from tests.conftest import pytest_collection_modifyitems  # noqa: F401\n"
        + _RECORD_MARKERS)
    pytester.makepyfile(test_child=src)
    return pytester.runpytest_subprocess(
        "-p", "no:cacheprovider", "-p", "no:xdist", "-p", "no:rerunfailures",
        "-W", "ignore::pytest.PytestUnknownMarkWarning", "-rR", "-q")


def _attempts(pytester) -> str:
    return (pytester.path / "attempts.txt").read_text()


def _flaky_markers(pytester) -> list[dict]:
    """The `flaky` marker arguments the node carries, in the order pytest sees them."""
    recorded = json.loads((pytester.path / "markers.json").read_text())
    return [kwargs for name, kwargs in recorded["test_node"] if name == "flaky"]


def _assert_failed_once_without_rerun(pytester, result) -> None:
    result.assert_outcomes(failed=1)
    assert "RERUN" not in result.stdout.str()
    assert "rerun" not in result.stdout.str().splitlines()[-1]
    assert _attempts(pytester) == "1"


def test_a_fail_once_node_carrying_the_retired_marker_fails_and_is_not_rerun(pytester):
    result = _child(pytester, needed=1, func_marks="@pytest.mark.flaky_infra\n")
    _assert_failed_once_without_rerun(pytester, result)
    assert _flaky_markers(pytester) == []


def test_the_same_fail_once_node_unmarked_fails(pytester):
    result = _child(pytester, needed=1)
    _assert_failed_once_without_rerun(pytester, result)
    assert _flaky_markers(pytester) == []


def test_a_fail_twice_node_carrying_the_retired_marker_runs_once(pytester):
    result = _child(pytester, needed=2, func_marks="@pytest.mark.flaky_infra\n")
    _assert_failed_once_without_rerun(pytester, result)
    assert _flaky_markers(pytester) == []


def test_the_marker_is_not_registered_and_the_dev_extra_does_not_list_rerunfailures():
    cfg = tomllib.loads((REPO / "pyproject.toml").read_text())
    markers = cfg["tool"]["pytest"]["ini_options"]["markers"]
    assert not any(m.startswith("flaky_infra") for m in markers)
    dev = cfg["project"]["optional-dependencies"]["dev"]
    assert not any("rerunfailures" in d for d in dev)


def test_no_global_reruns_in_pyproject_or_the_ci_pipeline():
    pattern = re.compile(r"--reruns|reruns\s*=|--only-rerun|rerunfailures", re.I)
    cfg = (REPO / "pyproject.toml").read_text()
    ini = tomllib.loads(cfg)["tool"]["pytest"]["ini_options"]
    assert not pattern.search(str(ini.get("addopts", "")))
    assert "reruns" not in ini
    ci = [REPO / "Jenkinsfile", *sorted((REPO / "ci").glob("jenkins-*.sh"))]
    assert len(ci) > 1
    for path in ci:
        assert not re.search(r"--reruns|--only-rerun", path.read_text()), path.name
    # the shared conftest holds neither a rerun hook nor the Allure stamp that served it
    conftest = (REPO / "tests" / "conftest.py").read_text()
    assert "flaky" not in conftest
    assert "rerun" not in conftest.lower()


def test_the_two_pty_and_signal_nodes_live_in_e2e_without_the_marker():
    for module, name in (
        ("test_cli_logs_pty_termios.py", "test_sigint_restores_termios_mode"),
        ("test_cli_logs_signal.py",
         "test_sigint_during_follow_exits_clean_no_traceback"),
    ):
        assert not (REPO / "tests" / "component" / "cli" / module).exists(), module
        text = (REPO / "tests" / "e2e" / module).read_text()
        m = re.search(r"((?:@[^\n]+\n)*)def " + name + r"\(", text)
        assert m, (module, name)
        assert "flaky" not in m.group(1), (module, name)


# ---------------------------------------------------------------------------
# A node's own `flaky` markers (direct, class, module) reach the plugin exactly as
# written: the hook neither puts a marker in front of them, nor widens, narrows or
# removes them. The child has the rerun plugin off, so each node also fails once.
# ---------------------------------------------------------------------------

def test_a_retired_marker_node_with_a_direct_flaky_marker_gets_no_marker_in_front(pytester):
    result = _child(
        pytester, needed=9,
        func_marks="@pytest.mark.flaky_infra\n@pytest.mark.flaky(reruns=5)\n")
    _assert_failed_once_without_rerun(pytester, result)
    assert _flaky_markers(pytester) == [{"reruns": 5}]


def test_the_decorator_order_of_flaky_and_the_retired_marker_does_not_matter(pytester):
    result = _child(
        pytester, needed=9,
        func_marks="@pytest.mark.flaky(reruns=5)\n@pytest.mark.flaky_infra\n")
    _assert_failed_once_without_rerun(pytester, result)
    assert _flaky_markers(pytester) == [{"reruns": 5}]


def test_an_inherited_module_flaky_marker_is_left_as_written_on_a_retired_marker_node(pytester):
    result = _child(
        pytester, needed=9,
        module_marks="pytestmark = pytest.mark.flaky(reruns=4)\n",
        func_marks="@pytest.mark.flaky_infra\n")
    _assert_failed_once_without_rerun(pytester, result)
    assert _flaky_markers(pytester) == [{"reruns": 4}]


def test_an_inherited_class_flaky_marker_is_left_as_written_on_a_retired_marker_node(pytester):
    result = _child(
        pytester, needed=9, in_class=True,
        class_marks="@pytest.mark.flaky(reruns=3)\n",
        func_marks="    @pytest.mark.flaky_infra\n")
    _assert_failed_once_without_rerun(pytester, result)
    assert _flaky_markers(pytester) == [{"reruns": 3}]


def test_a_retired_marker_inherited_from_the_module_grants_no_rerun_and_adds_no_marker(pytester):
    result = _child(
        pytester, needed=9,
        module_marks="pytestmark = [pytest.mark.flaky_infra, pytest.mark.flaky(reruns=6)]\n")
    _assert_failed_once_without_rerun(pytester, result)
    assert _flaky_markers(pytester) == [{"reruns": 6}]


def test_a_zero_rerun_flaky_marker_on_a_retired_marker_node_stays_zero(pytester):
    result = _child(
        pytester, needed=1,
        func_marks="@pytest.mark.flaky_infra\n@pytest.mark.flaky(reruns=0)\n")
    _assert_failed_once_without_rerun(pytester, result)
    assert _flaky_markers(pytester) == [{"reruns": 0}]


def test_a_flaky_condition_or_error_filter_is_left_as_written(pytester):
    result = _child(
        pytester, needed=1,
        func_marks=("@pytest.mark.flaky_infra\n"
                    "@pytest.mark.flaky(reruns=3, condition=False, only_rerun=['NeverRaised'])\n"))
    _assert_failed_once_without_rerun(pytester, result)
    assert _flaky_markers(pytester) == [
        {"reruns": 3, "condition": False, "only_rerun": ["NeverRaised"]}]


def test_a_retired_marker_node_with_a_delay_in_a_flaky_marker_keeps_that_marker_only(pytester):
    result = _child(
        pytester, needed=9,
        func_marks="@pytest.mark.flaky_infra\n@pytest.mark.flaky(reruns=4, reruns_delay=0)\n")
    _assert_failed_once_without_rerun(pytester, result)
    assert _flaky_markers(pytester) == [{"reruns": 4, "reruns_delay": 0}]


def test_an_ordinary_flaky_marker_without_the_retired_marker_is_left_as_written(pytester):
    result = _child(pytester, needed=9, func_marks="@pytest.mark.flaky(reruns=2)\n")
    _assert_failed_once_without_rerun(pytester, result)
    assert _flaky_markers(pytester) == [{"reruns": 2}]


def test_an_inherited_flaky_marker_on_an_unmarked_node_is_not_widened_or_removed(pytester):
    result = _child(
        pytester, needed=9,
        module_marks="pytestmark = pytest.mark.flaky(reruns=3)\n")
    _assert_failed_once_without_rerun(pytester, result)
    assert _flaky_markers(pytester) == [{"reruns": 3}]


def test_a_plain_unmarked_node_in_a_class_is_never_rerun(pytester):
    result = _child(pytester, needed=1, in_class=True)
    _assert_failed_once_without_rerun(pytester, result)
    assert _flaky_markers(pytester) == []
