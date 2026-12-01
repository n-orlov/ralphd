"""The STUB_* ratchet (PRD B.4): a test module sets a `STUB_*` variable only if the checked-in,
shrink-only allowlist names it (tests/data/ratchets/stub-env-allowlist.txt).

The real tree is held to it, the allowlist is held to its frozen launch seed, and the guard is
proven on planted trees: a module that is not on the list, a stale entry, a rename carried by
the rename map against the same content under a name the map does not carry, and an entry
that was never a launch module. The names the planted modules set are assembled from two
halves, so this module itself sets none.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from tests import stub_env_ratchet as ratchet
from tests import tier_layers

REPO = Path(__file__).resolve().parents[3]

# The frozen seed: the test modules that set a STUB_* variable at the launch sha.
LAUNCH_SIZE = 136
LAUNCH_DIGEST = "df2f31dd901e303130bda0aff55c797b5eca820e004b3c78d057a430470ec8c2"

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
          launch: list[str] | None = None, rename_map: dict[str, str] | None = None) -> Path:
    """A planted tree: its test modules, its allowlist, a launch seed (default: the allowlist
    as planted) and a rename map."""
    seed = allowed if launch is None else launch
    files = dict(modules)
    files[f"{ratchet.DATA_DIR}/{ratchet.ALLOWLIST_FILE}"] = "".join(f"{m}\n" for m in allowed)
    files[f"{ratchet.DATA_DIR}/{ratchet.LAUNCH_FILE}"] = "".join(f"{m}\n" for m in seed)
    files[f"{tier_layers.DATA_DIR}/{tier_layers.RENAME_MAP_FILE}"] = json.dumps(rename_map or {})
    return _plant(root, files)


# --- the real tree ---------------------------------------------------------

def test_the_repository_obeys_the_stub_env_ratchet():
    assert ratchet.stub_env_problems(REPO) == []


def test_the_launch_seed_is_frozen():
    seed = REPO / ratchet.DATA_DIR / ratchet.LAUNCH_FILE
    assert len(ratchet.launch_modules(REPO)) == LAUNCH_SIZE
    assert hashlib.sha256(seed.read_bytes()).hexdigest() == LAUNCH_DIGEST


def test_the_allowlist_is_a_subset_of_the_seed_through_the_rename_map():
    rename_map = tier_layers.load_rename_map(REPO)
    seed = ratchet.launch_modules(REPO)
    images = set(seed) | {tier_layers.map_id(m, rename_map) for m in seed}
    stray = [e for e in ratchet.allowlist(REPO) if e not in images]
    assert stray == []
    assert len(ratchet.allowlist(REPO)) <= len(seed)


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


def test_a_rename_carried_by_the_rename_map_passes(tmp_path):
    root = _tree(tmp_path,
                 {"tests/component/engine/test_moved.py": SETS_IT},
                 allowed=["tests/test_old.py"],
                 rename_map={"tests/test_old.py": "tests/component/engine/test_moved.py"})
    assert ratchet.stub_env_problems(root) == []


def test_a_module_split_across_layers_keeps_its_one_entry_for_both_halves(tmp_path):
    root = _tree(tmp_path,
                 {"tests/component/engine/test_split.py": SETS_IT,
                  "tests/e2e/test_split_docker.py": SETS_IT},
                 allowed=["tests/test_split.py"],
                 rename_map={"tests/test_split.py": "tests/component/engine/test_split.py",
                             "tests/test_split.py::test_x": "tests/e2e/test_split_docker.py::test_x"})
    assert ratchet.stub_env_problems(root) == []


def test_a_split_entry_is_stale_once_neither_half_sets_a_variable(tmp_path):
    root = _tree(tmp_path,
                 {"tests/component/engine/test_split.py": CLEAN,
                  "tests/e2e/test_split_docker.py": CLEAN},
                 allowed=["tests/test_split.py"],
                 rename_map={"tests/test_split.py": "tests/component/engine/test_split.py",
                             "tests/test_split.py::test_x": "tests/e2e/test_split_docker.py::test_x"})
    problems = ratchet.stub_env_problems(root)
    assert len(problems) == 1 and "sets no STUB_* variable" in problems[0]


def test_a_third_module_beside_a_split_pair_still_fails(tmp_path):
    root = _tree(tmp_path,
                 {"tests/component/engine/test_split.py": SETS_IT,
                  "tests/e2e/test_split_docker.py": SETS_IT,
                  "tests/e2e/test_third.py": SETS_IT},
                 allowed=["tests/test_split.py"],
                 rename_map={"tests/test_split.py": "tests/component/engine/test_split.py",
                             "tests/test_split.py::test_x": "tests/e2e/test_split_docker.py::test_x"})
    problems = ratchet.stub_env_problems(root)
    assert len(problems) == 1 and "tests/e2e/test_third.py" in problems[0]


def test_the_same_content_under_a_new_unmapped_name_fails(tmp_path):
    root = _tree(tmp_path,
                 {"tests/component/engine/test_other_name.py": SETS_IT},
                 allowed=["tests/test_old.py"],
                 rename_map={"tests/test_old.py": "tests/component/engine/test_moved.py"})
    problems = ratchet.stub_env_problems(root)
    assert any("tests/component/engine/test_other_name.py" in p and "not on the STUB_*" in p
               for p in problems)
    assert any("tests/test_old.py" in p and "sets no STUB_* variable" in p for p in problems)


def test_an_entry_that_was_never_a_launch_module_fails(tmp_path):
    root = _tree(tmp_path, {"tests/test_old.py": SETS_IT, "tests/test_late.py": SETS_IT},
                 allowed=["tests/test_old.py", "tests/test_late.py"],
                 launch=["tests/test_old.py"])
    problems = ratchet.stub_env_problems(root)
    assert len(problems) == 1
    assert "tests/test_late.py" in problems[0] and "not a launch module" in problems[0]
