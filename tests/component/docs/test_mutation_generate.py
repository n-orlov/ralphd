"""The mutant generator (docs/testing.md "Mutation testing"): `ci/mutation.py generate` writes, for
one area's source files only, a mutants tree and a manifest of mutant ids with mutmut 3.8.1's own
mutation code. Everything here runs over a small fixture package under tmp_path: two areas, a
file each, whose mutants are counted by reading the sources below. The sampler is proven over
synthetic id lists, because an area of three thousand mutants is not a fixture.
"""

from __future__ import annotations

import importlib.util
import json
import math
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]


def _load():
    spec = importlib.util.spec_from_file_location("mutation", REPO / "ci" / "mutation.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mutation = _load()

# The fixture package: `src/ralphd/` is the engine area, and the one file `engine/pricing.py` is
# the spend area's, so the longest key wins for it.
TABLE = {"src/ralphd/": "engine", "src/ralphd/engine/pricing.py": "spend"}
PRICING = '''\
def cost(tokens, rate):
    if tokens > 0:
        return tokens * rate
    return 0


def label():
    return "usd"


class Meter:
    def total(self, items):
        return sum(items) + 1
'''
LOOP = '''\
def tick(n):
    if n > 3:
        return n - 1
    return n + 1


def name():
    return "loop"
'''


def _tree(root: Path) -> Path:
    layers = root / "tests" / "data" / "layers"
    layers.mkdir(parents=True)
    (layers / "area-table.json").write_text(json.dumps(TABLE))
    pkg = root / "src" / "ralphd"
    (pkg / "engine").mkdir(parents=True)
    (pkg / "engine" / "pricing.py").write_text(PRICING)
    (pkg / "loop.py").write_text(LOOP)
    (pkg / "__init__.py").write_text('__version__ = "0"\n')
    return root


@pytest.fixture
def fixture_root(tmp_path):
    return _tree(tmp_path / "pkg")


def _ids(manifest):
    return [m["id"] for m in manifest["mutants"]]


def test_the_generator_pins_mutmut_3_8_1_in_the_wheelhouse_extras():
    spec = importlib.util.spec_from_file_location("wheelhouse", REPO / "ci" / "wheelhouse.py")
    wheelhouse = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wheelhouse)
    assert "mutmut==3.8.1" in wheelhouse.requirements(REPO)
    import mutmut  # noqa: F401  (the gate's venvs install it from that wheelhouse)


def test_two_seeded_runs_write_identical_manifests_and_an_area_names_no_other_areas_file(
        fixture_root, tmp_path):
    first, second = tmp_path / "one", tmp_path / "two"
    for out in (first, second):
        assert mutation.main(["generate", "--area", "spend", "--sample", "1",
                              "--root", str(fixture_root), "--out", str(out)]) == 0
    assert (first / "manifest.json").read_bytes() == (second / "manifest.json").read_bytes()

    manifest = json.loads((first / "manifest.json").read_text())
    assert manifest["area"] == "spend"
    assert manifest["files"] == ["src/ralphd/engine/pricing.py"]
    assert _ids(manifest), "the fixture's spend area has mutants"
    assert {m["file"] for m in manifest["mutants"]} == {"src/ralphd/engine/pricing.py"}
    assert all(i.startswith("ralphd.engine.pricing.") for i in _ids(manifest))
    # The tree holds the area's file mutated, and no file of the engine area.
    written = sorted(p.relative_to(first / "mutants").as_posix()
                     for p in (first / "mutants").rglob("*.py"))
    assert written == ["src/ralphd/engine/pricing.py"]
    assert "mutmut" in (first / "mutants" / "src/ralphd/engine/pricing.py").read_text()

    engine = mutation.generate(fixture_root, "engine", tmp_path / "engine")
    assert "src/ralphd/engine/pricing.py" not in engine["files"]
    assert {m["file"] for m in engine["mutants"]} == {"src/ralphd/loop.py"}


def test_an_unknown_area_and_a_sample_with_a_diff_are_refused(fixture_root, tmp_path):
    with pytest.raises(mutation.GenerateError, match="unknown area"):
        mutation.generate(fixture_root, "nowhere", tmp_path / "o")
    with pytest.raises(mutation.GenerateError, match="exclusive"):
        mutation.generate(fixture_root, "spend", tmp_path / "o", sample=1, diff="HEAD")


def test_the_real_area_table_gives_each_area_only_its_own_files():
    table = mutation.tier_layers.load_area_table(REPO)
    spend = mutation.area_files(REPO, "spend")
    assert "src/ralphd/engine/pricing.py" in spend
    assert "src/ralphd/engine/loop.py" not in spend
    for area in sorted(set(table.values())):
        for rel in mutation.area_files(REPO, area):
            assert mutation.tier_layers.area_for_path(rel, table) == area, rel


def test_an_area_of_exactly_3000_mutants_keeps_all_of_them_under_a_seed():
    per_file = {"a.py": [f"a.x_f__mutmut_{i}" for i in range(1, 1801)],
                "b.py": [f"b.x_f__mutmut_{i}" for i in range(1, 1201)]}
    assert sum(map(len, per_file.values())) == 3000
    assert mutation.sample_ids(per_file, 1) == per_file["a.py"] + per_file["b.py"]


def test_a_larger_area_keeps_20_percent_of_each_file_rounded_up_and_every_file_is_represented():
    sizes = {"a.py": 2000, "b.py": 1001, "c.py": 3}
    per_file = {p: [f"{p}.x_f__mutmut_{i}" for i in range(1, n + 1)] for p, n in sizes.items()}
    assert sum(sizes.values()) > 3000

    taken = mutation.sample_ids(per_file, 1)
    for path, n in sizes.items():
        mine = [i for i in taken if i.startswith(path + ".")]
        assert len(mine) == math.ceil(n * 0.2), path
        assert set(mine) <= set(per_file[path])
        assert len(set(mine)) == len(mine)
    # A file of three mutants is still represented, by one id.
    assert len([i for i in taken if i.startswith("c.py.")]) == 1
    assert len(taken) == 400 + 201 + 1
    # Same seed, same ids; another seed picks other ones.
    assert mutation.sample_ids(per_file, 1) == taken
    assert mutation.sample_ids(per_file, 2) != taken


def test_a_string_literal_only_mutant_carries_the_mark_and_the_others_do_not(fixture_root, tmp_path):
    manifest = mutation.generate(fixture_root, "spend", tmp_path / "o")
    by_function: dict[str, list[bool]] = {}
    for m in manifest["mutants"]:
        by_function.setdefault(m["function"], []).append(m["string_literal"])
    assert by_function["x_label"] and all(by_function["x_label"]), by_function
    assert not any(by_function["x_cost"]), by_function
    assert not any(by_function["xǁMeterǁtotal"]), by_function
    assert all(m["line"] > 0 for m in manifest["mutants"])


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   cwd=root, check=True, capture_output=True)


CAPS = '''\
def cap(spent, limit):
    return spent >= limit
'''


def _written(out: Path) -> list[str]:
    return sorted(p.relative_to(out / "mutants").as_posix() for p in (out / "mutants").rglob("*.py"))


def test_a_diff_manifest_names_only_mutants_inside_the_function_the_diff_changed(
        fixture_root, tmp_path):
    # The spend area gets a second file, which the diff leaves alone.
    table = dict(TABLE, **{"src/ralphd/engine/caps.py": "spend"})
    (fixture_root / "tests/data/layers/area-table.json").write_text(json.dumps(table))
    (fixture_root / "src/ralphd/engine/caps.py").write_text(CAPS)
    _git(fixture_root, "init", "-q")
    _git(fixture_root, "add", "-A")
    _git(fixture_root, "commit", "-q", "-m", "base")
    pricing = fixture_root / "src" / "ralphd" / "engine" / "pricing.py"
    pricing.write_text(PRICING.replace("return tokens * rate", "return tokens * rate * 2"))

    everything = mutation.generate(fixture_root, "spend", tmp_path / "all")
    scoped = mutation.generate(fixture_root, "spend", tmp_path / "diff", diff="HEAD")

    assert scoped["mode"] == "diff" and scoped["base"] == "HEAD" and scoped["seed"] is None
    assert scoped["mutants"], "the changed function has mutants"
    assert {m["function"] for m in scoped["mutants"]} == {"x_cost"}
    assert {m["file"] for m in everything["mutants"]} == {"src/ralphd/engine/caps.py",
                                                          "src/ralphd/engine/pricing.py"}
    assert {m["function"] for m in everything["mutants"]} > {"x_cost", "x_label", "x_cap"}
    assert _ids(scoped) == [i for m, i in zip(everything["mutants"], _ids(everything))
                            if m["function"] == "x_cost"]

    # Only the changed function's mutants are generated: the count says so, the unchanged file
    # is not written, and the mutated file holds no mutant of another function.
    assert scoped["generated"] == len(scoped["mutants"]) < everything["generated"]
    assert _written(tmp_path / "all") == ["src/ralphd/engine/caps.py",
                                          "src/ralphd/engine/pricing.py"]
    assert _written(tmp_path / "diff") == ["src/ralphd/engine/pricing.py"]
    code = (tmp_path / "diff" / "mutants" / "src/ralphd/engine/pricing.py").read_text()
    for mutant_id in _ids(scoped):
        assert mutant_id.rsplit(".", 1)[1] in code
    assert "x_cost__mutmut_" in code
    assert "x_label__mutmut_" not in code and "Meterǁtotal__mutmut_" not in code

    # A diff that changes no function of the area leaves nothing to mutate and writes no tree.
    pricing.write_text(PRICING)
    none = mutation.generate(fixture_root, "spend", tmp_path / "none", diff="HEAD")
    assert none["mutants"] == [] and none["generated"] == 0
    assert not (tmp_path / "none" / "mutants").exists()


def test_a_diff_is_read_by_its_hunks_and_the_base_is_rebuilt_from_them():
    text = ("diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n"
            "@@ -3,0 +4,2 @@ def f():\n+a\n+b\n"
            "@@ -9,2 +10,0 @@\n--- not a header\n-gone\n"
            "@@ -20 +21 @@\n-x\n+y\n")
    H = mutation.Hunk
    assert mutation.parse_diff(text) == {"x.py": [H(3, 0, 4, 2, ()),
                                                  H(9, 2, 10, 0, ("-- not a header", "gone")),
                                                  H(20, 1, 21, 1, ("x",))]}
    base = "1\n2\n3\n4\n5\n"
    new = "1\n4\n5b\n"  # 2 and 3 deleted after line 1, 5 replaced
    hunks = [H(2, 2, 1, 0, ("2", "3")), H(5, 1, 3, 1, ("5",))]
    assert mutation.old_source(new, hunks) == base


BOUNDARY_BASE = '''\
def untouched(a):
    return a + 1
X = 1


def edited(b):
    total = b * 2
    return total
'''


@pytest.mark.parametrize(("new_text", "changed"), [
    # The module-level line right after untouched() goes (a zero-length hunk at line 2) and
    # edited() changes: only edited() is in the diff.
    (BOUNDARY_BASE.replace("X = 1\n", "").replace("b * 2", "b * 3"), {"x_edited"}),
    # A deletion next to a function, with nothing else changed, changes no function.
    (BOUNDARY_BASE.replace("X = 1\n", ""), set()),
    # Deleting a function's last statement changes that function, though no line of its new
    # span is new.
    (BOUNDARY_BASE.replace("    return total\n", ""), {"x_edited"}),
    # A line added just past a function's end changes no function.
    (BOUNDARY_BASE.replace("X = 1\n", "X = 1\nY = 2\n"), set()),
], ids=["deletion-after-untouched-and-edit", "deletion-only", "last-statement-deleted",
        "addition-after"])
def test_a_diff_changes_a_function_only_through_lines_inside_it(tmp_path, new_text, changed):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "m.py").write_text(BOUNDARY_BASE)
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    (root / "m.py").write_text(new_text)
    hunks = mutation.parse_diff(mutation.git_diff(root, "HEAD", ["m.py"]))["m.py"]
    assert mutation.old_source(new_text, hunks) == BOUNDARY_BASE
    assert mutation.changed_functions(new_text, hunks) == changed


def test_a_deletion_next_to_an_unchanged_function_keeps_its_mutants_out_of_the_diff_tree(
        fixture_root, tmp_path):
    pricing = fixture_root / "src" / "ralphd" / "engine" / "pricing.py"
    pricing.write_text(BOUNDARY_BASE)
    _git(fixture_root, "init", "-q")
    _git(fixture_root, "add", "-A")
    _git(fixture_root, "commit", "-q", "-m", "base")
    pricing.write_text(BOUNDARY_BASE.replace("X = 1\n", "").replace("b * 2", "b * 3"))

    out = tmp_path / "diff"
    assert mutation.main(["generate", "--area", "spend", "--diff", "HEAD",
                          "--root", str(fixture_root), "--out", str(out)]) == 0
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["mutants"] and {m["function"] for m in manifest["mutants"]} == {"x_edited"}
    code = (out / "mutants" / "src/ralphd/engine/pricing.py").read_text()
    assert "x_edited__mutmut_" in code and "x_untouched__mutmut_" not in code


def test_diff_mode_never_creates_a_mutation_outside_the_changed_function(
        fixture_root, tmp_path, monkeypatch):
    # A spy on mutmut's own mutation creation: whatever the generator keeps afterwards, the
    # visitor must not create a mutation of an unchanged function in the first place.
    from mutmut.mutation.file_mutation import MutationVisitor

    created: list[str | None] = []
    create = MutationVisitor._create_mutations

    def spy(self, node):
        before = len(self.mutations)
        create(self, node)
        for m in self.mutations[before:]:
            unit = m.contained_by_top_level_function
            created.append(unit.name.value if unit is not None else None)

    monkeypatch.setattr(MutationVisitor, "_create_mutations", spy)
    _git(fixture_root, "init", "-q")
    _git(fixture_root, "add", "-A")
    _git(fixture_root, "commit", "-q", "-m", "base")
    pricing = fixture_root / "src" / "ralphd" / "engine" / "pricing.py"
    pricing.write_text(PRICING.replace("return tokens * rate", "return tokens * rate * 2"))

    scoped = mutation.generate(fixture_root, "spend", tmp_path / "diff", diff="HEAD")
    assert created and set(created) == {"cost"}
    assert len(created) == scoped["generated"] == len(scoped["mutants"])

    created.clear()
    mutation.generate(fixture_root, "spend", tmp_path / "all")
    assert {"cost", "label", "total"} <= set(created)


def test_a_reused_output_directory_holds_only_this_runs_tree(fixture_root, tmp_path):
    out = tmp_path / "out"
    (out / "mutants" / "src" / "ralphd" / "gone").mkdir(parents=True)
    (out / "mutants" / "src" / "ralphd" / "gone" / "stale.py").write_text("x = 1\n")
    (out / "keep.txt").write_text("not the generator's\n")
    mutation.generate(fixture_root, "engine", out)
    assert _written(out) == ["src/ralphd/loop.py"]

    _git(fixture_root, "init", "-q")
    _git(fixture_root, "add", "-A")
    _git(fixture_root, "commit", "-q", "-m", "base")
    pricing = fixture_root / "src" / "ralphd" / "engine" / "pricing.py"
    pricing.write_text(PRICING.replace("return tokens * rate", "return tokens * rate * 2"))
    manifest = mutation.generate(fixture_root, "spend", out, diff="HEAD")
    assert _written(out) == ["src/ralphd/engine/pricing.py"]
    assert json.loads((out / "manifest.json").read_text()) == manifest
    assert (out / "keep.txt").read_text() == "not the generator's\n"

    # A diff with nothing to mutate leaves no tree behind, not the previous run's.
    pricing.write_text(PRICING)
    mutation.generate(fixture_root, "spend", out, diff="HEAD")
    assert not (out / "mutants").exists()


def test_the_command_line_help_renders(capsys):
    with pytest.raises(SystemExit) as stop:
        mutation.main(["generate", "--help"])
    assert stop.value.code == 0
    assert "--sample" in capsys.readouterr().out
