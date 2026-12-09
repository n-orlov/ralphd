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
  the area's files: no other function's mutant is in the tree or the manifest, and a file with no
  changed function is not written. A function's ids are the same as in a whole-area run. It takes
  no seed and has no sample.
* A mutant that changes only a string literal carries `"string_literal": true` in the manifest, so
  the scorer can leave it out.

The output directory (default `mutation/AREA`) holds `manifest.json` and `mutants/<repo path>`: the
mutated copy of every area file that has a mutant, in mutmut's own layout. In full and sample
mode the tree holds all of the area's mutants and the manifest says which of them the run takes;
in diff mode the tree and the manifest hold the changed functions' mutants and nothing else.

The sampling, the manifest and the diff parsing need only the standard library. Generating mutants
needs mutmut (the wheelhouse installs it, ci/wheelhouse.py CI_EXTRAS).
"""
from __future__ import annotations

import argparse
import ast
import json
import math
import random
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from tests import tier_layers

# An area with at most this many mutants is mutated in full; a larger one takes SAMPLE_FRACTION of
# each file's mutants (Decision 4).
FULL_LIMIT = 3000
SAMPLE_FRACTION = 0.2
SCHEMA = 1
SOURCE_ROOT = "src/ralphd"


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

def parse_diff_ranges(diff_text: str) -> dict[str, list[tuple[int, int]]]:
    """Repo path -> the line ranges (new file, 1-based, inclusive) a `git diff -U0` changed.

    A pure deletion changes the line it leaves behind, so it is a one-line range at that point.
    """
    ranges: dict[str, list[tuple[int, int]]] = {}
    current: str | None = None
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            current = target[2:] if target.startswith("b/") else None
            if current is not None:
                ranges.setdefault(current, [])
        elif line.startswith("@@") and current is not None:
            new = line.split("+", 1)[1].split("@@", 1)[0].split()[0]
            start, _, count = new.partition(",")
            start_n, count_n = int(start), int(count) if count else 1
            if count_n == 0:
                ranges[current].append((max(start_n, 1), max(start_n, 1)))
            else:
                ranges[current].append((start_n, start_n + count_n - 1))
    return ranges


def function_spans(source: str) -> dict[str, tuple[int, int]]:
    """mutmut's function key (`x_name`, `xǁClassǁname`) -> the function's first and last line,
    for the module-level functions and the methods of module-level classes: the units mutmut
    mutates and hashes."""
    from mutmut.mutation.trampoline_templates import mangle_function_name

    spans: dict[str, tuple[int, int]] = {}
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            spans[mangle_function_name(name=node.name, class_name=None)] = _span(node)
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    key = mangle_function_name(name=item.name, class_name=node.name)
                    spans[key] = _span(item)
    return spans


def _span(node: ast.AST) -> tuple[int, int]:
    first = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])
    return first, node.end_lineno


def changed_functions(source: str, ranges: Sequence[tuple[int, int]]) -> set[str]:
    """The function keys of `source` whose lines overlap one of the changed `ranges`."""
    return {
        key for key, (first, last) in function_spans(source).items()
        if any(lo <= last and first <= hi for lo, hi in ranges)
    }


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

    module = cst.parse_module(source)
    wrapper = MetadataWrapper(module)
    ignored = get_ignored_lines(rel_path, source, wrapper, None)
    visitor = MutationVisitor(mutation_operators, ignored, None)
    module = wrapper.visit(visitor)
    positions = wrapper.resolve(PositionProvider)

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
    if functions is not None:
        units = [(node, key) for node, key in units if key in functions]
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
        ranges = parse_diff_ranges(text)
        changed = {}
        for rel in files:
            if ranges.get(rel):
                changed[rel] = changed_functions((root / rel).read_text(encoding="utf-8"), ranges[rel])

    tree = out / "mutants"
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
    args = parser.parse_args(argv)

    out = args.out or Path("mutation") / args.area
    try:
        manifest = generate(args.root, args.area, out, sample=args.sample, diff=args.diff)
    except GenerateError as exc:
        print(f"mutation.py: {exc}", file=sys.stderr)
        return 2
    print(f"{args.area}: {len(manifest['mutants'])} of {manifest['generated']} mutants "
          f"({manifest['mode']}) -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
