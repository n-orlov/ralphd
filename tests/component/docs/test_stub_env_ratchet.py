"""The STUB_* ratchet (PRD B.4): a test module sets a `STUB_*` variable only if the checked-in,
shrink-only allowlist names it (tests/data/ratchets/stub-env-allowlist.txt).

The real tree is held to it, the allowlist is held to its frozen launch seed, and the guard is
proven on planted trees: a module that is not on the list, a stale entry, a moved module whose
line is renamed in both files, the same content under a name no list carries, and an entry
that was never a launch module. The names the planted modules set are assembled from two
halves, so this module itself sets none.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests import stub_env_ratchet as ratchet

REPO = Path(__file__).resolve().parents[3]

# The frozen seed: the test modules that set a STUB_* variable at the launch sha, keyed by the
# module paths of the tree now (a `git mv` of a listed module renames its line in both files, and
# a deleted module leaves both).
LAUNCH_SIZE = 140
LAUNCH_DIGEST = "0ce7f4ffc7950687dea8856ce179c1cd4538204a7f06ae549a9e5c412399889d"

VAR = "STUB" + "_PLANTED"
SETS_IT = f'import os\n\n\ndef test_x(monkeypatch):\n    monkeypatch.setenv("{VAR}", "1")\n'
CLEAN = "def test_x():\n    assert True\n"


def _plant(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def _tree(root: Path, modules: dict[str, str], allowed: list[str],
          launch: list[str] | None = None) -> Path:
    """A planted tree: its test modules, its allowlist and a launch seed (default: the
    allowlist as planted)."""
    seed = allowed if launch is None else launch
    files = dict(modules)
    files[f"{ratchet.DATA_DIR}/{ratchet.ALLOWLIST_FILE}"] = "".join(f"{m}\n" for m in allowed)
    files[f"{ratchet.DATA_DIR}/{ratchet.LAUNCH_FILE}"] = "".join(f"{m}\n" for m in seed)
    return _plant(root, files)


# --- the real tree ---------------------------------------------------------

# the real tree's problems, from an interpreter of its own
SCAN = (
    "import json, sys; sys.path.insert(0, sys.argv[1]); from tests import stub_env_ratchet as ratchet; "
    "json.dump(ratchet.stub_env_problems(sys.argv[1]), sys.stdout)"
)


def test_the_repository_obeys_the_stub_env_ratchet():
    # The scan parses and walks every test module. The gate's coverage tracer, which has nothing to
    # measure in it, slows that almost threefold, past the test's time limit on a slow agent.
    scan = subprocess.run(
        [sys.executable, "-I", "-c", SCAN, str(REPO)], capture_output=True, text=True, check=False,
    )
    assert scan.returncode == 0, scan.stderr
    assert json.loads(scan.stdout) == []


def test_the_launch_seed_is_frozen():
    seed = REPO / ratchet.DATA_DIR / ratchet.LAUNCH_FILE
    assert len(ratchet.launch_modules(REPO)) == LAUNCH_SIZE
    assert hashlib.sha256(seed.read_bytes()).hexdigest() == LAUNCH_DIGEST


def test_the_allowlist_is_a_subset_of_the_seed():
    seed = ratchet.launch_modules(REPO)
    stray = [e for e in ratchet.allowlist(REPO) if e not in seed]
    assert stray == []
    assert len(ratchet.allowlist(REPO)) <= len(seed)
    for entry in seed:
        assert (REPO / entry).is_file(), f"{entry}: a seed line must name a module of the tree"


def test_the_shim_proof_module_is_the_only_exemption():
    assert ratchet.SHIM_PROOF_MODULES == ("tests/component/engine/test_stub_shims.py",)
    assert (REPO / ratchet.SHIM_PROOF_MODULES[0]).is_file()


# --- what counts as setting a variable --------------------------------------

def test_setting_forms_are_found_and_reads_and_prose_are_not():
    sets = [
        f'env = {{"{VAR}": "1"}}',
        f'monkeypatch.setenv("{VAR}", "1")',
        f'env["{VAR}"] = "1"',
        f'cmd = ["docker", "run", "-e", "{VAR}=1"]',
        f'SCRUB = ("{VAR}", "OTHER")',
    ]
    for line in sets:
        assert ratchet.stub_variables(line + "\n") == {VAR}, line
    quiet = [
        f'import os\nos.environ.get("{VAR}")\n',
        f'import os\nos.environ.pop("{VAR}", None)\n',
        f'import os\nx = os.environ["{VAR}"]\n',
        f'x = "{VAR}" in {{}}\n',
        f'"""Prose naming {VAR}."""\n',
        f'# {VAR}\nx = 1\n',
        'x = "STUB" + "_SPLIT"\n',
    ]
    for source in quiet:
        assert ratchet.stub_variables(source) == set(), source


# --- the guard on planted trees ----------------------------------------------

def test_a_planted_module_off_the_allowlist_fails_the_guard(tmp_path):
    root = _tree(tmp_path, {"tests/test_old.py": SETS_IT, "tests/test_new.py": SETS_IT},
                 allowed=["tests/test_old.py"])
    problems = ratchet.stub_env_problems(root)
    assert len(problems) == 1
    assert "tests/test_new.py" in problems[0] and VAR in problems[0]


def test_a_planted_tree_with_every_setter_listed_passes(tmp_path):
    root = _tree(tmp_path, {"tests/test_old.py": SETS_IT, "tests/test_clean.py": CLEAN},
                 allowed=["tests/test_old.py"])
    assert ratchet.stub_env_problems(root) == []


def test_a_stale_entry_whose_module_no_longer_sets_one_fails_the_guard(tmp_path):
    root = _tree(tmp_path, {"tests/test_old.py": CLEAN}, allowed=["tests/test_old.py"])
    problems = ratchet.stub_env_problems(root)
    assert len(problems) == 1
    assert "tests/test_old.py" in problems[0] and "sets no STUB_* variable" in problems[0]


def test_an_entry_whose_module_is_gone_fails_the_guard(tmp_path):
    root = _tree(tmp_path, {"tests/test_other.py": CLEAN}, allowed=["tests/test_gone.py"])
    assert any("tests/test_gone.py" in p for p in ratchet.stub_env_problems(root))


def test_a_moved_module_passes_once_both_lists_carry_its_new_path(tmp_path):
    root = _tree(tmp_path, {"tests/component/engine/test_moved.py": SETS_IT},
                 allowed=["tests/component/engine/test_moved.py"])
    assert ratchet.stub_env_problems(root) == []


def test_a_module_split_across_layers_lists_each_half_that_sets_a_variable(tmp_path):
    halves = ["tests/component/engine/test_split.py", "tests/e2e/test_split_docker.py"]
    root = _tree(tmp_path, dict.fromkeys(halves, SETS_IT), allowed=halves)
    assert ratchet.stub_env_problems(root) == []


def test_a_split_half_is_stale_once_it_sets_no_variable(tmp_path):
    halves = ["tests/component/engine/test_split.py", "tests/e2e/test_split_docker.py"]
    root = _tree(tmp_path, {halves[0]: CLEAN, halves[1]: SETS_IT}, allowed=halves)
    problems = ratchet.stub_env_problems(root)
    assert len(problems) == 1 and halves[0] in problems[0] and "sets no STUB_* variable" in problems[0]


def test_a_third_module_beside_a_split_pair_still_fails(tmp_path):
    halves = ["tests/component/engine/test_split.py", "tests/e2e/test_split_docker.py"]
    root = _tree(tmp_path, {**dict.fromkeys(halves, SETS_IT), "tests/e2e/test_third.py": SETS_IT},
                 allowed=halves)
    problems = ratchet.stub_env_problems(root)
    assert len(problems) == 1 and "tests/e2e/test_third.py" in problems[0]


@pytest.mark.parametrize(("module", "entry"), [
    pytest.param("tests/component/engine/test_moved.py", "tests/test_old.py",
                 id="a moved module under its old entry"),
    pytest.param("tests/component/engine/test_other_name.py", "tests/component/engine/test_moved.py",
                 id="the same content under a name no list carries"),
])
def test_a_module_the_lists_do_not_name_is_a_new_offender_and_its_entry_is_stale(tmp_path, module, entry):
    root = _tree(tmp_path, {module: SETS_IT}, allowed=[entry])
    problems = ratchet.stub_env_problems(root)
    assert any(module in p and "not on the STUB_*" in p for p in problems)
    assert any(entry in p and "sets no STUB_* variable" in p for p in problems)


def test_an_entry_that_was_never_a_launch_module_fails(tmp_path):
    root = _tree(tmp_path, {"tests/test_old.py": SETS_IT, "tests/test_late.py": SETS_IT},
                 allowed=["tests/test_old.py", "tests/test_late.py"],
                 launch=["tests/test_old.py"])
    problems = ratchet.stub_env_problems(root)
    assert len(problems) == 1
    assert "tests/test_late.py" in problems[0] and "not a launch module" in problems[0]
