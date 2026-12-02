"""Task 018 (#67/#83 families): `tests/conftest.py`'s autouse `hermetic_environment`
(which replaced the in-process HOME fixture) pins `PYTHONUSERBASE` alongside
`HOME`, to the same `_USER_BASE` `with_ralphd_importable()` already derives
from the real ambient HOME at import -- not a second, independent
derivation that could drift from it.

Without this, an in-process test that overrides `HOME` (the fixture is
autouse, so this is every test by default) moves *user* site-packages on a
`pip install --user -e .` layout, the in-process shape of #67's defect: any
import that happens to resolve through user site AFTER the override took
effect would fail, not because the code is wrong but because the test
harness quietly relocated the interpreter's own dependency shelf out from
under it.

Two directions, mirroring the one opt-out the fixture has (the `ambient`
marker, which only an e2e test may carry, so the second direction is proven on a
planted e2e module rather than carried by a test here):

  * an ordinary test (no marker): PYTHONUSERBASE is pinned to `_USER_BASE`;
  * an `ambient`-marked e2e test: PYTHONUSERBASE (and HOME) are left exactly as
    the outer environment had them.
"""

from __future__ import annotations

import os

import pytest

from tests.conftest import _USER_BASE
from tests.hermetic_probe import run_planted

pytest_plugins = ["pytester"]

# xdist_group (task 003, G.3): an AMBIENT_HOME-family module -- keeps this
# module's tests on one worker under a loaded parallel (`-n 8`) run rather
# than racing another AMBIENT_HOME/nested-pytest module over the real
# ambient $HOME on a different worker.
pytestmark = pytest.mark.xdist_group(name="ambient_home")

def test_ordinary_test_gets_pythonuserbase_pinned_by_the_fixture():
    assert os.environ.get("PYTHONUSERBASE") == _USER_BASE


def test_ambient_home_marked_test_keeps_its_own_pythonuserbase_untouched(pytester, monkeypatch):
    """The one opt-out (the `ambient` marker, honoured at tests/e2e/ only) leaves HOME *and*
    PYTHONUSERBASE alike as the outer environment had them. Proven on a planted e2e module
    through the real fixture, under an outer environment that names both."""
    monkeypatch.setenv("PYTHONUSERBASE", "/ambient/userbase-sentinel")
    monkeypatch.setenv("HOME", "/ambient/home-sentinel")
    result = run_planted(pytester, "tests/e2e/test_planted_ambient_userbase.py", (
        "import os\n"
        "import pytest\n"
        "\n"
        "\n"
        "@pytest.mark.ambient\n"
        "def test_the_marker_leaves_the_environment_alone():\n"
        "    assert os.environ.get('PYTHONUSERBASE') == '/ambient/userbase-sentinel'\n"
        "    assert os.environ['HOME'] == '/ambient/home-sentinel'\n"))
    result.assert_outcomes(passed=1)
