#!/usr/bin/env python3
"""Standing mutation measurement (docs/testing.md "Mutation testing"): the mutants of one area.

    ci/mutation.py generate --area AREA [--sample SEED | --diff BASE] [--root DIR] [--out DIR]

`generate` writes, for the source files of one area only, a mutants tree and a manifest of mutant
ids, with mutmut 3.8.1's own mutation code (`mutmut.mutation.file_mutation`). It never touches a
file of another area: whole-file generation of the largest engine and cli files stalls for hours,
and an area's score is a statement about that area's source.

* The area of a file is the longest key of tests/data/layers/area-table.json that is the path or a
  directory prefix of it (`tier_layers.area_for_path`). Only `*.py` files are mutated.
* An id is mutmut's mutant name, `ralphd.engine.pricing.x_cost__mutmut_3`: the module, the mangled
  function name and the mutant's index inside that function. The same source gives the same ids.
* `--sample SEED` takes every mutant of an area of at most 3,000 mutants, and otherwise 20 % of each
  source file's mutants (rounded up, so every file with a mutant is represented), chosen by a
  generator seeded with the seed and the file's path. The same seed over the same source gives the
  same ids.
* `--diff BASE` generates only the mutants inside the functions that `git diff BASE` changed in
  the area's files: mutmut's visitor never walks another function, so no other function's mutant
  is created, in the tree or in the manifest, and a file with no changed function is not written.
  A function changed when a line added to it lies in its new span or a line removed from it lay in
  its span in the base, so deleting a line next to a function leaves that function alone. A
  function's ids are the same as in a whole-area run. It takes no seed and has no sample.
* A mutant that changes only a string literal carries `"string_literal": true` in the manifest, so
  the scorer can leave it out.

The output directory (default `mutation/AREA`) holds `manifest.json` and `mutants/<repo path>`: the
mutated copy of every area file that has a mutant, in mutmut's own layout. In full and sample
mode the tree holds all of the area's mutants and the manifest says which of them the run takes;
in diff mode the tree and the manifest hold the changed functions' mutants and nothing else. A
reused output directory loses its earlier `mutants` tree and manifest first, so the tree only ever
holds this run's files.

    ci/mutation.py map --area AREA [--out DIR] [--coverage-data FILE] [--exclude FILE] [--jobs N]
    ci/mutation.py run --out DIR --mutant ID [--timeout SECONDS]
    ci/mutation.py excludes [--write]

`map` makes the generated tree runnable and hands mutmut its stats. The test map comes from one
coverage run of `tests/unit/` and `tests/component/` with `--cov-context=test` over the unmutated
source (the run is skipped when `--coverage-data` names an existing data file): a function's tests
are the ones whose context executed a line of the function's body, and mutmut's own
`mutants/mutmut-stats.json` carries that map (`tests_by_mangled_function_name`, with each test's
duration from the same run). A test named in `ci/mutation-exclude.txt` is left out of the map. The
tree is completed with the rest of `src/` so that it is a whole package.

`run` runs one mutant against the tests mapped to its function: pytest with `PYTHONPATH` at the
tree's `src` (so the package the tests import is the mutated copy) and `MUTANT_UNDER_TEST` set to
the id, and prints `killed`, `survived`, `timeout`, `no tests` or `suspicious`, with mutmut's own
meaning for the exit codes.

`ci/mutation-exclude.txt` lists the tests that read `src/` by path: they read the unmutated file
whatever `PYTHONPATH` says, so they cannot see a mutant and are never part of the map. An entry is
a test module (`tests/unit/test_x.py`) or a test (`tests/unit/test_x.py::test_name`, with a class
before the name when there is one). `excludes` is the guard: every entry names a test that exists
and reads `src/` by path, and every such test is listed. `excludes --write` rewrites the file.

The sampling, the manifest and the diff parsing need only the standard library. Generating mutants
needs mutmut (the wheelhouse installs it, ci/wheelhouse.py CI_EXTRAS); the test map reads coverage
data with coverage.py, which the wheelhouse installs too.
"""
from __future__ import annotations

import argparse
import ast
import json
import math
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import NamedTuple
from xml.etree import ElementTree

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from tests import tier_layers

# An area with at most this many mutants is mutated in full; a larger one takes SAMPLE_FRACTION of
# each file's mutants (Decision 4).
FULL_LIMIT = 3000
SAMPLE_FRACTION = 0.2
SCHEMA = 1
SOURCE_ROOT = "src/ralphd"
EXCLUDE_FILE = "ci/mutation-exclude.txt"
EXCLUDE_HEADER = """\
# The tests that read `src/` by path (ci/mutation.py, "the tests that read src by path"): they read
# the unmutated file whatever PYTHONPATH says, so no mutant can fail them, and the test map leaves
# them out. One entry per line: a test module, or `module::[Class::]test` (no parameter ids).
# `ci/mutation.py excludes` checks the list against the tests, `excludes --write` regenerates it.
# An entry is never added to hide a surviving mutant.
"""
TEST_ROOTS = ("tests/unit", "tests/component")  # the layers whose tests are mapped to mutants


class GenerateError(Exception):
    """A request that cannot be served (an unknown area, a file that does not parse, no git)."""


# --- the area's files -----------------------------------------------------------------------------

def area_files(root: Path, area: str) -> list[str]:
    """The repo-relative `*.py` files of the package that the area table assigns to `area`."""
    table = tier_layers.load_area_table(root)
    if area not in set(table.values()):
        raise GenerateError(f"unknown area {area!r}; the area table has {sorted(set(table.values()))}")
    found = []
    for path in sorted((root / SOURCE_ROOT).rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(root).as_posix()
        if tier_layers.area_for_path(rel, table) == area:
            found.append(rel)
    return found


# --- sampling -------------------------------------------------------------------------------------

def sample_ids(per_file: Mapping[str, Sequence[str]], seed: int | str,
               limit: int = FULL_LIMIT, fraction: float = SAMPLE_FRACTION) -> list[str]:
    """The ids a seeded run takes, given each source file's ids in generation order.

    An area of at most `limit` mutants keeps all of them. A larger one keeps, per file, `fraction`
    of that file's ids rounded up (so a file with any mutant keeps at least one), picked by a
    generator seeded with the seed and the file's path. The result is in file and generation order.
    """
    total = sum(len(ids) for ids in per_file.values())
    chosen: list[str] = []
    for path in sorted(per_file):
        ids = list(per_file[path])
        if total <= limit:
            chosen.extend(ids)
            continue
        keep = min(len(ids), math.ceil(len(ids) * fraction)) if ids else 0
        picks = sorted(random.Random(f"{seed}:{path}").sample(range(len(ids)), keep))
        chosen.extend(ids[i] for i in picks)
    return chosen


# --- diff mode ------------------------------------------------------------------------------------

class Hunk(NamedTuple):
    """One hunk of a `git diff -U0`: the old and the new file's line range and the removed lines.

    A range of count 0 is empty and sits after its start line (git's convention), so a pure
    insertion has `old_count == 0` and a pure deletion has `new_count == 0`."""
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    removed: tuple[str, ...]


def parse_diff(diff_text: str) -> dict[str, list[Hunk]]:
    """Repo path (new name) -> the hunks of a zero-context `git diff`, in file order.

    A hunk's body is read by its own counts, so a removed line whose text starts with `-- ` is
    never taken for a file header."""
    hunks: dict[str, list[Hunk]] = {}
    current: str | None = None
    old_left = new_left = 0
    for line in diff_text.splitlines():
        if old_left or new_left:
            if line.startswith("-") and old_left:
                old_left -= 1
                if current is not None:
                    last = hunks[current][-1]
                    hunks[current][-1] = last._replace(removed=last.removed + (line[1:],))
            elif line.startswith("+") and new_left:
                new_left -= 1
            continue  # a "\ No newline at end of file" line
        if line.startswith("+++ "):
            target = line[4:].strip()
            current = target[2:] if target.startswith("b/") else None
            if current is not None:
                hunks.setdefault(current, [])
        elif line.startswith("@@"):
            old, new = line.split("@@")[1].split()[:2]
            (old_start, old_left), (new_start, new_left) = _range(old), _range(new)
            if current is not None:
                hunks[current].append(Hunk(old_start, old_left, new_start, new_left, ()))
    return hunks


def _range(text: str) -> tuple[int, int]:
    start, _, count = text[1:].partition(",")
    return int(start), int(count) if count else 1


def old_source(new_source: str, hunks: Sequence[Hunk]) -> str:
    """The base's text of a file, rebuilt from its new text and its zero-context hunks."""
    lines = new_source.splitlines()
    old: list[str] = []
    at = 1  # the next new line not yet copied
    for hunk in hunks:
        upto = hunk.new_start + (hunk.new_count == 0)  # copy the new lines before this one
        old.extend(lines[at - 1:upto - 1])
        old.extend(hunk.removed)
        at = upto + hunk.new_count
    old.extend(lines[at - 1:])
    return "\n".join(old) + "\n"


def function_spans(source: str, *, body: bool = False) -> dict[str, tuple[int, int]]:
    """mutmut's function key (`x_name`, `xǁClassǁname`) -> the function's first and last line,
    for the module-level functions and the methods of module-level classes: the units mutmut
    mutates and hashes. With `body`, the span starts at the first statement of the body, so the
    lines that run when the function is defined (decorators, signature) are left out."""
    from mutmut.mutation.trampoline_templates import mangle_function_name

    spans: dict[str, tuple[int, int]] = {}
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            spans[mangle_function_name(name=node.name, class_name=None)] = _span(node, body)
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    key = mangle_function_name(name=item.name, class_name=node.name)
                    spans[key] = _span(item, body)
    return spans


def _span(node: ast.AST, body: bool = False) -> tuple[int, int]:
    if body:
        return node.body[0].lineno, node.end_lineno
    first = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])
    return first, node.end_lineno


def changed_functions(source: str, hunks: Sequence[Hunk]) -> set[str]:
    """The function keys of `source` (the new text) that the hunks change.

    A function changed when a line added to it is inside its new span, or a line removed from it
    was inside its span in the base (the base's text is rebuilt from the hunks), so deleting a
    function's last statement changes it and deleting a line just past its end does not."""
    added = [(h.new_start, h.new_start + h.new_count - 1) for h in hunks if h.new_count]
    removed = [(h.old_start, h.old_start + h.old_count - 1) for h in hunks if h.old_count]
    try:
        keys = _overlapping(function_spans(source), added)
    except SyntaxError:  # a file that does not parse is never mutated
        return set()
    if removed:
        try:
            base_spans = function_spans(old_source(source, hunks))
        except SyntaxError:  # a base that does not parse: a deletion between two lines of a
            base_spans = None  # function changes it
        if base_spans is None:
            gaps = [(h.new_start, h.new_start + 1) for h in hunks if not h.new_count]
            keys |= {key for key, (first, last) in function_spans(source).items()
                     if any(first <= lo and hi <= last for lo, hi in gaps)}
        else:
            keys |= _overlapping(base_spans, removed) & set(function_spans(source))
    return keys


def _overlapping(spans: Mapping[str, tuple[int, int]],
                 ranges: Sequence[tuple[int, int]]) -> set[str]:
    return {key for key, (first, last) in spans.items()
            if any(lo <= last and first <= hi for lo, hi in ranges)}


def git_diff(root: Path, base: str, files: Sequence[str]) -> str:
    """`git diff -U0 BASE -- FILES` in `root`: the base against the working tree."""
    if not files:
        return ""
    proc = subprocess.run(
        ["git", "diff", "--no-color", "--no-ext-diff", "-U0", base, "--", *files],
        cwd=root, capture_output=True, text=True)
    if proc.returncode != 0:
        raise GenerateError(f"git diff {base} failed: {proc.stderr.strip()}")
    return proc.stdout


# --- mutants --------------------------------------------------------------------------------------

def _strings_blanked(node):
    """`node` with every string literal replaced by an empty one, as source text."""
    import libcst as cst

    class Blank(cst.CSTTransformer):
        def leave_SimpleString(self, original, updated):
            return cst.SimpleString('""')

        def leave_FormattedString(self, original, updated):
            return cst.SimpleString('""')

        def leave_ConcatenatedString(self, original, updated):
            return cst.SimpleString('""')

    return cst.Module([]).code_for_node(node.visit(Blank()))


def is_string_literal_only(original, mutated) -> bool:
    """True when the mutation differs from the original in string literals alone."""
    import libcst as cst

    module = cst.Module([])
    if module.code_for_node(original) == module.code_for_node(mutated):
        return False
    return _strings_blanked(original) == _strings_blanked(mutated)


def _scoped_visitor(base):
    """mutmut's MutationVisitor, restricted to a set of units (diff mode, Decision 6).

    A unit outside the scope is not walked at all, and no code outside a unit in the scope (a
    module- or class-level statement) gets a mutation: generation itself is scoped, so nothing
    is created and then thrown away. Inside the scope the walk and the operators are mutmut's,
    so a unit's mutations, their order and so their ids are those of a whole-file run."""
    from mutmut.mutation.file_mutation import OuterFunctionProvider

    class Scoped(base):
        def __init__(self, *args, scope, skipped, **kwargs):
            super().__init__(*args, **kwargs)
            self._scope = scope
            self._skipped = skipped

        def on_visit(self, node):
            if node in self._skipped:
                return False
            return super().on_visit(node)

        def _create_mutations(self, node):
            if self.get_metadata(OuterFunctionProvider, node, None) in self._scope:
                super()._create_mutations(node)

    return Scoped


def file_mutants(rel_path: str, source: str,
                 functions: set[str] | None = None) -> tuple[str, list[dict]]:
    """The mutated source of one file and its mutants, in mutmut's order.

    Each mutant is `{"id", "file", "function", "line", "string_literal"}`. `function` is mutmut's
    function key; `line` is the first line of the mutated node in the original file.

    `functions`, when given, is the set of function keys to mutate: no mutant of any other function
    is generated, so neither the code nor the list holds one. mutmut numbers a function's mutants
    within that function, so a function's ids are the same whichever other functions are mutated.
    """
    import libcst as cst
    from libcst.metadata import MetadataWrapper, PositionProvider
    from mutmut.mutation.file_mutation import (
        MutationVisitor,
        combine_mutations_to_source,
        group_by_top_level_node,
    )
    from mutmut.mutation.mutators import mutation_operators
    from mutmut.mutation.pragma_handling import get_ignored_lines
    from mutmut.mutation.trampoline_templates import mangle_function_name
    from mutmut.utils.format_utils import get_mutant_name, mangled_name_from_mutant_name

    wrapper = MetadataWrapper(cst.parse_module(source))
    module = wrapper.module  # the copy the wrapper resolves metadata for and the visitor walks

    # mutmut's units: the module's functions and the methods of its classes, in source order,
    # each with its function key.
    units: list[tuple[cst.FunctionDef, str]] = []
    for statement in module.body:
        if isinstance(statement, cst.FunctionDef):
            units.append((statement, mangle_function_name(name=statement.name.value,
                                                          class_name=None)))
        elif isinstance(statement, cst.ClassDef) and isinstance(statement.body, cst.IndentedBlock):
            for method in statement.body.body:
                if isinstance(method, cst.FunctionDef):
                    units.append((method, mangle_function_name(name=method.name.value,
                                                               class_name=statement.name.value)))
    ignored = get_ignored_lines(rel_path, source, wrapper, None)
    if functions is None:
        visitor = MutationVisitor(mutation_operators, ignored, None)
    else:
        skipped = {node for node, key in units if key not in functions}
        units = [(node, key) for node, key in units if key in functions]
        visitor = _scoped_visitor(MutationVisitor)(
            mutation_operators, ignored, None, scope={node for node, _ in units}, skipped=skipped)
    wrapper.visit(visitor)
    positions = wrapper.resolve(PositionProvider)

    wanted = {node for node, _ in units}
    mutations = [m for m in visitor.mutations if m.contained_by_top_level_function in wanted]
    if not mutations:
        return source, []

    mutated = combine_mutations_to_source(
        module, mutations, visitor.ignored_classes, visitor.ignored_functions)

    # combine_mutations_to_source names a function's mutants 1, 2, ... in the order the visitor
    # found them, walking the units in source order.
    grouped = group_by_top_level_node(mutations)
    ordered = [m for node, _ in units for m in grouped.get(node, ())]
    if len(ordered) != len(mutated.mutant_names):
        raise GenerateError(f"{rel_path}: mutmut named {len(mutated.mutant_names)} mutants for "
                            f"{len(ordered)} mutations")

    mutants = []
    for name, mutation in zip(mutated.mutant_names, ordered, strict=True):
        mutant_id = get_mutant_name(Path(rel_path), name)
        position = positions.get(mutation.original_node)
        mutants.append({
            "id": mutant_id,
            "file": rel_path,
            "function": mangled_name_from_mutant_name(name),
            "line": position.start.line if position else 0,
            "string_literal": is_string_literal_only(mutation.original_node, mutation.mutated_node),
        })
    return mutated.code, mutants


def generate(root: Path, area: str, out: Path, *, sample: int | str | None = None,
             diff: str | None = None, diff_text: str | None = None) -> dict:
    """Write the area's mutants tree and manifest under `out`; return the manifest.

    `diff` is a git base to diff the working tree against; `diff_text` is that diff's text when the
    caller already has it (the tests do)."""
    if sample is not None and (diff is not None or diff_text is not None):
        raise GenerateError("--sample and --diff are exclusive: diff mode has no sample")
    root, out = Path(root), Path(out)
    files = area_files(root, area)
    if not files:
        raise GenerateError(f"the area {area!r} has no source file")

    changed: dict[str, set[str]] | None = None
    if diff is not None or diff_text is not None:
        text = diff_text if diff_text is not None else git_diff(root, diff, files)
        hunks = parse_diff(text)
        changed = {}
        for rel in files:
            if hunks.get(rel):
                changed[rel] = changed_functions((root / rel).read_text(encoding="utf-8"), hunks[rel])

    # A reused output directory is emptied of an earlier run's tree, so every file in the tree is
    # this run's. Only the generator's own two entries are removed, never the directory itself.
    tree = out / "mutants"
    if tree.is_dir() and not tree.is_symlink():
        shutil.rmtree(tree)
    elif tree.exists() or tree.is_symlink():
        tree.unlink()
    (out / "manifest.json").unlink(missing_ok=True)
    per_file: dict[str, list[dict]] = {}
    for rel in files:
        if changed is not None and not changed.get(rel):
            per_file[rel] = []  # diff mode: a file with no changed function is not mutated
            continue
        source = (root / rel).read_text(encoding="utf-8")
        try:
            code, mutants = file_mutants(rel, source, None if changed is None else changed[rel])
        except Exception as exc:  # a file libcst cannot parse is never mutated (mutmut copies it)
            if exc.__class__.__name__ == "ParserSyntaxError":
                per_file[rel] = []
                continue
            raise
        if mutants:
            target = tree / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(code, encoding="utf-8")
        per_file[rel] = mutants

    selected = per_file
    mode = "diff" if changed is not None else "full"
    total = sum(len(ms) for ms in per_file.values())
    if sample is not None:
        keep = set(sample_ids({rel: [m["id"] for m in ms] for rel, ms in per_file.items()}, sample))
        selected = {rel: [m for m in ms if m["id"] in keep] for rel, ms in per_file.items()}
        mode = "sample" if total > FULL_LIMIT else "full"

    manifest = {
        "schema": SCHEMA,
        "area": area,
        "mode": mode,
        "seed": sample,
        "base": diff,
        "files": files,
        "generated": total,
        "mutants": [m for rel in sorted(selected) for m in selected[rel]],
    }
    out.mkdir(parents=True, exist_ok=True)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1, ensure_ascii=False) + "\n",
                                       encoding="utf-8")
    return manifest


# --- the tests that read src by path ---------------------------------------------------------------

# A test that reads the unmutated `src/` by path cannot see a mutant, whatever PYTHONPATH says.
# Which tests do is decided statically, per test, over its own module: a test reads src by path
# when the code it reaches (itself, the module-level functions, fixtures and constants it names,
# and the methods of its class) builds a path under the repository's `src` (`REPO / "src"`, with a
# repository-looking left side) and names a Python file or a `*.py` glob.

_REPO_NAME = re.compile(r"__file__|\w*(?:REPO|ROOT|SRC|PKG)\w*|\brepo\b")


def _leftmost(node: ast.AST) -> ast.AST:
    while isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        node = node.left
    return node


def _reads_directly(node: ast.AST) -> tuple[bool, bool]:
    """(builds a path under the repository's src, names a Python file) for one subtree."""
    src = py = False
    for sub in ast.walk(node):
        if (isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.Div)
                and isinstance(sub.right, ast.Constant) and sub.right.value == "src"
                and _REPO_NAME.search(ast.unparse(_leftmost(sub)))):
            src = True
        elif (isinstance(sub, ast.Constant) and isinstance(sub.value, str)
              and sub.value.endswith(".py") and len(sub.value) < 120 and "\n" not in sub.value):
            py = True
    return src, py


def module_tests(source: str) -> dict[str, bool]:
    """Test name (`name`, or `Class::name`; no parameter ids) -> whether the test reads src by path."""
    tree = ast.parse(source)
    defs: dict[str, ast.AST] = {}
    tests: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defs[node.name] = node
            if node.name.startswith("test"):
                tests.append(node.name)
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    defs[f"{node.name}::{item.name}"] = item
                    if node.name.startswith("Test") and item.name.startswith("test"):
                        tests.append(f"{node.name}::{item.name}")
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                for name in ast.walk(target):
                    if isinstance(name, ast.Name):
                        defs.setdefault(name.id, node)
    direct = {key: _reads_directly(node) for key, node in defs.items()}

    def reached(key: str) -> set[str]:
        seen, todo = {key}, [key]
        owner = key.split("::")[0] if "::" in key else None
        while todo:
            for sub in ast.walk(defs[todo.pop()]):
                names = []
                if isinstance(sub, ast.Name):
                    names.append(sub.id)
                elif isinstance(sub, ast.arg):  # a fixture, by parameter name
                    names.append(sub.arg)
                elif (owner and isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name)
                      and sub.value.id in ("self", "cls")):
                    names.append(f"{owner}::{sub.attr}")
                for name in names:
                    if name in defs and name not in seen:
                        seen.add(name)
                        todo.append(name)
        return seen

    found = {}
    for test in tests:
        parts = [direct[k] for k in reached(test)]
        found[test] = any(s for s, _ in parts) and any(p for _, p in parts)
    return found


def _test_modules(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for base in TEST_ROOTS
                  for p in (root / base).rglob("test_*.py") if "__pycache__" not in p.parts)


def source_readers(root: Path) -> tuple[set[str], set[str]]:
    """(every test, the tests that read src by path) of the unit and component layers, as
    `tests/unit/test_x.py::[Class::]name` ids."""
    everything: set[str] = set()
    readers: set[str] = set()
    for rel in _test_modules(root):
        try:
            found = module_tests((root / rel).read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for name, reads in found.items():
            everything.add(f"{rel}::{name}")
            if reads:
                readers.add(f"{rel}::{name}")
    return everything, readers


def reader_entries(root: Path) -> list[str]:
    """The exclude list the tree calls for: a module when all of its tests read src, else its
    reading tests one by one."""
    everything, readers = source_readers(root)
    entries = []
    for rel in sorted({t.split("::")[0] for t in readers}):
        mine = {t for t in everything if t.split("::")[0] == rel}
        entries.extend([rel] if mine <= readers else sorted(mine & readers))
    return entries


def read_excludes(path: Path) -> list[str]:
    """The entries of an exclude file: one per line, `#` comments and blank lines ignored."""
    entries = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            entries.append(line)
    return entries


def is_excluded(test_id: str, entries: Sequence[str]) -> bool:
    """True when `test_id` (a node id, parameters allowed) is an entry, or inside one."""
    base = test_id.split("[", 1)[0]
    return any(base == e or base.startswith(e + "::") for e in entries)


def check_excludes(root: Path, entries: Sequence[str]) -> list[str]:
    """The problems of an exclude list, each naming its entry: an entry that names no test, an
    entry whose tests do not read src by path, and a test that reads src by path but is not listed."""
    everything, readers = source_readers(root)
    problems = []
    covered: set[str] = set()
    for entry in entries:
        mine = {t for t in everything if t == entry or t.startswith(entry + "::")}
        if not mine:
            problems.append(f"{entry}: names no test of tests/unit or tests/component (stale entry)")
            continue
        covered |= mine
        not_reading = sorted(t for t in mine if t not in readers)
        if not_reading:
            problems.append(f"{entry}: {not_reading[0]} does not read src by path")
    for test in sorted(readers - covered):
        problems.append(f"{test}: reads src by path and is not in the exclude list")
    return problems


# --- the test map ----------------------------------------------------------------------------------

_CONTEXT_SUFFIX = re.compile(r"\|(?:run|setup|teardown)$")


def test_map(root: Path, manifest: Mapping, data_file: Path,
             excluded: Sequence[str] = ()) -> dict[str, set[str]]:
    """mutmut's `tests_by_mangled_function_name` for the manifest's functions.

    `data_file` is coverage.py data from a run with per-test contexts (`--cov-context=test`) over
    the unmutated source. A function's tests are those whose context executed a line of its body;
    a test in `excluded` is left out, and so is a function no test executes."""
    from coverage import CoverageData

    root = Path(root)
    data = CoverageData(basename=str(data_file))
    data.read()
    measured = set(data.measured_files())
    functions: dict[str, dict[str, str]] = {}
    for mutant in manifest["mutants"]:
        functions.setdefault(mutant["file"], {})[mutant["function"]] = (
            mutant["id"].rpartition("__mutmut_")[0])

    found: dict[str, set[str]] = {}
    for rel, keys in sorted(functions.items()):
        name = next((c for c in (rel, str((root / rel).resolve()), str(root / rel))
                     if c in measured), None)
        if name is None:
            continue
        spans = function_spans((root / rel).read_text(encoding="utf-8"), body=True)
        contexts = data.contexts_by_lineno(name)
        for function, qualified in keys.items():
            first, last = spans[function]
            tests = {_CONTEXT_SUFFIX.sub("", context)
                     for line, found_in in contexts.items() if first <= line <= last
                     for context in found_in}
            tests = {t for t in tests if t and not is_excluded(t, excluded)}
            if tests:
                found[qualified] = tests
    return found


def junit_durations(junit: Path, root: Path) -> dict[str, float]:
    """Node id -> seconds, from a junit file of the same run (the classname is the module's
    dotted path, then the class if any)."""
    root = Path(root)
    exists: dict[str, bool] = {}
    durations: dict[str, float] = {}
    for case in ElementTree.parse(junit).getroot().iter("testcase"):
        parts = (case.get("classname") or "").split(".")
        for cut in range(len(parts), 0, -1):
            path = "/".join(parts[:cut]) + ".py"
            if exists.setdefault(path, (root / path).is_file()):
                node = "::".join([path, *parts[cut:], case.get("name") or ""])
                durations[node] = durations.get(node, 0.0) + float(case.get("time") or 0)
                break
    return durations


def write_stats(tree: Path, tests: Mapping[str, set[str]],
                durations: Mapping[str, float] | None = None) -> Path:
    """Hand the test map to mutmut as its stats: `<tree>/mutmut-stats.json`, in the format that
    `mutmut.stats.load_stats` reads (it refuses a key it does not know)."""
    durations = durations or {}
    every = sorted(set().union(*tests.values())) if tests else []
    spent = {test: durations.get(test, 0.0) for test in every}
    path = Path(tree) / "mutmut-stats.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "tests_by_mangled_function_name": {k: sorted(v) for k, v in sorted(tests.items())},
        "duration_by_test": spent,
        "stats_time": sum(spent.values()),
    }, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def complete_tree(root: Path, tree: Path) -> None:
    """Make `<tree>/src` a whole package: every file of the repository's `src/` that the tree has
    no mutated copy of is copied in, so that PYTHONPATH at `<tree>/src` imports the mutants and
    everything around them from one place."""
    root, tree = Path(root), Path(tree)
    for path in sorted((root / "src").rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        target = tree / path.relative_to(root)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)


def coverage_command(root: Path, junit: Path, jobs: int = 8,
                     python: str = sys.executable) -> list[str]:
    """The clean run whose per-test coverage contexts are the test map: the unit and component
    layers, in parallel, outside the docker, browser and nightly lanes."""
    return [python, "-m", "pytest", "-q", "-p", "no:cacheprovider",
            "-m", "not docker and not browser and not nightly",
            "-n", str(jobs), "--dist", "loadfile", "--max-worker-restart=2", "--timeout=120",
            f"--junitxml={junit}", "--cov=ralphd", f"--cov-config={Path(root) / 'ci' / 'coveragerc'}",
            "--cov-context=test", "--cov-report=", *TEST_ROOTS]


def run_coverage(root: Path, data_file: Path, junit: Path, jobs: int = 8) -> int:
    """Run `coverage_command` in `root`, writing coverage data to `data_file`; its exit status."""
    env = {k: v for k, v in os.environ.items() if k not in ("COVERAGE_CORE", "COVERAGE_RCFILE")}
    env["COVERAGE_FILE"] = str(Path(data_file).resolve())
    return subprocess.run(coverage_command(root, junit, jobs), cwd=root, env=env).returncode


# --- running a mutant ------------------------------------------------------------------------------

# mutmut's meaning of a pytest exit status (mutmut.stats.status_by_exit_code): 1 and 3 are a kill.
_STATUS = {0: "survived", 1: "killed", 3: "killed", 5: "no tests"}


class MutantRun(NamedTuple):
    status: str  # killed | survived | timeout | no tests | suspicious
    returncode: int | None
    output: str  # the tail of the run's output


def mutant_env(tree: Path, mutant_id: str, env: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment of a run against a mutant: PYTHONPATH starts with the tree's `src`, so
    `import ralphd` finds the mutated copy first, and MUTANT_UNDER_TEST names the active mutant."""
    out = dict(os.environ if env is None else env)
    src = str((Path(tree) / "src").resolve())
    out["PYTHONPATH"] = os.pathsep.join(filter(None, [src, out.get("PYTHONPATH", "")]))
    out["MUTANT_UNDER_TEST"] = mutant_id
    return out


def pytest_command(tests: Sequence[str], python: str = sys.executable,
                   per_test_timeout: int | None = None) -> list[str]:
    """The command that runs the mapped tests of one mutant: stop at the first failure."""
    argv = [python, "-m", "pytest", "-x", "-q", "-p", "no:randomly", "-p", "no:cacheprovider"]
    if per_test_timeout:
        argv.append(f"--timeout={per_test_timeout}")
    return argv + list(tests)


def run_mutant(root: Path, tree: Path, mutant_id: str, tests: Sequence[str], *,
               timeout: float | None = None, command=pytest_command,
               env: Mapping[str, str] | None = None) -> MutantRun:
    """Run `tests` in `root` against one mutant of the tree and classify the result.

    `command(tests)` builds the argv (pytest by default). A run past `timeout` seconds is killed
    with its whole process group and is a `timeout`."""
    if not tests:
        return MutantRun("no tests", None, "")
    with tempfile.TemporaryFile() as log:
        proc = subprocess.Popen(command(list(tests)), cwd=root, env=mutant_env(tree, mutant_id, env),
                                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code: int | None = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            code = None
        log.seek(0)
        tail = log.read()[-4000:].decode("utf-8", "replace")
    if code is None:
        return MutantRun("timeout", None, tail)
    return MutantRun(_STATUS.get(code, "suspicious"), code, tail)


# --- command line ---------------------------------------------------------------------------------

def _seed(text: str) -> int | str:
    return int(text) if text.lstrip("-").isdigit() else text


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mutation.py", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    gen = sub.add_parser("generate", help="the mutants tree and manifest of one area")
    gen.add_argument("--area", required=True)
    gen.add_argument("--sample", type=_seed, default=None, metavar="SEED",
                     help=f"seeded sample (everything up to {FULL_LIMIT} mutants, "
                          f"else {round(SAMPLE_FRACTION * 100)} percent per file)")
    gen.add_argument("--diff", default=None, metavar="BASE",
                     help="only the mutants inside the functions changed since BASE")
    gen.add_argument("--root", type=Path, default=REPO_ROOT)
    gen.add_argument("--out", type=Path, default=None, help="default: mutation/AREA")

    mapping = sub.add_parser("map", help="the test map of a generated area, handed to mutmut")
    mapping.add_argument("--area", required=True)
    mapping.add_argument("--root", type=Path, default=REPO_ROOT)
    mapping.add_argument("--out", type=Path, default=None, help="default: mutation/AREA")
    mapping.add_argument("--coverage-data", type=Path, default=None, metavar="FILE",
                         help="coverage data of a run with --cov-context=test "
                              "(default: OUT/coverage.data, measured if missing)")
    mapping.add_argument("--exclude", type=Path, default=None, metavar="FILE",
                         help=f"default: {EXCLUDE_FILE} in the root")
    mapping.add_argument("--jobs", type=int, default=8, help="pytest workers of the coverage run")

    run = sub.add_parser("run", help="run one mutant against its mapped tests")
    run.add_argument("--out", type=Path, required=True)
    run.add_argument("--mutant", required=True)
    run.add_argument("--root", type=Path, default=REPO_ROOT)
    run.add_argument("--timeout", type=float, default=None, metavar="SECONDS")

    excludes = sub.add_parser("excludes", help=f"check {EXCLUDE_FILE} against the tests")
    excludes.add_argument("--root", type=Path, default=REPO_ROOT)
    excludes.add_argument("--write", action="store_true", help="rewrite the file from the tests")
    args = parser.parse_args(argv)

    try:
        if args.command == "generate":
            out = args.out or Path("mutation") / args.area
            manifest = generate(args.root, args.area, out, sample=args.sample, diff=args.diff)
            print(f"{args.area}: {len(manifest['mutants'])} of {manifest['generated']} mutants "
                  f"({manifest['mode']}) -> {out}")
            return 0
        if args.command == "map":
            return _map_command(args)
        if args.command == "run":
            return _run_command(args)
        return _excludes_command(args)
    except GenerateError as exc:
        print(f"mutation.py: {exc}", file=sys.stderr)
        return 2


def _map_command(args) -> int:
    out = args.out or Path("mutation") / args.area
    root = args.root.resolve()
    manifest_path = out / "manifest.json"
    if not manifest_path.is_file():
        raise GenerateError(f"{manifest_path} is missing: run `generate --area {args.area}` first")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    data_file = args.coverage_data or out / "coverage.data"
    junit = out / "junit.xml"
    if not data_file.is_file():
        code = run_coverage(root, data_file, junit, args.jobs)
        if code != 0:
            raise GenerateError(f"the coverage run over {' and '.join(TEST_ROOTS)} exited {code}: "
                                "the test map is built from a clean run only")
    exclude = args.exclude or root / EXCLUDE_FILE
    excluded = read_excludes(exclude) if exclude.is_file() else []
    tests = test_map(root, manifest, data_file, excluded)
    durations = junit_durations(junit, root) if junit.is_file() else {}
    complete_tree(root, out / "mutants")
    stats = write_stats(out / "mutants", tests, durations)
    wanted = {m["id"].rpartition("__mutmut_")[0] for m in manifest["mutants"]}
    print(f"{args.area}: {len(tests)} of {len(wanted)} functions have tests -> {stats}")
    return 0


def _run_command(args) -> int:
    stats = json.loads((args.out / "mutants" / "mutmut-stats.json").read_text(encoding="utf-8"))
    function = args.mutant.rpartition("__mutmut_")[0]
    tests = stats["tests_by_mangled_function_name"].get(function, [])
    result = run_mutant(args.root.resolve(), args.out / "mutants", args.mutant, tests,
                        timeout=args.timeout)
    print(f"{args.mutant}: {result.status}")
    return 0


def _excludes_command(args) -> int:
    root = args.root.resolve()
    path = root / EXCLUDE_FILE
    if args.write:
        path.write_text(EXCLUDE_HEADER + "".join(f"{e}\n" for e in reader_entries(root)),
                        encoding="utf-8")
        print(f"wrote {path}")
        return 0
    problems = check_excludes(root, read_excludes(path) if path.is_file() else [])
    for problem in problems:
        print(f"{EXCLUDE_FILE}: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
