"""Which tests run against a mutant (docs/testing.md "Mutation testing"): `ci/mutation.py` maps
each mutated function to the tests that execute it, from per-test coverage contexts, hands that
map to mutmut as its stats, and runs the mapped tests with PYTHONPATH at the mutants tree's `src`.

Everything runs over a small fixture package under tmp_path: functions `f` and `g` and the tests
`test_f` and `test_g`. The coverage data is real: a plain driver script measures the unmutated
fixture package with coverage.py, switching to one test's context at a time, which is what
`--cov-context=test` records for a pytest run. The same driver runs a test against a mutant, so
the kill is a real process failing on the mutated code; the suite itself starts no second pytest.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]


def _load():
    spec = importlib.util.spec_from_file_location("mutation", REPO / "ci" / "mutation.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mutation = _load()

TABLE = {"src/ralphd/": "engine", "src/ralphd/engine/pricing.py": "spend"}
PRICING = '''\
def f(x):
    return x + 1


def g(x):
    return x * 2
'''
TESTS = '''\
from ralphd.engine.pricing import f, g


def test_f():
    assert f(1) == 2


def test_g():
    assert g(3) == 6


def test_f_again():
    assert f(4) == 5
'''
MODULE = "tests/unit/test_pricing.py"
TEST_F, TEST_G, TEST_F_AGAIN = (f"{MODULE}::{name}" for name in ("test_f", "test_g", "test_f_again"))

# Runs fixture tests by id in one process. `cover`: measured by coverage.py, one context per test
# (the shape of `--cov-context=test`). `run`: plain, exit 1 on the first failing test. The fixture
# package comes right after the PYTHONPATH entries (and before the environment's own `ralphd`), so
# a PYTHONPATH in the environment wins over it.
DRIVER = '''\
import importlib.util, os, sys

root, mode, data, *ids = sys.argv[1:]
pythonpath = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
sys.path.insert(1 + len(pythonpath), os.path.join(root, "src"))
if mode == "cover":
    import coverage
    cov = coverage.Coverage(data_file=data, include=[os.path.join(os.path.realpath(root), "src", "*")])
    cov.start()


def load(rel):
    spec = importlib.util.spec_from_file_location("fixture_tests", os.path.join(root, rel))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


for test in ids:
    rel, name = test.split("::")
    module = load(rel)
    if mode == "cover":
        cov.switch_context(test + "|run")
    getattr(module, name)()
if mode == "cover":
    cov.stop()
    cov.save()
'''


def _tree(root: Path) -> Path:
    layers = root / "tests" / "data" / "layers"
    layers.mkdir(parents=True)
    (layers / "area-table.json").write_text(json.dumps(TABLE))
    pkg = root / "src" / "ralphd"
    (pkg / "engine").mkdir(parents=True)
    (pkg / "engine" / "pricing.py").write_text(PRICING)
    (pkg / "__init__.py").write_text("")
    (root / "tests" / "unit").mkdir(parents=True)
    (root / MODULE).write_text(TESTS)
    return root


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items()
            if not k.startswith(("COVERAGE", "PYTHONPATH", "MUTANT_UNDER_TEST", "PYTEST"))}


@pytest.fixture
def fixture(tmp_path):
    root = _tree(tmp_path / "pkg")
    (tmp_path / "driver.py").write_text(DRIVER)
    return root


def _driver(root: Path, *argv: str) -> list[str]:
    return [sys.executable, str(root.parent / "driver.py"), str(root), *argv]


def _cover(root: Path, *tests: str) -> Path:
    data = root.parent / "coverage.data"
    subprocess.run(_driver(root, "cover", str(data), *tests), cwd=root, env=_clean_env(), check=True)
    return data


def _runner(root: Path):
    return lambda tests: _driver(root, "run", "-", *tests)


def _generate(root: Path):
    out = root.parent / "out"
    manifest = mutation.generate(root, "spend", out)
    return manifest, out


def _by_function(manifest: dict, function: str) -> list[dict]:
    return [m for m in manifest["mutants"] if m["function"] == function]


def test_every_mutant_of_a_function_is_mapped_to_exactly_the_tests_that_execute_it(fixture):
    manifest, _out = _generate(fixture)
    assert _by_function(manifest, "x_f") and _by_function(manifest, "x_g")

    tests = mutation.test_map(fixture, manifest, _cover(fixture, TEST_F, TEST_G))

    for mutant in _by_function(manifest, "x_f"):
        assert tests[mutant["id"].rpartition("__mutmut_")[0]] == {TEST_F}
    for mutant in _by_function(manifest, "x_g"):
        assert tests[mutant["id"].rpartition("__mutmut_")[0]] == {TEST_G}
    assert set(tests) == {"ralphd.engine.pricing.x_f", "ralphd.engine.pricing.x_g"}


def test_mutmut_reads_the_test_map_as_its_stats(fixture, monkeypatch):
    from mutmut.state import reset_state, state
    from mutmut.stats import load_stats

    manifest, out = _generate(fixture)
    tests = mutation.test_map(fixture, manifest, _cover(fixture, TEST_F, TEST_G))
    mutation.write_stats(out / "mutants", tests, {TEST_F: 0.5, TEST_G: 0.25})

    monkeypatch.chdir(out)
    reset_state()
    try:
        assert load_stats() is True
        assert state().tests_by_mangled_function_name["ralphd.engine.pricing.x_f"] == {TEST_F}
        assert state().tests_by_mangled_function_name["ralphd.engine.pricing.x_g"] == {TEST_G}
        assert state().duration_by_test == {TEST_F: 0.5, TEST_G: 0.25}
        assert state().stats_time == 0.75
    finally:
        reset_state()


def test_a_mutant_is_killed_through_the_mutants_tree_and_the_unmutated_package_passes(fixture):
    manifest, out = _generate(fixture)
    tree = out / "mutants"
    mutation.complete_tree(fixture, tree)
    mutants = _by_function(manifest, "x_f")
    assert mutants

    # without PYTHONPATH the tests import the unmutated package, and pass
    clean = subprocess.run(_runner(fixture)([TEST_F]), cwd=fixture, env=_clean_env())
    assert clean.returncode == 0

    # with PYTHONPATH at the tree's src the same test imports the mutated copy, and fails
    for mutant in mutants:
        result = mutation.run_mutant(fixture, tree, mutant["id"], [TEST_F], command=_runner(fixture),
                                     env=_clean_env())
        assert result.status == "killed", (mutant["id"], result.output)
        assert "AssertionError" in result.output  # killed by the test failing, not by a crash
    env = mutation.mutant_env(tree, mutants[0]["id"], _clean_env())
    assert env["PYTHONPATH"].split(os.pathsep)[0] == str((tree / "src").resolve())
    assert env["MUTANT_UNDER_TEST"] == mutants[0]["id"]

    # a test that does not execute the mutated function does not see it: the mutant survives it
    survived = mutation.run_mutant(fixture, tree, mutants[0]["id"], [TEST_G],
                                   command=_runner(fixture), env=_clean_env())
    assert survived.status == "survived"
    assert mutation.run_mutant(fixture, tree, mutants[0]["id"], [], env=_clean_env()).status == "no tests"

    # The real package, imported from a tree complete_tree built, finds its checkout data in the tree, as it
    # does next to the repository's src: build 30's install shards stopped at the clean pass because it did
    # not (no skills source, no job image to derive, an unknowable staleness verdict, `ralphd:dev` as the
    # run image). The tree keeps its own (here: marked) copy of an area file and adds only CHECKOUT_DATA,
    # which holds no area's source.
    real = fixture.parent / "real" / "mutants"
    mutation.complete_tree(REPO, real)
    mutated = real / "src" / "ralphd" / "cli" / "image.py"
    mutated.write_text(mutated.read_text() + "\n# a mutated copy\n")
    mutation.complete_tree(REPO, real)
    assert mutated.read_text().endswith("# a mutated copy\n"), "complete_tree never replaces a mutated copy"
    sources = {f for area in ("judges", "spend", "hub", "install", "container", "distributed")
               for f in mutation.area_files(REPO, area)}
    for name in mutation.CHECKOUT_DATA:
        assert (real / name).exists() == (REPO / name).exists(), name
        copied = [p.relative_to(real).as_posix() for p in [real / name, *(real / name).rglob("*")] if p.is_file()]
        assert not sources.intersection(copied), f"{name} holds an area's source"
    probe = (
        "import json, ralphd\n"
        "from ralphd.cli import image, main\n"
        "root, source_hash = main.current_source_hash()\n"
        "supply = image.find_inputs()\n"
        "print(json.dumps({'package': ralphd.__file__, 'source_root': str(image.source_root()),\n"
        "    'skills': str(main._skills_install_source_dir()), 'inputs': supply.kind,\n"
        "    'buildable': supply.buildable, 'derived_from': str(image.derive(supply.root, 'ubuntu:24.04').root),\n"
        "    'hash': [str(root), source_hash],\n"
        "    'staleness': main.image_staleness(image.image_tag(source_hash), source_hash=source_hash,\n"
        "                                      present=True)['staleness'],\n"
        "    'run_image': image.image_tag(source_hash) if source_hash else main.DEFAULT_IMAGE}))\n")
    env = mutation.mutant_env(real, "ralphd.cli.image.x_source_root__mutmut_1", _clean_env())
    done = subprocess.run([sys.executable, "-c", probe], cwd=REPO, env=env, capture_output=True, text=True,
                          timeout=120)
    assert done.returncode == 0, done.stderr
    seen = json.loads(done.stdout)
    assert Path(seen["package"]).resolve().is_relative_to(real.resolve())
    assert seen["source_root"] == str(real.resolve())
    assert seen["skills"] == str(real.resolve() / "skills" / "ralphd")
    assert seen["inputs"] == "checkout" and seen["buildable"] is True
    assert seen["derived_from"] == str(real.resolve())
    from ralphd.cli import image
    assert seen["hash"] == [str(real.resolve()), image.hash_image_inputs(real).hash]
    assert seen["staleness"] == "fresh"
    assert seen["run_image"] == image.image_tag(seen["hash"][1]) != "ralphd:dev"


def test_a_run_past_its_timeout_is_a_timeout_and_a_crash_is_not_a_kill(fixture):
    manifest, out = _generate(fixture)
    mutation.complete_tree(fixture, out / "mutants")
    mutant = manifest["mutants"][0]["id"]

    def forever(tests):
        return [sys.executable, "-c", "import threading; threading.Event().wait()"]

    def refuses(tests):
        return [sys.executable, "-c", "raise SystemExit(4)"]

    assert mutation.run_mutant(fixture, out / "mutants", mutant, [TEST_F], command=forever,
                               timeout=0.5, env=_clean_env()).status == "timeout"
    assert mutation.run_mutant(fixture, out / "mutants", mutant, [TEST_F], command=refuses,
                               env=_clean_env()).status == "suspicious"


def test_the_mutation_pytest_command_stops_at_the_first_failure_and_names_the_mapped_tests():
    argv = mutation.pytest_command([TEST_F, TEST_G], python="py", per_test_timeout=30)
    assert " ".join(argv[:3]) == "py -m pytest" and "-x" in argv and "--timeout=30" in argv
    assert argv[-2:] == [TEST_F, TEST_G]


def test_the_coverage_run_is_per_test_over_the_unit_and_component_layers():
    argv = mutation.coverage_command(REPO, Path("junit.xml"), jobs=3, python="py")
    assert "--cov-context=test" in argv and "--cov=ralphd" in argv
    assert argv[-2:] == ["tests/unit", "tests/component"]
    assert "-rfE" in argv, "a clean run that fails names the tests that failed"
    assert "--maxfail=25" in argv, "a run that is not clean stops early: its map is refused anyway"
    assert argv[argv.index("-n") + 1] == "3"
    assert any(a.startswith("--cov-config=") and a.endswith("ci/coveragerc") for a in argv)


def test_a_test_in_the_exclude_list_is_absent_from_the_stats(fixture, tmp_path):
    manifest, _out = _generate(fixture)
    data = _cover(fixture, TEST_F, TEST_G, TEST_F_AGAIN)
    function = "ralphd.engine.pricing.x_f"

    assert mutation.test_map(fixture, manifest, data)[function] == {TEST_F, TEST_F_AGAIN}

    excluded = tmp_path / "exclude.txt"
    excluded.write_text(f"# comment\n\n{TEST_F_AGAIN}  # trailing\n")
    entries = mutation.read_excludes(excluded)
    assert entries == [TEST_F_AGAIN]
    tests = mutation.test_map(fixture, manifest, data, entries)
    assert tests[function] == {TEST_F}
    assert all(TEST_F_AGAIN not in names for names in tests.values())

    # an entry is a test, a parametrized test of it, a class, or a whole module
    assert mutation.is_excluded(f"{TEST_F_AGAIN}[a-1]", entries)
    assert mutation.is_excluded(f"{MODULE}::TestC::test_x", [MODULE])
    assert mutation.is_excluded(f"{MODULE}::TestC::test_x", [f"{MODULE}::TestC"])
    assert not mutation.is_excluded(TEST_F, entries)
    assert not mutation.is_excluded(f"{TEST_F_AGAIN}_more", entries)


READER = '''\
import inspect
from pathlib import Path

import pytest

from ralphd.engine import pricing as mod
from ralphd.engine.pricing import f

REPO = Path(__file__).resolve().parents[2]
SOURCES = REPO / "src" / "pkg"
PROMPTS = SOURCES / "prompts"
MOD_PY = SOURCES / "mod.py"


def test_reads_the_source_by_path():
    assert (SOURCES / "mod.py").read_text()


def test_reads_it_through_a_helper(tmp_path):
    assert _all_sources()


def _all_sources():
    return [p.read_text() for p in sorted(SOURCES.rglob("*.py"))]


def _offences(path, *, designated=None):
    return path.read_text().count("x") if path != designated else 0


def test_reads_through_a_helper_parameter():
    assert _offences(MOD_PY) >= 0


def test_compares_a_source_path_it_never_reads(tmp_path):
    planted = tmp_path / "rogue.py"
    planted.write_text("x = 1\\n")
    assert _offences(planted, designated=MOD_PY) == 1


@pytest.mark.parametrize("path", sorted(SOURCES.rglob("*.py")))
def test_reads_each_parametrized_source(path):
    assert path.read_text() is not None


def test_reads_the_imported_function_source():
    assert "def f" in inspect.getsource(f)


def test_reads_the_imported_module_file():
    assert Path(mod.__file__).read_text()


def test_lists_the_package_without_reading_it():
    assert sorted(p.name for p in Path(mod.__file__).parent.glob("*.py"))


def test_reads_prompts_only():
    assert (SOURCES / "prompt.md").exists()
    assert (PROMPTS / "verdict.md").read_text()


def test_builds_its_own_src(tmp_path):
    assert (tmp_path / "src" / "mod.py").parent


def _own_repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "engine.py").write_text("ENGINE = 1\\n")
    return repo


def test_writes_and_reads_the_src_of_a_repo_it_built(tmp_path):
    repo = _own_repo(tmp_path)
    (repo / "src" / "engine.py").write_text("ENGINE = 2\\n")
    assert (repo / "src" / "engine.py").read_text() == f(repo)


def test_hands_the_checkout_to_the_product():
    assert f(REPO / "src") is None


class TestGroup:
    def test_scans(self):
        assert self._scan()

    def test_plain(self):
        assert 1

    def _scan(self):
        return [p.read_text() for p in REPO.glob("src/**/*.py")]
'''
READS = {"test_reads_the_source_by_path", "test_reads_it_through_a_helper",
         "test_reads_through_a_helper_parameter", "test_reads_each_parametrized_source",
         "test_reads_the_imported_function_source", "test_reads_the_imported_module_file",
         "TestGroup::test_scans"}
NOT_READS = {"test_compares_a_source_path_it_never_reads", "test_lists_the_package_without_reading_it",
             "test_reads_prompts_only", "test_builds_its_own_src",
             "test_writes_and_reads_the_src_of_a_repo_it_built", "test_hands_the_checkout_to_the_product",
             "TestGroup::test_plain"}


def _guard_root(tmp_path: Path, entries: list[str]) -> Path:
    root = tmp_path / "guard"
    (root / "tests" / "unit").mkdir(parents=True)
    (root / "tests" / "component").mkdir(parents=True)
    (root / "ci").mkdir()
    (root / "tests" / "unit" / "test_reads.py").write_text(READER)
    (root / "ci" / "mutation-exclude.txt").write_text("".join(f"{e}\n" for e in entries))
    return root


def test_the_detector_finds_the_tests_that_read_src_by_path_and_no_others():
    found = mutation.module_tests(READER)
    assert {name for name, reads in found.items() if reads} == READS
    assert set(found) == READS | NOT_READS


def test_the_exclude_list_guard_passes_on_the_checked_in_list():
    entries = mutation.read_excludes(REPO / "ci" / "mutation-exclude.txt")
    assert entries, "the repository has tests that read src/ by path"
    assert mutation.main(["excludes", "--root", str(REPO)]) == 0


def test_the_exclude_list_guard_passes_when_the_list_is_what_the_tests_call_for(tmp_path):
    entries = [f"tests/unit/test_reads.py::{name}" for name in sorted(READS)]
    root = _guard_root(tmp_path, entries)
    assert mutation.reader_entries(root) == entries
    assert mutation.main(["excludes", "--root", str(root)]) == 0


def test_the_exclude_list_guard_fails_naming_an_entry_that_names_no_test(tmp_path, capsys):
    planted = "tests/unit/test_gone.py::test_that_does_not_exist"
    entries = [f"tests/unit/test_reads.py::{name}" for name in sorted(READS)] + [planted]
    root = _guard_root(tmp_path, entries)

    assert mutation.main(["excludes", "--root", str(root)]) != 0
    err = capsys.readouterr().err
    assert planted in err and "stale entry" in err
    # a test that exists in its module but is not a test is as stale as a missing module
    entries[-1] = "tests/unit/test_reads.py::test_not_there"
    (root / "ci" / "mutation-exclude.txt").write_text("".join(f"{e}\n" for e in entries))
    assert mutation.main(["excludes", "--root", str(root)]) != 0
    assert "tests/unit/test_reads.py::test_not_there" in capsys.readouterr().err


def test_the_exclude_list_guard_fails_for_a_listed_test_that_reads_nothing_and_an_unlisted_reader(
        tmp_path, capsys):
    # a `tmp_path / "repo" / "src"` is the test's own repository, never the checkout: that test
    # exercises the imported code, so an entry naming it fails like any other non-reader
    own = "tests/unit/test_reads.py::test_writes_and_reads_the_src_of_a_repo_it_built"
    root = _guard_root(tmp_path, ["tests/unit/test_reads.py::test_reads_prompts_only", own,
                                  "tests/unit/test_reads.py::test_reads_the_source_by_path"])

    assert mutation.main(["excludes", "--root", str(root)]) != 0
    err = capsys.readouterr().err
    assert "tests/unit/test_reads.py::test_reads_prompts_only: " in err
    assert "does not read src by path" in err
    assert f"{own}: {own} does not read src by path" in err
    assert "tests/unit/test_reads.py::TestGroup::test_scans: reads src by path and is not in" in err
    assert "tests/unit/test_reads.py::test_reads_it_through_a_helper: reads src by path" in err
