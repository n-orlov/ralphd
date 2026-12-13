"""Planted-test plumbing for the hermetic environment fixture's nodes (docs/testing.md,
"The hermetic environment"): a `pytester` tree whose conftest imports the REAL fixture from
tests/conftest.py, so a planted test is run under exactly the fixture the suite uses.

Stdlib only, so the nodes that prove the fixture (tests/component/docs/test_hermetic_environment.py,
tests/unit/test_isolate_ambient_home_userbase.py) share one construction."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

CONFTEST = (
    "import sys\n"
    f"sys.path.insert(0, {str(REPO)!r})\n"
    "from tests.conftest import hermetic_environment, pytest_runtest_makereport  # noqa: F401\n")
# `hypothesispytest` is off in the planted session: its first import compiles the package's modules, a
# write under site-packages that the unit boundary refuses in a unit test's own process.
BASE = ["-p", "no:cacheprovider", "-p", "no:xdist", "-p", "no:rerunfailures",
        "-p", "no:hypothesispytest"]


def run_planted(pytester, where: str, body: str):
    """Run `body` as the module `where` (a path under the pytester root, e.g.
    `tests/unit/test_planted_unit.py`) through the real hermetic fixture, in-process."""
    pytester.makeconftest(CONFTEST)
    target = pytester.path / where
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    return pytester.runpytest_inprocess(*BASE, where)
