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
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]
# the gate runs these nodes, as it ran them below e2e
pytestmark = pytest.mark.gate

REPO = Path(__file__).resolve().parent.parent.parent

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


# One child session per row: (case, child kwargs, the `flaky` marker arguments the node carries).
# A node's own `flaky` markers (direct, class, module) reach the plugin exactly as written: the hook
# neither puts a marker in front of them, nor widens, narrows or removes them. The child has the
# rerun plugin off, so each node also fails once, and is never rerun, whatever it carries.
CASES = [
    ("fail-once, retired marker",
     dict(needed=1, func_marks="@pytest.mark.flaky_infra\n"), []),
    ("fail-once, unmarked",
     dict(needed=1), []),
    ("fail-twice, retired marker runs once",
     dict(needed=2, func_marks="@pytest.mark.flaky_infra\n"), []),
    ("retired marker with a direct flaky marker: no marker in front",
     dict(needed=9, func_marks="@pytest.mark.flaky_infra\n@pytest.mark.flaky(reruns=5)\n"),
     [{"reruns": 5}]),
    ("decorator order does not matter",
     dict(needed=9, func_marks="@pytest.mark.flaky(reruns=5)\n@pytest.mark.flaky_infra\n"),
     [{"reruns": 5}]),
    ("inherited module flaky marker is left as written",
     dict(needed=9, module_marks="pytestmark = pytest.mark.flaky(reruns=4)\n",
          func_marks="@pytest.mark.flaky_infra\n"),
     [{"reruns": 4}]),
    ("inherited class flaky marker is left as written",
     dict(needed=9, in_class=True, class_marks="@pytest.mark.flaky(reruns=3)\n",
          func_marks="    @pytest.mark.flaky_infra\n"),
     [{"reruns": 3}]),
    ("retired marker inherited from the module grants no rerun and adds no marker",
     dict(needed=9, module_marks=(
         "pytestmark = [pytest.mark.flaky_infra, pytest.mark.flaky(reruns=6)]\n")),
     [{"reruns": 6}]),
    ("a zero-rerun flaky marker stays zero",
     dict(needed=1, func_marks="@pytest.mark.flaky_infra\n@pytest.mark.flaky(reruns=0)\n"),
     [{"reruns": 0}]),
    ("a flaky condition or error filter is left as written",
     dict(needed=1, func_marks=(
         "@pytest.mark.flaky_infra\n"
         "@pytest.mark.flaky(reruns=3, condition=False, only_rerun=['NeverRaised'])\n")),
     [{"reruns": 3, "condition": False, "only_rerun": ["NeverRaised"]}]),
    ("a delay in a flaky marker keeps that marker only",
     dict(needed=9, func_marks=(
         "@pytest.mark.flaky_infra\n@pytest.mark.flaky(reruns=4, reruns_delay=0)\n")),
     [{"reruns": 4, "reruns_delay": 0}]),
    ("an ordinary flaky marker without the retired marker is left as written",
     dict(needed=9, func_marks="@pytest.mark.flaky(reruns=2)\n"),
     [{"reruns": 2}]),
    ("an inherited flaky marker on an unmarked node is not widened or removed",
     dict(needed=9, module_marks="pytestmark = pytest.mark.flaky(reruns=3)\n"),
     [{"reruns": 3}]),
    ("a plain unmarked node in a class is never rerun",
     dict(needed=1, in_class=True), []),
]


@pytest.mark.parametrize("child,markers", [(c, m) for _case, c, m in CASES],
                         ids=[case for case, _c, _m in CASES])
def test_a_planted_failing_node_fails_once_and_its_flaky_markers_reach_the_plugin_as_written(
        pytester, child, markers):
    result = _child(pytester, **child)
    _assert_failed_once_without_rerun(pytester, result)
    assert _flaky_markers(pytester) == markers
