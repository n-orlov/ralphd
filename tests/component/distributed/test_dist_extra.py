"""A.2: a process that needs a module of the `dist` extra, and lacks it, exits naming the extra.

The import is blocked in the child (``sys.modules[name] = None``), so the cases hold where the module
is installed.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

from ralphd.dist import extra
from tests.event_wait import wait_bound

pytestmark = pytest.mark.component

# the command as ``python -m`` runs it, with one module that cannot be imported
_BLOCKED = """
import runpy, sys
sys.modules[sys.argv.pop(1)] = None
runpy.run_module(sys.argv.pop(1), run_name="__main__", alter_sys=True)
"""


@pytest.mark.parametrize("flags", [(), ("--init",)], ids=["start", "init"])
@pytest.mark.parametrize("process", ["controller", "worker"])
@pytest.mark.parametrize("module", extra.MODULES)
def test_a_process_without_a_module_of_the_extra_exits_naming_the_extra(tmp_path, module, process, flags) -> None:
    ended = subprocess.run(
        [sys.executable, "-c", _BLOCKED, module, f"ralphd.dist.{process}", *flags, "no-such-config.json"],
        cwd=tmp_path, capture_output=True, text=True, timeout=wait_bound(), check=False,
    )

    assert (ended.returncode, ended.stdout) == (extra.EXIT_REFUSED, "")
    assert ended.stderr == (
        f"{process}: the module {module} is missing: install the dist extra (pip install 'ralphd[dist]')\n"
    )
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("missing", ["sqlite3", "ralphd.dist.nowhere", None])
def test_another_import_that_fails_is_not_taken_for_a_missing_extra(capsys, missing) -> None:
    def load():
        raise ModuleNotFoundError("no such module", name=missing)

    with pytest.raises(ModuleNotFoundError):
        extra.run("controller", load, [])
    assert capsys.readouterr().err == ""


def test_an_entry_point_that_imports_runs_with_its_arguments() -> None:
    assert extra.run("controller", lambda: len, ["a", "b"]) == 2
