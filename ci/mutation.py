#!/usr/bin/env python3
"""Standing mutation measurement (docs/testing.md "Mutation testing"): the mutants of one area.

    ci/mutation.py generate --area AREA [--sample SEED | --diff BASE] [--changed-since REV]
                            [--root DIR] [--out DIR]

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
* `--changed-since REV` is the paired check's second base, the commit a `BEFORE` build ran at: every
  mutant of every function that `git diff REV` changed in the area's files is in the manifest, in
  full, whatever the sample or `--diff` chose (they are generated in diff mode, by the same visitor,
  so their ids are those of a whole-area run), and the manifest's `changed_functions` lists those
  functions by mangled name. `merge` carries the list into the area's result, where `compare` leaves
  them out of the pair and scores them on their own.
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

`ci/mutation-exclude.txt` lists the tests that read `src/` by path, that is, read a Python source
file of the package as text: through the checkout (`REPO / "src/ralphd/x.py"`), where they read the
unmutated file and can never fail for a mutant, or through the import (`Path(mod.__file__)`,
`inspect.getsource`), where under `PYTHONPATH` they read the mutants tree's rewritten file and fail
for the wrong reason. Either way they are never part of the map. A test that builds its own `src/`
under `tmp_path`, only lists or compares source paths, or hands them to the product is not one of
them. An entry is a test module (`tests/unit/test_x.py`) or a test (`tests/unit/test_x.py::test_name`,
with a class before the name when there is one). `excludes` is the guard: every entry names a test
that exists and reads `src/` by path, and every such test is listed. `excludes --write` rewrites the
file.

    ci/mutation.py plan [--areas A,B|all] [--manifests DIR] [--count AREA=N ...] [--shard-minutes M]
                        [--plan FILE] [--shard-plan FILE] [--out FILE]
    ci/mutation.py plan --from BUILD [--plan FILE]

`plan` packs each area's mutants into shards for the pipeline. Every shard pays a setup (mutmut's
clean-test pass, serial in one process) and then runs its mutants, so an area takes the fewest shards
whose expected time, setup plus mutants times seconds per mutant, fits `--shard-minutes` (else
$SHARD_MINUTES, else 120). No shard's expected mutant phase is under three times its setup, so no
shard is mostly setup; an area whose mutants fit one shard is one shard, however short. The counts
come from `--count AREA=N` or from `--manifests DIR/AREA/manifest.json` (default `mutation`); an area
with no mutants has no shard.

An area whose tree `map` has made (its `DIR/AREA/mutants/mutmut-stats.json` is beside the manifest,
as the pipeline's Prepare leaves it, and no `--count` is given for it) is set up per shard: a shard
is a contiguous slice of the manifest, and its setup is the seconds (the test map's
`duration_by_test`) of the covering tests of its own runnable mutants, which is exactly the set its
clean pass runs, not the area's whole covering set. Its mutant phase is its runnable mutants (a
string-literal-only or uncovered mutant is never run) times seconds per mutant. The planner tries
every cut of the manifest, not only the most even one: the slices are the fewest whose shards all
hold both rules (each fits the target, and each mutant phase is at least three times its own setup),
with the longest as short as such slices allow, so that a slice of one file's functions pays for
that file's tests only. A target is refused only when no split of the manifest holds, and the least
target it names is the least, to a tenth of a minute, at which one does. The manifest, its ids, its
order and the sample are never changed. Each shard
in the output then also has `runnable` and `covering_tests`, and the area's `setup_seconds` is its
whole covering set (`setup_source` `covering tests`). Any other area is split evenly and every shard
is charged the area's setup, from the plan entry, else the fallback below.

Expected times come from `ci/mutation-plan.json`, per area `setup_seconds`, `seconds_per_mutant`
and `peak_rss_gb` (the peak resident size of one mutmut child). An area with no entry falls back:
setup is the recorded seconds of its covering tests (the area's `tests/component/<area>/` modules
and the unit modules that import its source) in `ci/shard-plan.json`, seconds per mutant is 2,
and a child is 2.5 GB. Where each value came from (`plan`, `fallback`, or for a setup set up per
shard `covering tests`) is part of the output, a
JSON document on stdout (or `--out`) with the areas and the flat list of shards (`id`, `area`,
`start`, `count`, expected seconds). A budget that cannot hold both rules -- a setup that leaves
no room for one mutant, or shards that fit only with a mutant phase under three times the
setup -- is refused (exit 2) with the least `--shard-minutes` that would hold, and no plan is
written.

`plan --lines` prints each shard as one tab-separated line (`id`, `area`, `start`, `count`,
expected seconds, peak disk in GB): what the pipeline's Prepare stage reads to make one branch per
shard. The peak disk is the plan's figure for what one shard of the area holds at its most (the
area's `peak_disk_gb` entry, else the stated fallback), and is also in each shard of the JSON plan
and in each area's entry. With `--out`
the JSON document is still written to the file.

`plan --from BUILD` rewrites the plan file from an archived build: BUILD is a directory holding
`mutation/<area>.json` (or `<area>.json`) results, each with a `measured` object of `setup_seconds`,
`seconds_per_mutant` and `peak_child_rss_gb` (and, when it has one, `peak_disk_gb`: the plan then
states 1.5 times it, rounded up to 0.1 GB (at least 0.1), so a shard that behaves as it did is never stopped by its
own budget). Those areas' entries are replaced and the others stay. A result that has no
`peak_disk_gb` (an archive of before the disk budget) leaves the area's existing `peak_disk_gb` in
the plan as it is, and the other measured values are still refreshed. `merge` carries the biggest
`peak_disk_gb` of the shards that have one into the area result's `measured`.

    ci/mutation.py shard --out DIR --start N --count N --result FILE [--plan FILE] [--shard-plan FILE]

`shard` runs mutants `start` .. `start + count` of a generated and mapped area (`DIR`) and writes the
shard's result: every mutant's id, file, line and outcome (`killed`, `survived`, `timeout`,
`uncovered`, `suspicious` or `string-literal`, the last one never run), and the `measured` object
`plan --from` reads. It first does the shard's setup, mutmut's clean pass: the covering tests of its
mutants, serially, once, unmutated; a failing clean pass is an error, never a result. The watchdog
below already runs during that pass. Then:

* `max_children` is the shard's memory (the cgroup limit, else `MemAvailable`) x 0.8 over the area's
  peak child RSS (GB is 2**30 bytes), rounded down and clamped to 1-6. The child RSS is the plan's
  `peak_rss_gb`; an area with no plan entry uses the peak of the shard's own clean pass, and only a
  clean pass that measured nothing falls back to 2.5. The clean-pass peak is an estimate of one
  mutant's run, not a bound: mutated code may use more memory. The result's `measured`
  `peak_child_rss_gb` is the peak over the clean pass and every mutant's run, so `plan --from`
  gives later builds the larger figure; a mutant run killed by a signal (the kernel's OOM killer)
  is `suspicious`, never a kill. It is never given by hand; it is in the result with the memory,
  its source, the child RSS and its source (`child_rss_source`: plan, clean pass or fallback), and
  one console line `mutation.py: shard: ...` prints them with the node's CPU count.
* the per-test bound is 4x the slowest clean-pass duration of the covering tests, clamped to 10-120 s,
  passed to pytest as `--timeout`; it is in the result. It is the mutation run's bound only. A mutant
  whose only failing test failed by the bound is a `timeout`, never a kill, as is a run past its wall
  time (4x its tests' clean durations plus the bound). pytest-timeout's thread method marks the
  bound with its `+++ Timeout +++` separator and stack dump; the signal method with a failure
  reading `Timeout (>Ns) from pytest-timeout.`
* the shard's disk is bounded. Everything it writes is under `OUT/scratch`: the clean pass's temporary
  files, and for each mutant run its own directory (its TMPDIR, so pytest's basetemp, and its log),
  which is removed the moment the run's outcome is recorded; the whole directory goes when the shard
  ends, however it ends. So what a shard holds is its prepared tree plus at most `max_children` runs'
  scratch, never something that grows with its mutants, and what stays per mutant is its id and
  outcome. A run whose scratch passes 2 GiB is writing without end: it is killed with its process
  group and is a `timeout`, and so is a run that exits between two looks with more than that left
  in its scratch; its log stays there until its outcome is recorded, so output counts like files. The disk watch looks before the clean pass (the workspace's file system must have
  the plan's peak and 5 GiB free), then every 15 s and as each mutant run ends: it stops the shard
  when the free space falls under 5 GiB or the shard holds more than the plan's peak, and the run
  whose end found that is not scored. On a stop it ends its
  children, removes their scratch, writes no result, prints one line `mutation.py: infrastructure
  failure: disk budget exceeded: ...` with the free space, the floor, what the shard holds and the
  budget, and exits 75: the infrastructure status of the memory stall (a test failure is 1, a refused
  request 2). A full disk found anywhere else (`ENOSPC` while the result is written, or in the clean
  pass) is the same exit with `mutation.py: infrastructure failure: no space left on device`. A mutant
  run that fails by running out of room (`No space left on device` in a failing run's output, after
  `[Errno 28]` or ending a program's own diagnostic, not quoted by an assertion) says nothing about
  its mutant: it is `suspicious`, never a kill, a survivor or a timeout (even past its 2 GiB), listed
  under `infrastructure` in the result, and the shard prints a line for it. The result's `measured.peak_disk_gb` is the larger of
  the most the shard held at any look and its worst case (the prepared tree and every child on a run as
  big as the biggest seen); `disk` has both, the budget, the floor and the biggest run's scratch.
* the memory-stall watchdog starts before the clean pass and samples `full avg10` of
  `/proc/pressure/memory` every 10 s until the shard ends. Three consecutive samples at or above 50
  stop the shard: the clean pass or the running mutants are killed, no result is written, and the
  exit status is 75 with a line starting `mutation.py: infrastructure failure`, so
  the pipeline retries the shard on another node. Without the pressure file the watchdog is off and
  a log line says so.

    ci/mutation.py merge [--out FILE] [--manifest FILE] [--sha SHA] SHARD_RESULT ...

`merge` combines the shard results of one area into `mutation/AREA.json` (or `--out`): the score,
`n`, the counts of every outcome, the threshold and every mutant's id and outcome, once each.

* score is killed / (killed + survived) as a percentage over the scored mutants, and `n` is
  killed + survived. String-literal-only mutants, uncovered mutants, timeouts and suspicious runs
  are not scored; their counts are in the result (`uncovered`, `timeout`, `string_literal`,
  `suspicious`), so a timeout never counts as a kill.
* threshold_pp is `1.96 * sqrt(2 p (1 - p) / n)` percentage points for this run's own exact
  p = killed / n (from the counts, never the rounded score) and n, rounded to 0.01 pp and floored
  at 1 pp (the least drop that counts as a regression, `compare` reads it).
* a mutant id in two shards, shards of two areas, or (with `--manifest`) a manifest mutant that no
  shard ran is refused (exit 2): the merged file holds each id exactly once.
* `measured` is the shard measurements as `plan --from` reads them: the slowest setup, the mean
  seconds per mutant weighted by each shard's mutants and the largest child RSS.
* `sha` is the commit the mutants ran at (`--sha`): a later build that names this one as its
  `BEFORE` reads it as the commit its changed functions are measured from.

    ci/mutation.py finalize [--before BEFORE] [--out FILE] [--manifest FILE] [--sha SHA] SHARD_RESULT ...
    ci/mutation.py before --dir DIR      (AREAS, MODE, SEED from the environment)

`finalize` is the pipeline's Merge step for one area: `merge`, and with `--before` (the `BEFORE`
build's `mutation/AREA.json`) `compare` of the merged result against it. `mutation/AREA.json` is
written whatever the verdict, with the comparison under its key `comparison`, and the exit status
is `compare`'s: 1 for an area that fails, 2 for a pair that is refused. `before` is the pipeline's
check of the `BEFORE` build's archived `mutation/` directory DIR before any mutant is generated:
it prints the one commit the build ran at, and exits 2 naming what is wrong when an area asked for
has no file there, a file records no sha, the files are of different shas, or the build's sample
(its seed, or diff mode) is not the one this build takes, since `compare` would refuse that pair
after the mutants had run.

    ci/mutation.py compare [--diff DIFF_RESULT] BEFORE AFTER

`compare` applies the paired check to the results of one area at two shas. BEFORE and AFTER are
`mutation/AREA.json` files of the same area (merge's output); it prints the area's before score,
after score, threshold and verdict, lists the lost kills, writes the comparison under the key
`comparison` of the AFTER file and exits 1 when the area fails (2 when the pair is refused).

* the pair is the mutants scored (killed or survived) on both sides. A mutant of a function that
  changed between the two shas leaves it, as does a mutant that is a timeout on either side; a
  mutant killed before that no test covers any more is listed apart as lost to `uncovered`. Their
  counts are reported apart (`timeout`, `uncovered`), and no timeout is ever a lost kill.
* the changed functions are those of DIFF_RESULT, the diff-mode result of the same build (mutants
  of the functions `git diff` changed between the two shas, scored at AFTER), else the AFTER
  file's `changed_functions` (mangled function names). Their mutants are scored on their own in
  the `changed` section (with DIFF_RESULT's outcomes when given, else AFTER's), which lists each of
  them by id, file, line and outcome, and the verdict never reads them.
* the verdict is `fail` when the after score of the pair is lower than the before score of the pair
  by more than the BEFORE file's recorded `threshold_pp` (never recomputed here); a drop of exactly
  the threshold passes. A pair with no scored mutant fails when BEFORE scored any.
* the mutant ids of the two files must be the same set once the changed functions are left out;
  otherwise the pair is refused, naming the first id (in sorted order) that is on one side only.
* `lost_kills` lists, by id, file and line, the mutants killed before and surviving after, whether
  or not the area passes. They are a note for review, not a ground on their own.

    ci/mutation.py validate [--root DIR]

`validate` is the pipeline's first step (ci/mutation.Jenkinsfile, stage Validate): it reads the
build parameters from the environment (AREAS, MODE, SEED, BASE, BEFORE, SHA, SHARD_MINUTES), exits 2
with a line naming the first parameter that cannot be served, and otherwise prints `areas=A,B`
(`all` resolved to every area of the area table), `mode=` and `shard_minutes=`. AREAS names areas of
the table or `all`; MODE is `sample` (with a SEED) or `diff` (with a BASE); BEFORE is empty or a
build number; SHA is empty (the branch tip) or 7 to 40 hex digits; SHARD_MINUTES is positive.

The sampling, the manifest and the diff parsing need only the standard library. Generating mutants
needs mutmut (the wheelhouse installs it, ci/wheelhouse.py CI_EXTRAS); the test map reads coverage
data with coverage.py, which the wheelhouse installs too.
"""
from __future__ import annotations

import argparse
import ast
import contextlib
import errno
import functools
import html
import itertools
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
import threading
import time
from collections.abc import Mapping, Sequence
from decimal import Decimal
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
# a Python source file of the package as text, through the checkout or through the import, so a
# mutant can either never fail them or fail them for the wrong reason, and the test map leaves them
# out. One entry per line: a test module, or `module::[Class::]test` (no parameter ids).
# `ci/mutation.py excludes` checks the list against the tests, `excludes --write` regenerates it.
# An entry is never added to hide a surviving mutant.
"""
TEST_ROOTS = ("tests/unit", "tests/component")  # the layers whose tests are mapped to mutants
PLAN_FILE = "ci/mutation-plan.json"
SHARD_PLAN_FILE = "ci/shard-plan.json"
SHARD_MINUTES_ENV = "SHARD_MINUTES"
DEFAULT_SHARD_MINUTES = 120
PLAN_SCHEMA = 1
# The stated fallbacks of an area with no entry in ci/mutation-plan.json.
FALLBACK_SECONDS_PER_MUTANT = 2.0
FALLBACK_PEAK_RSS_GB = 2.5
FALLBACK_PEAK_DISK_GB = 6.0  # the disk one shard is expected to hold at its peak: a prepared tree and six runs of the heaviest test, with headroom
DISK_HEADROOM = 1.5  # `plan --from` states a measured disk peak this many times over
SETUP_MULTIPLE = 3  # a shard's mutant phase should be at least this many times its setup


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
             diff: str | None = None, diff_text: str | None = None,
             changed_since: str | None = None, changed_since_text: str | None = None) -> dict:
    """Write the area's mutants tree and manifest under `out`; return the manifest.

    `diff` is a git base to diff the working tree against; `diff_text` is that diff's text when the
    caller already has it (the tests do).

    `changed_since` (a git revision, or `changed_since_text`, its diff) is the paired check's other
    base (the build that `BEFORE` names): every mutant of a function that changed since it is in the
    manifest whatever the sample or the diff base chose, and the manifest's `changed_functions` names
    those functions (mangled, as `compare` reads them), so the same build scores them in full."""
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

    since: dict[str, set[str]] = {}
    if changed_since is not None or changed_since_text is not None:
        text = changed_since_text if changed_since_text is not None else git_diff(root, changed_since, files)
        since_hunks = parse_diff(text)
        for rel in files:
            if since_hunks.get(rel):
                since[rel] = changed_functions((root / rel).read_text(encoding="utf-8"), since_hunks[rel])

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
        scope = None if changed is None else changed.get(rel, set()) | since.get(rel, set())
        if scope is not None and not scope:
            per_file[rel] = []  # diff mode: a file with no changed function is not mutated
            continue
        source = (root / rel).read_text(encoding="utf-8")
        try:
            code, mutants = file_mutants(rel, source, scope)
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
        selected = {rel: [m for m in ms if m["id"] in keep or m["function"] in since.get(rel, ())]
                    for rel, ms in per_file.items()}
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
    if changed_since is not None or changed_since_text is not None:
        manifest["changed_since"] = changed_since
        manifest["changed_functions"] = sorted({function_of(m["id"]) for rel in since for m in per_file[rel]
                                                if m["function"] in since[rel]})
    out.mkdir(parents=True, exist_ok=True)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1, ensure_ascii=False) + "\n",
                                       encoding="utf-8")
    return manifest


# --- the tests that read src by path ---------------------------------------------------------------

# A test reads src by path when its own code reads a Python source file of the package as text: a
# file under the checkout's `src/` (`REPO / "src/ralphd/x.py"`, `SRC.rglob("*.py")`), or a module's
# file as the import found it (`Path(mod.__file__).read_text()`, `inspect.getsource(fn)`). The
# second kind reads the mutants tree's rewritten file under PYTHONPATH and fails for the wrong
# reason; the first reads the unmutated file and can never fail for a mutant. Neither belongs in
# the test map. Which tests do is decided statically, per test, over its own module: the test, the
# module-level helpers, fixtures and constants it names and the methods of its class are followed,
# and a path counts only when it reaches a read (`read_text`/`read_bytes`/`open`, `open(p)`, a
# copy, a subprocess such as grep, or a module helper whose parameter it binds and which reads that
# parameter). A path whose value traces back to `tmp_path` (a repository the test builds for
# itself) is never the checkout; a path the test only compares, hands to the product or puts on a
# subprocess's PYTHONPATH is not read.

_REPO_NAME = re.compile(r"\w*(?:REPO|ROOT|repo|root)\w*")
_TMP_NAMES = frozenset({"tmp_path", "tmpdir", "tmp_path_factory", "tmpdir_factory"})
_TMP_CALLS = frozenset({"mkdtemp", "TemporaryDirectory", "mktemp", "gettempdir"})
_WRAPPERS = frozenset({"Path", "PurePath", "PosixPath", "str", "fspath", "sorted", "list", "tuple",
                       "iter", "reversed", "set"})
_PATH_METHODS = frozenset({"resolve", "absolute", "expanduser"})
_READ_METHODS = frozenset({"read_text", "read_bytes", "open"})
_COPIES = frozenset({"copytree", "copy", "copy2", "copyfile"})
_SUBPROCESS = frozenset({"run", "check_output", "check_call", "call", "Popen"})
# what a path value is: the checkout (root), a directory or file of unknown type under its src/,
# a Python file under its src/, a directory of the imported package, a Python file of it
ROOT, SRC, SRC_PY, PKG, PKG_PY = "root", "src", "src.py", "pkg", "pkg.py"
_RANK = {SRC_PY: 5, PKG_PY: 4, SRC: 3, PKG: 2, ROOT: 1}
_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _best(kinds) -> str | None:
    return max((k for k in kinds if k), key=_RANK.__getitem__, default=None)


def _const(node: ast.AST) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _call_name(node: ast.Call) -> str:
    return node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")


def _bindings(fn: ast.AST) -> dict[str, list[ast.AST]]:
    """Local name -> the values a function (its nested functions included) binds it to; a loop or
    comprehension variable is bound to what it iterates over."""
    binds: dict[str, list[ast.AST]] = {}
    for sub in ast.walk(fn):
        pairs = []
        if isinstance(sub, ast.Assign):
            pairs = [(t, sub.value) for t in sub.targets]
        elif isinstance(sub, (ast.AnnAssign, ast.NamedExpr)) and sub.value is not None:
            pairs = [(sub.target, sub.value)]
        elif isinstance(sub, (ast.For, ast.AsyncFor, ast.comprehension)):
            pairs = [(sub.target, sub.iter)]
        elif isinstance(sub, ast.withitem) and sub.optional_vars is not None:
            pairs = [(sub.optional_vars, sub.context_expr)]
        for target, value in pairs:
            if isinstance(target, ast.Name):
                binds.setdefault(target.id, []).append(value)
            elif isinstance(target, ast.Tuple):  # for name, path in ...: each name, the whole value
                for elt in target.elts:
                    if isinstance(elt, ast.Name):
                        binds.setdefault(elt.id, []).append(value)
    return binds


def _params(fn: ast.AST) -> list[str]:
    args = fn.args
    return [a.arg for a in args.posonlyargs + args.args + args.kwonlyargs]


def _parametrized(fn: ast.AST, name: str) -> ast.AST | None:
    """The argvalues of the `@pytest.mark.parametrize` that names parameter `name` of `fn`."""
    for deco in fn.decorator_list:
        if (isinstance(deco, ast.Call) and _call_name(deco) == "parametrize" and len(deco.args) >= 2
                and name in [n.strip() for n in (_const(deco.args[0]) or "").split(",")]):
            return deco.args[1]
    return None


def _returns(fn: ast.AST) -> list[ast.AST]:
    if isinstance(fn, ast.Lambda):
        return [fn.body]
    return [sub.value for sub in ast.walk(fn)
            if isinstance(sub, (ast.Return, ast.Yield)) and sub.value is not None]


class _Module:
    """One test module: what its top level binds, and which path values reach a read."""

    def __init__(self, defs: Mapping[str, ast.AST], imported: set[str], product: set[str]):
        self.defs = defs
        self.imported = imported
        self.product = product  # the names this module imports from the package itself
        self._binds: dict[int, dict[str, list[ast.AST]]] = {}
        self._kinds: dict[tuple[int, int, int, int], tuple[Mapping, str | None]] = {}

    def binds(self, fn: ast.AST | None) -> dict[str, list[ast.AST]]:
        if fn is None:
            return {}
        if id(fn) not in self._binds:
            self._binds[id(fn)] = _bindings(fn)
        return self._binds[id(fn)]

    def _function(self, name: str) -> ast.AST | None:
        node = self.defs.get(name)
        return node if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else None

    def from_package(self, node: ast.AST, fn: ast.AST | None, env: Mapping, depth: int = 0) -> bool:
        """Whether `node` is a module, class or function of the package (`loop`, `loop.Supervisor.x`)."""
        if depth > 40:
            return False
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            return any(self.from_package(e, fn, env, depth + 1) for e in node.elts)
        while isinstance(node, (ast.Attribute, ast.Subscript)):
            node = node.value
        if not isinstance(node, ast.Name):
            return False
        bound = self.binds(fn).get(node.id)
        if bound:
            return any(self.from_package(v, fn, env, depth + 1) for v in bound)
        if (id(fn), node.id) in env:
            value, scope = env[(id(fn), node.id)]
            return self.from_package(value, scope, env, depth + 1)
        if node.id in self.product:
            return True
        target = self.defs.get(node.id)
        if isinstance(target, (ast.Assign, ast.AnnAssign)) and target.value is not None:
            return self.from_package(target.value, None, env, depth + 1)
        return False

    def kind(self, node: ast.AST, fn: ast.AST | None, env: Mapping, depth: int = 0) -> str | None:
        """What the path value `node` (evaluated inside function `fn`) is, or None. The answer is
        a function of the four arguments, and a name bound to values that refer to each other is
        reached again and again by one walk (under branch coverage's tracer the walk over the whole
        tree took longer than a CI shard's bound), so each answer is kept; the entry holds `env`
        itself, so that its id is not reused by another mapping while the entry lives."""
        key = (id(node), id(fn), id(env), depth)
        hit = self._kinds.get(key)
        if hit is None:
            hit = self._kinds[key] = (env, self._kind(node, fn, env, depth))
        return hit[1]

    def _kind(self, node: ast.AST, fn: ast.AST | None, env: Mapping, depth: int) -> str | None:
        if depth > 40:
            return None
        if isinstance(node, ast.Name):
            if node.id in _TMP_NAMES:
                return None
            if node.id == "__file__":
                return ROOT  # the test's own file: in the checkout, and not under src/
            bound = self.binds(fn).get(node.id)
            if bound:
                return _best(self.kind(v, fn, env, depth + 1) for v in bound)
            if (id(fn), node.id) in env:
                value, scope = env[(id(fn), node.id)]
                return self.kind(value, scope, env, depth + 1)
            if fn is not None and not isinstance(fn, ast.Lambda) and node.id in _params(fn):
                values = _parametrized(fn, node.id)  # a parameter: parametrized, a fixture, or unknown
                if values is not None:
                    return self.kind(values, None, env, depth + 1)
                fixture = self._function(node.id)
                return _best(self.kind(v, fixture, env, depth + 1)
                             for v in _returns(fixture)) if fixture else None
            target = self.defs.get(node.id)
            if isinstance(target, (ast.Assign, ast.AnnAssign)) and target.value is not None:
                return self.kind(target.value, None, env, depth + 1)
            if node.id in self.imported and _REPO_NAME.fullmatch(node.id):
                return ROOT  # an imported checkout constant
            return None
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            return _best(self.kind(e, fn, env, depth + 1) for e in node.elts)
        if isinstance(node, (ast.ListComp, ast.GeneratorExp, ast.SetComp)):
            return self.kind(node.elt, fn, env, depth + 1)
        if isinstance(node, ast.IfExp):
            return _best([self.kind(node.body, fn, env, depth + 1),
                          self.kind(node.orelse, fn, env, depth + 1)])
        if isinstance(node, ast.Starred):
            return self.kind(node.value, fn, env, depth + 1)
        if isinstance(node, ast.Attribute):
            if node.attr == "__file__":
                return PKG_PY if self.from_package(node.value, fn, env) else None
            inner = self.kind(node.value, fn, env, depth + 1)
            if node.attr == "parent":
                return {PKG_PY: PKG, PKG: PKG, SRC_PY: SRC, SRC: SRC, ROOT: ROOT}.get(inner)
            return None
        if isinstance(node, ast.Subscript):
            if isinstance(node.value, ast.Attribute) and node.value.attr == "parents":
                inner = self.kind(node.value.value, fn, env, depth + 1)
                return {PKG_PY: PKG, PKG: PKG, SRC_PY: ROOT, SRC: ROOT, ROOT: ROOT}.get(inner)
            return self.kind(node.value, fn, env, depth + 1)  # an element of a listing
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            return self._join(self.kind(node.left, fn, env, depth + 1), node.right)
        if isinstance(node, ast.Call):
            name = _call_name(node)
            func = node.func
            if name in _TMP_CALLS:
                return None
            if name == "getsourcefile" and node.args:
                return PKG_PY if self.from_package(node.args[0], fn, env) else None
            if isinstance(func, ast.Attribute) and name in _PATH_METHODS:
                return self.kind(func.value, fn, env, depth + 1)
            if isinstance(func, ast.Attribute) and name in ("glob", "rglob", "joinpath") and node.args:
                inner = self.kind(func.value, fn, env, depth + 1)
                return self._join(inner, node.args[0])
            if isinstance(func, ast.Attribute) and name == "iterdir":
                return self.kind(func.value, fn, env, depth + 1)
            if name in _WRAPPERS and node.args:
                return self.kind(node.args[0], fn, env, depth + 1)
            helper = self._function(name) if isinstance(func, ast.Name) else None
            if helper is not None:
                inner_env = self._call_env(helper, node, fn, env)
                return _best(self.kind(v, helper, inner_env, depth + 1) for v in _returns(helper))
        return None

    @staticmethod
    def _join(inner: str | None, right: ast.AST) -> str | None:
        """The kind of `inner / right` (or `inner.glob(right)`)."""
        part = _const(right)
        py = part is not None and part.endswith(".py")
        if part is not None and not py and "." in part.rsplit("/", 1)[-1].lstrip("."):
            return None  # a file that is not Python source (`prompts/x.md`, `*.yaml`)
        if inner == ROOT:
            if part is not None and part.split("/")[0] == "src":
                return SRC_PY if py else SRC
            return None
        if inner in (SRC, PKG):
            return (SRC_PY if inner == SRC else PKG_PY) if py else inner
        return None

    def _call_env(self, helper: ast.AST, call: ast.Call, fn: ast.AST | None, env: Mapping) -> dict:
        """`env` plus the helper's parameters bound to the call's arguments."""
        params = _params(helper)
        bound = dict(env)
        for name, arg in zip(params, call.args):
            bound[(id(helper), name)] = (arg, fn)
        for kw in call.keywords:
            if kw.arg in params:
                bound[(id(helper), kw.arg)] = (kw.value, fn)
        return bound

    def reads(self, fn: ast.AST, env: Mapping | None = None, depth: int = 0) -> set[str]:
        """The kinds of path a definition reads (and, for a source read through `inspect`, PKG_PY)."""
        env = env or {}
        scope = fn if isinstance(fn, _FUNCS) else None
        found: set[str] = set()
        if depth > 4:
            return found
        for sub in ast.walk(fn):
            if not isinstance(sub, ast.Call):
                continue
            name = _call_name(sub)
            func = sub.func
            targets: list[ast.AST] = []
            if name in ("getsource", "getsourcelines") and sub.args:
                if self.from_package(sub.args[0], scope, env):
                    found.add(PKG_PY)
            elif (name in _READ_METHODS and isinstance(func, ast.Attribute)
                  and not (isinstance(func.value, ast.Name) and func.value.id in ("io", "tokenize"))):
                targets = [func.value]
            elif (name == "open" or name in _COPIES) and sub.args:  # open(p), io.open(p), a copy
                targets = [sub.args[0]]
            elif name in _SUBPROCESS and sub.args and isinstance(sub.args[0], (ast.List, ast.Tuple)):
                targets = list(sub.args[0].elts)
            elif isinstance(func, ast.Name) and self._function(name) is not None:
                helper = self._function(name)
                if any(self.kind(a, scope, env) for a in
                       list(sub.args) + [kw.value for kw in sub.keywords]):
                    found |= self.reads(helper, self._call_env(helper, sub, scope, env), depth + 1)
            for target in targets:
                kind = self.kind(target, scope, env)
                if kind and kind != ROOT:
                    found.add(kind)
        return found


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
    imported: set[str] = set()
    product: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add((alias.asname or alias.name).split(".")[0])
                if alias.name.split(".")[0] == "ralphd":
                    product.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                imported.add((alias.asname or alias.name).split(".")[0])
                if (node.module or "").split(".")[0] == "ralphd":
                    product.add(alias.asname or alias.name)
    module = _Module(defs, imported, product)
    direct = {key: module.reads(node) for key, node in defs.items()}
    named_py: dict[str, bool] = {}
    # What each definition names, found by one walk of it: its names and parameters, and the
    # attributes it takes of self or cls. A test reaches the definitions those names resolve to,
    # a method through the test's own class.
    names_in: dict[str, set[str]] = {}
    self_attrs: dict[str, set[str]] = {}
    for key, node in defs.items():
        names_in[key], self_attrs[key], named_py[key] = set(), set(), False
        for sub in ast.walk(node):
            if (isinstance(sub, ast.Constant) and isinstance(sub.value, str)
                    and sub.value.endswith(".py") and "\n" not in sub.value):
                named_py[key] = True
            if isinstance(sub, ast.Name):
                names_in[key].add(sub.id)
            elif isinstance(sub, ast.arg):  # a fixture, by parameter name
                names_in[key].add(sub.arg)
            elif (isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name)
                  and sub.value.id in ("self", "cls")):
                self_attrs[key].add(sub.attr)

    def reached(key: str) -> set[str]:
        seen, todo = {key}, [key]
        owner = key.split("::")[0] if "::" in key else None
        while todo:
            current = todo.pop()
            names = set(names_in[current])
            if owner:
                names |= {f"{owner}::{attr}" for attr in self_attrs[current]}
            for name in names:
                if name in defs and name not in seen:
                    seen.add(name)
                    todo.append(name)
        return seen

    found = {}
    for test in tests:
        keys = reached(test)
        kinds = set().union(*(direct[k] for k in keys))
        py = any(named_py[k] for k in keys)
        # a read of a src/ or package file of unknown type counts when the code names a .py file
        found[test] = bool(kinds & {SRC_PY, PKG_PY}) or (bool(kinds & {SRC, PKG}) and py)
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
    return [python, "-m", "pytest", "-v", "-p", "no:cacheprovider",
            "-m", "not docker and not browser and not nightly",
            "-n", str(jobs), "--dist", "loadfile", "--max-worker-restart=2", "--timeout=120",
            f"--junitxml={junit}", "--cov=ralphd", f"--cov-config={Path(root) / 'ci' / 'coveragerc'}",
            "--cov-context=test", "--cov-report=", "--tb=short", "-rfE", "--maxfail=25", *TEST_ROOTS]


def run_coverage(root: Path, data_file: Path, junit: Path, jobs: int = 8) -> int:
    """Run `coverage_command` in `root`, writing coverage data to `data_file`; its exit status."""
    env = {k: v for k, v in os.environ.items() if k not in ("COVERAGE_CORE", "COVERAGE_RCFILE")}
    env["COVERAGE_FILE"] = str(Path(data_file).resolve())
    return subprocess.run(coverage_command(root, junit, jobs), cwd=root, env=env).returncode


# --- running a mutant ------------------------------------------------------------------------------

# mutmut's meaning of a pytest exit status (mutmut.stats.status_by_exit_code): 1 and 3 are a kill.
_STATUS = {0: "survived", 1: "killed", 3: "killed", 5: "no tests"}


class MutantRun(NamedTuple):
    status: str  # killed | survived | timeout | no tests | suspicious | infrastructure
    returncode: int | None
    output: str  # the tail of the run's output
    scratch_bytes: int = 0  # the most the run's own scratch held while it ran


# A test run that failed because the machine failed it, not because the mutant changed what the test
# checks: the disk ran out of room (ENOSPC, or a quota, EDQUOT), the storage failed (EIO), the filesystem
# went read-only under it (EROFS, what the kernel does to a filesystem after an I/O error) or the system ran
# out of file handles (ENFILE). Such a run says nothing about the mutant, so it is `infrastructure`, never a
# kill. The machine says so in the words of the errno (os.strerror), in one of two forms: Python's
# `OSError: [Errno 28] No space left on device`, or a program's native diagnostic, which has no number
# (`dd: error writing '/dev/full': No space left on device`, `tar: x: Cannot write: No space left on device`).
# A test whose own assertion only quotes the words is not one of them (`native_environment_error`).
ENVIRONMENT_ERRNOS = {
    errno.ENOSPC: "no space left on device", errno.EDQUOT: "no space left on device (disk quota exceeded)",
    errno.EIO: "input/output error", errno.EROFS: "read-only file system",
    errno.ENFILE: "too many open files in the system",
}
_STRERROR = {number: os.strerror(number) for number in ENVIRONMENT_ERRNOS}
_WORDS = "|".join(re.escape(words) for words in _STRERROR.values())
# Python's form: the number, then the errno's own words (a test's fake `OSError(5, "input/output error")`
# carries words of its own, not the C library's, and is not the machine's).
_NUMBERED = re.compile(rf"\[Errno (\d+)\] ({_WORDS})")
# A program's form: the errno's words end the line, after `: ` (how perror(3), err(3), Python's own `OSError:`
# and the GNU tools end a diagnostic).
_NATIVE = re.compile(rf":\s+({_WORDS})\s*$")
# pytest's line naming the exception a test raised (`E   OSError: ...`, `E   subprocess.CalledProcessError: ...`).
# Its other `E` lines explain an assertion (`E     assert ...`, `E         + ...`, `E      +  where ...`).
_PYTEST_RAISED = re.compile(r"E\s+(?:[A-Za-z_][\w.]*\.)?[A-Za-z_]\w*(?:Error|Exception|Exit): ")
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# A line that is an assertion or its message: `AssertionError`, or the word `assert` (not part of a name or a
# path, such as a test's tmp_path `test_assert_x0`).
_ASSERTION = re.compile(r"AssertionError|(?<![\w/.-])assert(?![\w/.-])")
_ERRNO_OF = {words: number for number, words in _STRERROR.items()}
_NO_SPACE_ERRNOS = (errno.ENOSPC, errno.EDQUOT)
# A failed run that leaves the scratch's filesystem with less than this free ran out of room, even when its
# log (written to the same full disk) could not say so.
LOW_ROOM_BYTES = 256 * 2**20
LOG_TAIL_BYTES = 4 << 20  # how much of a run's log is read back: its end, where pytest summarises


def native_environment_error(line: str) -> int | None:
    """The errno of the environment error (ENVIRONMENT_ERRNOS) one output line reports as the machine's own,
    or None. The line names it in the errno's words: after `[Errno N]`, or ending the line after `: `.
    A line of a test's assertion that only quotes the words is not the machine's: one that mentions an
    assertion (`AssertionError: ...`, `assert ...`), pytest's source line (`>`), or pytest's explanation of an
    assertion (an `E` line that is not the `E   SomeError: ...` line naming a raised exception: a diff
    `E   + ...`, a `where`). A program's diagnostic printed by the test (pytest's captured output, a
    traceback, INTERNALERROR) is the machine's."""
    line = _ANSI.sub("", line).rstrip()
    text = line.lstrip()
    if not text or text.startswith(">") or _ASSERTION.search(text):
        return None
    if (text == "E" or text.startswith(("E ", "E\t"))) and not _PYTEST_RAISED.match(text):
        return None
    hit = _NUMBERED.search(text)
    if hit and int(hit.group(1)) == _ERRNO_OF[hit.group(2)]:
        return int(hit.group(1))
    hit = _NATIVE.search(text)
    return _ERRNO_OF[hit.group(1)] if hit else None


def environment_error(text: str) -> int | None:
    """The errno of the first environment error (ENVIRONMENT_ERRNOS) the output reports as the machine's own
    (`native_environment_error`, line by line), or None."""
    for line in text.splitlines():
        found = native_environment_error(line)
        if found is not None:
            return found
    return None


def out_of_space(text: str) -> bool:
    return environment_error(text) in _NO_SPACE_ERRNOS


def free_bytes(path: str | Path) -> int | None:
    """The free bytes of the filesystem holding `path`, or None when it cannot be read."""
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


def tree_bytes(path: str | Path) -> int:
    """The disk a directory tree holds, in bytes: the blocks of every file, not following links. A
    file that goes away while it is read counts for nothing."""
    total, stack = 0, [str(path)]
    while stack:
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        else:
                            info = entry.stat(follow_symlinks=False)
                            total += getattr(info, "st_blocks", 0) * 512 or info.st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


class Scratch:
    """Everything a shard writes while it runs, under one directory. `run()` is one mutant run's
    own directory (`tmp/` for its TMPDIR, its log beside it): it is removed the moment the run's
    outcome is recorded, so what a shard holds is the runs in flight (at most `max_children`), never
    the runs it has finished. `clear()` removes the whole directory."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self._numbers = itertools.count(1)

    @contextlib.contextmanager
    def run(self, prefix: str = "run"):
        directory = self.root / f"{prefix}-{next(self._numbers):06d}"
        (directory / "tmp").mkdir(parents=True)
        try:
            yield directory
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    def clear(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


def mutant_env(tree: Path, mutant_id: str, env: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment of a run against a mutant: PYTHONPATH starts with the tree's `src`, so
    `import ralphd` finds the mutated copy first, and MUTANT_UNDER_TEST names the active mutant."""
    out = dict(os.environ if env is None else env)
    src = str((Path(tree) / "src").resolve())
    out["PYTHONPATH"] = os.pathsep.join(filter(None, [src, out.get("PYTHONPATH", "")]))
    out["MUTANT_UNDER_TEST"] = mutant_id
    return out


# pytest keeps every test's `tmp_path` until the session ends (`tmp_path_retention_policy=all`), and the
# last three sessions' whole trees besides. A mutant run reads nothing of a finished test's directory, and the
# distributed and container tests copy build contexts of hundreds of MB into theirs, so a run that maps a
# hundred tests held gigabytes, and six children held a multiple of that. `failed` removes a passing test's
# directory when the test ends (the policy `none` only removes sessions, when they end): a run then holds the
# one test it is running and, under `-x`, the one that failed. The shard's disk is its children's one test each.
RETENTION = ("-o", "tmp_path_retention_policy=failed")


def pytest_command(tests: Sequence[str], python: str = sys.executable,
                   per_test_timeout: int | None = None) -> list[str]:
    """The command that runs the mapped tests of one mutant: stop at the first failure."""
    argv = [python, "-m", "pytest", "-x", "-q", "-p", "no:randomly", "-p", "no:cacheprovider",
            *RETENTION]
    if per_test_timeout:
        argv.append(f"--timeout={per_test_timeout:g}")
    return argv + list(tests)


# pytest-timeout's own words for a test that ran into `--timeout` (pytest-timeout 2.4). The thread
# method (the repo's setting) writes a `+++ Timeout +++` separator (the first one right after the
# progress dots, on their line), the threads' stacks and the separator again, then ends the process
# with os._exit(1) at the first test over the bound, so no summary follows. The signal method fails the test with PYTEST_FAILURE_MESSAGE, "Timeout (>Ns) from
# pytest-timeout.", which the short summary repeats after the test id.
_BOUND_THREAD = re.compile(r"\+{3,} Timeout \+{3,}$", re.MULTILINE)
_BOUND_FAILURE = re.compile(
    r"^(?:FAILED|ERROR) \S+ - (?:Failed: )?Timeout \(>[\d.]+s\) from pytest-timeout\.", re.MULTILINE)
_ANY_FAILURE = re.compile(r"^(?:FAILED|ERROR) ", re.MULTILINE)


def failed_by_bound(output: str) -> bool:
    """True when the run's only failing test failed by the per-test bound (pytest-timeout), not by
    an assertion: a mutant that does that has slowed or hung a test, which depends on the node's
    load, so it is a `timeout` and never a kill."""
    failures = _ANY_FAILURE.findall(output)
    if _BOUND_THREAD.search(output):
        # the thread method ends the process at the test over the bound; a failure summarised
        # before it (a run without -x) means an assertion caught the mutant first
        return not failures
    return bool(failures) and len(failures) == len(_BOUND_FAILURE.findall(output))


def _run_until(argv: Sequence[str], *, cwd: Path, env: Mapping[str, str], log,
               timeout: float | None = None, stop: threading.Event | None = None,
               poll: float = 0.5, over=None) -> tuple[int | None, bool]:
    """Run `argv` with its output in `log` until it exits, `timeout` seconds pass, `stop` is set or
    `over()` (called every `poll` seconds) says the run has used too much. Past the timeout, on
    `stop` or when `over` says so the whole process group is killed. Returns (exit status or None
    when killed, whether `stop` killed it)."""
    proc = subprocess.Popen(list(argv), cwd=cwd, env=dict(env), stdout=log, stderr=subprocess.STDOUT,
                            start_new_session=True)
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        if stop is None and deadline is None and over is None:
            wait = None
        else:
            wait = poll if deadline is None else max(0.0, min(poll, deadline - time.monotonic()))
        try:
            return proc.wait(timeout=wait), False
        except subprocess.TimeoutExpired:
            stopped = stop is not None and stop.is_set()
            if stopped or (deadline is not None and time.monotonic() >= deadline) or (over and over()):
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                return None, stopped


def _read_tail(log, limit: int = LOG_TAIL_BYTES) -> str:
    """The last `limit` bytes of an open log, decoded."""
    log.seek(0, os.SEEK_END)
    log.seek(max(0, log.tell() - limit))
    return log.read().decode("utf-8", "replace")


def run_mutant(root: Path, tree: Path, mutant_id: str, tests: Sequence[str], *,
               timeout: float | None = None, command=pytest_command,
               env: Mapping[str, str] | None = None, stop: threading.Event | None = None,
               poll: float = 0.5, scratch: Path | None = None,
               scratch_limit: int | None = None, room=free_bytes) -> MutantRun:
    """Run `tests` in `root` against one mutant of the tree and classify the result.

    `command(tests)` builds the argv (pytest by default). A run past `timeout` seconds is killed
    with its whole process group and is a `timeout`; so is a run whose only failing test failed by
    the per-test bound (`failed_by_bound`). A run still going when `stop` is set is killed and is
    `aborted`.

    With `scratch` (a directory the caller owns and removes: `Scratch.run()`), the run's TMPDIR, its
    pytest basetemp and its log (`<scratch>/log`, left in place for the caller's own look) all live in
    it, so what the run writes, to its files or to its output, is that directory and no other. A run
    whose scratch grows past `scratch_limit` bytes (RUN_SCRATCH_LIMIT) is killed with its process
    group: it writes without end, which is a `timeout`, never a kill. The scratch, log included, is
    looked at every `poll` seconds and once more when the run exits, so a run that wrote past the limit
    and exited between two looks is a `timeout` as well, whatever its exit status. A run that fails
    (any exit status but 0, or killed) with an environment error in its output (`environment_error`:
    `[Errno 28] No space left on device`, a program's `...: No space left on device`, ...), or that
    leaves the filesystem of its scratch (`room(path)`, the free bytes) with less than LOW_ROOM_BYTES
    free, is `infrastructure`, never a kill, a survivor or a timeout: the machine failed it, whatever
    pytest's exit status then says and whether or not it also went over its scratch limit."""
    if not tests:
        return MutantRun("no tests", None, "")
    limit = RUN_SCRATCH_LIMIT if scratch_limit is None else scratch_limit
    peak = [0]

    def over() -> bool:
        peak[0] = max(peak[0], tree_bytes(scratch))
        return peak[0] > limit

    environment = mutant_env(tree, mutant_id, env)
    if scratch is not None:
        (Path(scratch) / "tmp").mkdir(parents=True, exist_ok=True)
        environment["TMPDIR"] = str(Path(scratch) / "tmp")
    # With a scratch the log is a plain file in it, `log`: it stays there after the run, so the look at the
    # run's exit here and the shard's look as the run ends (`run_shard`) both count it, and it goes when the
    # caller removes the scratch. A run that writes only to its output fills the disk as surely as one that
    # writes to its TMPDIR. Without a scratch the log is a temporary file, removed as it is closed.
    with contextlib.ExitStack() as files:
        if scratch is not None:
            log = files.enter_context(open(Path(scratch) / "log", "w+b"))
        else:
            log = files.enter_context(tempfile.NamedTemporaryFile("w+b", prefix="log-"))
        code, aborted = _run_until(command(list(tests)), cwd=root, env=environment, log=log,
                                   timeout=timeout, stop=stop, poll=poll,
                                   over=over if scratch is not None else None)
        log.flush()
        text = _read_tail(log)
    if scratch is not None:
        peak[0] = max(peak[0], tree_bytes(scratch))  # the run's TMPDIR and its log, both still in place
    tail = text[-4000:]
    if aborted:
        return MutantRun("aborted", None, tail, peak[0])
    # The machine's failure is read first: a run that failed by an environment error, or that left its disk
    # without room, says nothing about its mutant whether it then went over its scratch limit, was killed for it
    # or ran out of time, so it is `infrastructure`, never a `timeout` it would share with a mutant's own hang.
    if code != 0 and environment_error(text) is not None:
        return MutantRun("infrastructure", code, tail, peak[0])
    if code != 0:
        left = room(scratch if scratch is not None else root)
        if left is not None and left < LOW_ROOM_BYTES:
            return MutantRun("infrastructure", code,
                             (tail + f"\nmutation.py: {left} bytes left on the run's filesystem "
                              "([Errno 28] No space left on device)")[-4000:], peak[0])
    if code is None or peak[0] > limit:  # killed, or over its scratch limit by the look at its exit
        return MutantRun("timeout", code, tail, peak[0])
    if code in (1, 3) and failed_by_bound(text):
        return MutantRun("timeout", code, tail, peak[0])
    return MutantRun(_STATUS.get(code, "suspicious"), code, tail, peak[0])


# --- command line ---------------------------------------------------------------------------------

# --- the shard planner ----------------------------------------------------------------------------

class AreaTiming(NamedTuple):
    setup_seconds: float
    seconds_per_mutant: float
    peak_rss_gb: float
    setup_source: str
    per_mutant_source: str
    rss_source: str
    peak_disk_gb: float = FALLBACK_PEAK_DISK_GB
    disk_source: str = "fallback"


def _import_files(root: Path, tree: ast.AST) -> set[str]:
    """The repo-relative source files of the package that a module imports."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    found = set()
    for name in names:
        if name.split(".")[0] != "ralphd":
            continue
        base = Path("src", *name.split("."))
        for candidate in (base.with_suffix(".py"), base / "__init__.py"):
            if (root / candidate).is_file():
                found.add(candidate.as_posix())
    return found


def covering_modules(root: Path, area: str, modules: Sequence[str]) -> list[str]:
    """The unit and component modules among `modules` that cover the area: a component module under
    `tests/component/<area>/`, and a unit module that imports a source file the area table gives
    the area."""
    table = tier_layers.load_area_table(root)
    covering = []
    for rel in modules:
        if tier_layers.layer_of(rel) == "component":
            if tier_layers.area_of(rel) == area:
                covering.append(rel)
        elif tier_layers.layer_of(rel) == "unit" and (root / rel).is_file():
            try:
                tree = ast.parse((root / rel).read_text(encoding="utf-8"))
            except SyntaxError:
                continue
            if any(tier_layers.area_for_path(f, table) == area for f in _import_files(root, tree)):
                covering.append(rel)
    return sorted(covering)


def recorded_module_seconds(shard_plan: Mapping) -> dict[str, float]:
    """module -> recorded seconds over the unit and component selections of a shard plan."""
    seconds: dict[str, float] = {}
    for name in ("unit", "component"):
        seconds.update((shard_plan.get("selections", {}).get(name) or {}).get("module_seconds", {}))
    return seconds


def read_plan(path: Path) -> dict:
    if not path.is_file():
        return {"schema": PLAN_SCHEMA, "areas": {}}
    plan = json.loads(path.read_text(encoding="utf-8"))
    if plan.get("schema") != PLAN_SCHEMA or not isinstance(plan.get("areas"), dict):
        raise GenerateError(f"{path}: not a schema {PLAN_SCHEMA} mutation plan")
    return plan


def area_timing(root: Path, area: str, plan: Mapping, shard_plan: Mapping) -> AreaTiming:
    """The expected times of an area: its plan entry, else the stated fallbacks."""
    entry = plan.get("areas", {}).get(area) or {}
    if "setup_seconds" in entry:
        setup, setup_source = float(entry["setup_seconds"]), "plan"
    else:
        seconds = recorded_module_seconds(shard_plan)
        modules = covering_modules(root, area, sorted(seconds))
        setup, setup_source = round(sum(seconds[m] for m in modules), 3), "fallback"
    if "seconds_per_mutant" in entry:
        per, per_source = float(entry["seconds_per_mutant"]), "plan"
    else:
        per, per_source = FALLBACK_SECONDS_PER_MUTANT, "fallback"
    if "peak_rss_gb" in entry:
        rss, rss_source = float(entry["peak_rss_gb"]), "plan"
    else:
        rss, rss_source = FALLBACK_PEAK_RSS_GB, "fallback"
    if "peak_disk_gb" in entry:
        disk, disk_source = float(entry["peak_disk_gb"]), "plan"
    else:
        disk, disk_source = FALLBACK_PEAK_DISK_GB, "fallback"
    return AreaTiming(setup, per, rss, setup_source, per_source, rss_source, disk, disk_source)


def _even_split(mutants: int, count: int) -> list[int]:
    base, extra = divmod(mutants, count)
    return [base + (1 if index < extra else 0) for index in range(count)]


def _least_feasible_minutes(mutants: int, timing: AreaTiming) -> float:
    """The smallest shard target, in minutes, at which `mutants` pack under both rules: the most
    shards whose smallest even part still runs 3x setup (or one shard) give the shortest target."""
    per, floor = timing.seconds_per_mutant, SETUP_MULTIPLE * timing.setup_seconds
    count = max(1, min(mutants, int(mutants * per // floor) if floor > 0 else mutants))
    while count > 1 and (mutants // count) * per < floor - 1e-9:
        count -= 1
    return (timing.setup_seconds + math.ceil(mutants / count) * per) / 60


def pack_shards(mutants: int, timing: AreaTiming, shard_seconds: float) -> list[dict]:
    """The fewest shards whose expected time (setup plus mutants) fits `shard_seconds`, with the
    mutants split as evenly as whole mutants allow. A plan that would break either rule -- a shard
    over the target, or one of several shards whose mutant phase is under 3x its setup -- is refused
    with the least target that would hold, never emitted."""
    if mutants <= 0:
        return []
    per, setup = timing.seconds_per_mutant, timing.setup_seconds
    floor = SETUP_MULTIPLE * setup

    def refuse(why: str) -> GenerateError:
        least = _least_feasible_minutes(mutants, timing)
        return GenerateError(
            f"{mutants} mutants at {setup:g} s setup and {per:g} s per mutant cannot be planned "
            f"in shards of {shard_seconds / 60:g} min: {why}; the least target that holds is "
            f"{math.ceil(least * 10) / 10:g} min")

    room = shard_seconds - setup
    if room + 1e-9 < per:
        raise refuse(f"a setup of {setup:g} s leaves room for no mutant")
    count = max(1, math.ceil(mutants * per / room - 1e-9))
    while math.ceil(mutants / count) * per > room + 1e-9:
        count += 1
    sizes = _even_split(mutants, count)
    if count > 1 and min(sizes) * per < floor - 1e-9:
        raise refuse(f"the {count} shards that fit would run {min(sizes) * per:g} s of mutants, "
                     f"under {SETUP_MULTIPLE}x the setup ({floor:g} s)")
    shards, start = [], 0
    for size in sizes:
        phase = size * per
        shards.append({
            "start": start, "count": size,
            "setup_seconds": round(setup, 1),
            "mutant_seconds": round(phase, 1),
            "expected_seconds": round(setup + phase, 1),
        })
        start += size
    return shards


def shard_tests(mutants: Sequence[Mapping], by_function: Mapping[str, Sequence[str]]) -> tuple[list, list[str]]:
    """The runnable mutants of a slice of an area's manifest and their covering tests: the mutants that are
    not string-literal-only and whose function some test executes, and every test any of them runs. The
    shard's clean pass runs exactly these tests (`run_shard`), and the planner charges a shard their seconds."""
    runnable = [m for m in mutants if not m.get("string_literal") and by_function.get(function_of(m["id"]))]
    covering = sorted({t for m in runnable for t in by_function[function_of(m["id"])]})
    return runnable, covering


def _own_blocks(tests: Sequence, durations: Mapping[str, float]) -> tuple[list[int], list[int], list[int], list[list[float]]]:
    """The runnable mutants of an area, in manifest order, grouped into blocks: runs of consecutive runnable
    mutants of one function (they share their covering tests). Returns each runnable mutant's manifest index,
    each runnable mutant's block, each block's first runnable index, and `setups`: setups[b][a] (a <= b) is
    the seconds of the union of the covering tests of blocks a..b, exactly (in microseconds, then seconds).
    The union is taken by the last-occurrence rule: a test's seconds sit at the last block so far that it
    covers, so the suffix sum from block a counts each test of blocks a..b once."""
    positions, block_of, firsts, block_tests, last = [], [], [], [], None
    for index, mine in enumerate(tests):
        if mine is None:
            continue
        if mine is not last:
            firsts.append(len(positions))
            block_tests.append(sorted(set(mine)))
            last = mine
        positions.append(index)
        block_of.append(len(firsts) - 1)
    weight, seen, setups = [0] * len(block_tests), {}, []
    for block, mine in enumerate(block_tests):
        for test in mine:
            micro = round(durations.get(test, 0.0) * 1_000_000)
            if test in seen:
                weight[seen[test]] -= micro
            weight[block] += micro
            seen[test] = block
        row, total = [0.0] * (block + 1), 0
        for start in range(block, -1, -1):
            total += weight[start]
            row[start] = total / 1_000_000
        setups.append(row)
    return positions, block_of, firsts, setups


def _own_cuts(blocks: tuple, per: float, limit: float) -> list[int] | None:
    """The runnable starts of the fewest contiguous shards of an area's runnable mutants that hold at `limit`:
    each shard's own setup (its blocks' covering tests) plus its runnable mutants times `per` fits `limit`, and,
    when there are several shards, each runs a mutant phase of at least SETUP_MULTIPLE times its own setup.
    An exact search over every cut, not a greedy fill: a breadth-first walk whose layer j is the runnable
    positions that j shards can end at and no fewer can, kept as intervals (from the starts of one block, the
    ends inside a later block form one interval). None when no split holds."""
    positions, block_of, firsts, setups = blocks
    count, eps = len(positions), 1e-6
    if count == 0 or setups[-1][0] + count * per <= limit + eps:
        return [0]
    ends = firsts[1:] + [count]  # one past each block's last runnable index

    def span(setup: float) -> tuple[int, int]:
        """The fewest and most runnable mutants a shard set up in `setup` seconds may hold."""
        return max(1, math.ceil(SETUP_MULTIPLE * setup / per - eps)), math.floor((limit - setup) / per + eps)

    def contains(intervals: list[tuple[int, int]], value: int) -> bool:
        return any(low <= value <= high for low, high in intervals)

    layers, visited = [[(0, 0)]], [(0, 0)]
    while not contains(layers[-1], count):
        reached = []
        for low, high in layers[-1]:
            start = low
            while start <= high:
                first = block_of[start]
                top = min(high, ends[first] - 1)  # the starts [start, top] all lie in block `first`
                for last in range(first, len(firsts)):
                    setup = setups[last][first]
                    fewest, most = span(setup)
                    if fewest > most or firsts[last] + 1 > top + most:
                        break  # a later block only adds setup and distance
                    end_low, end_high = max(firsts[last] + 1, start + fewest), min(ends[last], top + most)
                    if end_low <= end_high:
                        reached.append((end_low, end_high))
                start = top + 1
        merged = []
        for low, high in sorted(reached):
            if merged and low <= merged[-1][1] + 1:
                merged[-1] = (merged[-1][0], max(merged[-1][1], high))
            else:
                merged.append((low, high))
        fresh = []
        for low, high in merged:  # a position fewer shards reach is never reached again
            for seen_low, seen_high in visited:
                if seen_high < low or seen_low > high:
                    continue
                if seen_low > low:
                    fresh.append((low, seen_low - 1))
                low = max(low, seen_high + 1)
                if low > high:
                    break
            if low <= high:
                fresh.append((low, high))
        if not fresh:
            return None
        layers.append(fresh)
        visited = sorted(visited + fresh)
    cuts, end = [], count
    for layer in reversed(layers[:-1]):  # walk back: each end has a start in the layer before
        start = end - 1
        while start >= 0:
            setup, phase = setups[block_of[end - 1]][block_of[start]], (end - start) * per
            if phase + setup > limit + eps:
                start = -1
                break
            if contains(layer, start) and phase >= SETUP_MULTIPLE * setup - eps:
                break
            start -= 1
        if start < 0:  # pragma: no cover - every position of a layer was reached from the layer before
            raise AssertionError("shard search lost its way back")
        cuts.append(start)
        end = start
    return cuts[::-1]


def _own_shards(mutants: Sequence[Mapping], by_function: Mapping, durations: Mapping[str, float], per: float,
                starts: Sequence[int]) -> list[dict]:
    shards = []
    for number, start in enumerate(starts):
        end = starts[number + 1] if number + 1 < len(starts) else len(mutants)
        runnable, covering = shard_tests(mutants[start:end], by_function)
        setup, phase = sum(durations.get(t, 0.0) for t in covering), len(runnable) * per
        shards.append({
            "start": start, "count": end - start, "runnable": len(runnable), "covering_tests": len(covering),
            "setup_seconds": round(setup, 1), "mutant_seconds": round(phase, 1),
            "expected_seconds": round(setup + phase, 1),
        })
    return shards


def pack_own_shards(mutants: Sequence[Mapping], stats: Mapping, per: float, shard_seconds: float) -> list[dict]:
    """The shards of an area whose tree is mapped: contiguous slices of its manifest, each charged the setup of
    its OWN runnable mutants' covering tests (their seconds in the test map's `duration_by_test`, the set the
    shard's clean pass runs) and its runnable mutants times `per`. The fewest shards that hold, found by an
    exact search over every cut of the manifest (`_own_cuts`), then at the least target (to the second) that
    still needs no more shards, so the longest shard is as short as the slices allow; the manifest, its ids
    and its order are never changed. A target at which no split holds -- every split has a shard over the
    target, or one of several shards whose mutant phase is under 3x its own setup -- is refused with the
    least target that holds, never emitted."""
    if not mutants:
        return []
    if per <= 0:
        raise GenerateError(f"{per:g} s per mutant: a shard plan needs a positive time per mutant")
    by_function, durations = stats.get("tests_by_mangled_function_name", {}), stats.get("duration_by_test", {})
    tests = [None if m.get("string_literal") else (by_function.get(function_of(m["id"])) or None)
             for m in mutants]
    blocks = _own_blocks(tests, durations)
    positions = blocks[0]

    def starts(cuts: list[int]) -> list[int]:
        return [0] + [positions[cut] for cut in cuts[1:]]

    cuts = _own_cuts(blocks, per, shard_seconds)
    if cuts is not None:
        if len(cuts) > 1:
            low, high = 0.0, shard_seconds
            while high - low > 1.0:
                middle = (low + high) / 2
                trial = _own_cuts(blocks, per, middle)
                low, high = (low, middle) if trial is not None and len(trial) <= len(cuts) else (middle, high)
            cuts = _own_cuts(blocks, per, high)
        return _own_shards(mutants, by_function, durations, per, starts(cuts))
    whole = _own_shards(mutants, by_function, durations, per, [0])[0]
    low, high = 0.0, whole["expected_seconds"] + 1.0  # one shard of the whole area always holds
    while high - low > 1.0:
        middle = (low + high) / 2
        low, high = (low, middle) if _own_cuts(blocks, per, middle) is not None else (middle, high)
    least = math.ceil(high / 6) / 10  # the bisection ends within a second above the least: step to the tenth
    while least > 0.1 and _own_cuts(blocks, per, round(least - 0.1, 1) * 60) is not None:
        least = round(least - 0.1, 1)
    while _own_cuts(blocks, per, least * 60) is None:
        least = round(least + 0.1, 1)
    alone = any(row[block] + per > shard_seconds + 1e-6 for block, row in enumerate(blocks[3]))
    why = ("one mutant's own covering tests leave room for no mutant" if alone else
           f"no split of its manifest into shards that fit runs each shard's mutant phase at {SETUP_MULTIPLE}x "
           f"its own setup or more")
    raise GenerateError(
        f"{len(mutants)} mutants at {per:g} s per mutant, each shard set up with its own covering tests, cannot "
        f"be planned in shards of {shard_seconds / 60:g} min: {why}; the least target that holds is {least:g} min")


def plan_shards(root: Path, counts: Mapping[str, int], shard_minutes: float, plan: Mapping,
                shard_plan: Mapping, trees: Mapping[str, tuple[Sequence[Mapping], Mapping]] | None = None) -> dict:
    """The shard plan of the pipeline: per area its timing and sources, and every shard. An area in `trees`
    (its manifest's mutants and its test map, `mutants/mutmut-stats.json`) is packed by `pack_own_shards`:
    each shard's setup is its own covering tests' seconds. Any other area is packed by `pack_shards` with
    the area's setup (its plan entry, else the fallback) on every shard."""
    if shard_minutes <= 0:
        raise GenerateError(f"SHARD_MINUTES must be positive, not {shard_minutes:g}")
    trees = trees or {}
    areas, flat = {}, []
    for area in sorted(counts):
        timing = area_timing(root, area, plan, shard_plan)
        setup, setup_source = timing.setup_seconds, timing.setup_source
        if area in trees:
            mutants, stats = trees[area]
            shards = pack_own_shards(mutants, stats, timing.seconds_per_mutant, shard_minutes * 60)
            durations = stats.get("duration_by_test", {})
            _, covering = shard_tests(mutants, stats.get("tests_by_mangled_function_name", {}))
            setup, setup_source = round(sum(durations.get(t, 0.0) for t in covering), 3), "covering tests"
        else:
            shards = pack_shards(counts[area], timing, shard_minutes * 60)
        for number, shard in enumerate(shards, 1):
            shard.update(id=f"{area}-{number:02d}", area=area, peak_disk_gb=timing.peak_disk_gb)
        areas[area] = {
            "mutants": counts[area],
            "setup_seconds": setup, "setup_source": setup_source,
            "seconds_per_mutant": timing.seconds_per_mutant,
            "seconds_per_mutant_source": timing.per_mutant_source,
            "peak_rss_gb": timing.peak_rss_gb, "peak_rss_source": timing.rss_source,
            "peak_disk_gb": timing.peak_disk_gb, "peak_disk_source": timing.disk_source,
            "shards": [s["id"] for s in shards],
        }
        flat.extend(shards)
    return {"schema": PLAN_SCHEMA, "shard_minutes": shard_minutes, "areas": areas, "shards": flat}


MEASURED_KEYS = {"setup_seconds": "setup_seconds", "seconds_per_mutant": "seconds_per_mutant",
                 "peak_child_rss_gb": "peak_rss_gb"}


def stated_disk_gb(measured_gb: float) -> float:
    """The peak disk the plan states for a shard that measured `measured_gb`: DISK_HEADROOM times it,
    rounded up to 0.1 GB, so a shard that behaves as it did is never stopped by its own budget. A
    shard that rounds to no bytes at all still gets 0.1 GB: a budget of nothing would stop any shard.
    The product is taken in decimal, on the figures as written: in binary floating point 1.6 x 1.5 x 10
    is 24.000000000000004, which would round an exact 2.4 GB up to 2.5."""
    tenths = math.ceil(Decimal(repr(float(measured_gb))) * Decimal(repr(DISK_HEADROOM)) * 10)
    return max(0.1, tenths / 10)


def archived_measurements(build: Path) -> dict[str, dict[str, float]]:
    """area -> plan entry, from the `measured` object of an archived build's `<area>.json` files."""
    results = build / "mutation" if (build / "mutation").is_dir() else build
    found = {}
    for path in sorted(results.glob("*.json")):
        measured = json.loads(path.read_text(encoding="utf-8")).get("measured")
        if not isinstance(measured, dict):
            continue
        missing = [key for key in MEASURED_KEYS if key not in measured]
        if missing:
            raise GenerateError(f"{path}: `measured` lacks {', '.join(missing)}")
        found[path.stem] = {MEASURED_KEYS[k]: round(float(measured[k]), 3) for k in MEASURED_KEYS}
        if "peak_disk_gb" in measured:  # a result of before the disk budget has none: the plan keeps its figure
            found[path.stem]["peak_disk_gb"] = stated_disk_gb(float(measured["peak_disk_gb"]))
    if not found:
        raise GenerateError(f"{build}: no `mutation/<area>.json` result with a `measured` object")
    return found


def rewrite_plan(path: Path, build: Path) -> dict[str, dict[str, float]]:
    """Replace the entries of the areas `build` measured in the plan file, leaving the others."""
    measured = archived_measurements(build)
    plan = read_plan(path)
    for area, entry in measured.items():
        old = plan["areas"].get(area, {})
        if "peak_disk_gb" not in entry and "peak_disk_gb" in old:  # a result of before the disk budget: keep the plan's figure
            entry["peak_disk_gb"] = old["peak_disk_gb"]
    plan["areas"].update(measured)
    plan["areas"] = {area: plan["areas"][area] for area in sorted(plan["areas"])}
    path.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    return measured


def area_counts(root: Path, areas: str | None, manifests: Path, given: Mapping[str, int]) -> dict:
    """area -> mutant count: `given` counts first, else the area's manifest."""
    known = sorted(set(tier_layers.load_area_table(root).values()))
    if areas in (None, "", "all"):
        wanted = set(given)
        if areas == "all" or not given:
            wanted |= {a for a in known if (manifests / a / "manifest.json").is_file()}
    else:
        wanted = {a.strip() for a in areas.split(",") if a.strip()}
    counts = {}
    for area in sorted(wanted):
        if area not in known:
            raise GenerateError(f"unknown area {area!r}; the area table has {known}")
        if area in given:
            counts[area] = given[area]
            continue
        manifest = manifests / area / "manifest.json"
        if not manifest.is_file():
            raise GenerateError(f"{manifest} is missing and no --count {area}=N was given")
        counts[area] = len(json.loads(manifest.read_text(encoding="utf-8"))["mutants"])
    return counts


def mapped_trees(manifests: Path, areas: Sequence[str]) -> dict[str, tuple[list, dict]]:
    """area -> (its manifest's mutants, its test map) for each area whose tree `map` has made, that is whose
    `DIR/AREA/mutants/mutmut-stats.json` is beside its manifest: the areas the planner sets up per shard."""
    found = {}
    for area in areas:
        manifest, stats = manifests / area / "manifest.json", manifests / area / "mutants" / "mutmut-stats.json"
        if manifest.is_file() and stats.is_file():
            found[area] = (json.loads(manifest.read_text(encoding="utf-8"))["mutants"],
                           json.loads(stats.read_text(encoding="utf-8")))
    return found


def _count_pair(text: str) -> tuple[str, int]:
    area, _, number = text.partition("=")
    if not area or not number.isdigit():
        raise argparse.ArgumentTypeError(f"{text!r} is not AREA=N")
    return area, int(number)


def _plan_command(args) -> int:
    root = args.root.resolve()
    plan_path = args.plan or root / PLAN_FILE
    if args.build is not None:
        for area, entry in rewrite_plan(plan_path, args.build).items():
            print(f"{area}: {entry}")
        return 0
    minutes = args.shard_minutes
    if minutes is None:
        text = os.environ.get(SHARD_MINUTES_ENV, "")
        try:
            minutes = float(text) if text else DEFAULT_SHARD_MINUTES
        except ValueError:
            raise GenerateError(f"{SHARD_MINUTES_ENV}={text!r} is not a number of minutes")
    shard_path = args.shard_plan or root / SHARD_PLAN_FILE
    shard_plan = json.loads(shard_path.read_text(encoding="utf-8")) if shard_path.is_file() else {}
    given = dict(args.count or [])
    counts = area_counts(root, args.areas, args.manifests, given)
    result = plan_shards(root, counts, minutes, read_plan(plan_path), shard_plan,
                         mapped_trees(args.manifests, [a for a in counts if a not in given]))
    text = json.dumps(result, indent=2) + "\n"
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    if args.lines:
        for shard in result["shards"]:
            print("\t".join([shard["id"], shard["area"], str(shard["start"]), str(shard["count"]),
                             f"{shard['expected_seconds']:g}", f"{shard['peak_disk_gb']:g}"]))
    elif not args.out:
        sys.stdout.write(text)
    return 0


# --- the shard runtime ------------------------------------------------------------------------------

GIB = 2**30
CHILD_MEMORY_FRACTION = 0.8
CHILD_RANGE = (1, 6)
BOUND_MULTIPLE = 4
BOUND_RANGE = (10.0, 120.0)
CGROUP_LIMIT_FILES = ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes")
MEMINFO_FILE = "/proc/meminfo"
PRESSURE_FILE = "/proc/pressure/memory"
STALL_PERCENT = 50.0
STALL_SAMPLES = 3
STALL_INTERVAL = 10.0
PROGRESS_INTERVAL = 60.0  # seconds: a shard prints a progress line at least this often (at most 300)
INFRASTRUCTURE_EXIT = 75  # EX_TEMPFAIL: the shard did not fail on its tests, the node stalled
INFRASTRUCTURE_MARKER = "mutation.py: infrastructure failure"
DISK_BUDGET_MARKER = "disk budget exceeded"  # the words of the shard's disk stop (docs/ci.md "The mutation job")
DISK_INTERVAL = 15.0  # seconds: the shard looks at its disk this often (at most PROGRESS_INTERVAL)
DISK_FLOOR_GB = 5.0  # the shard stops when the workspace's file system has less free than this
RUN_SCRATCH_LIMIT = 2 * 2**30  # bytes: one mutant run's scratch may hold this much before the run is ended
SHARD_SCHEMA = 1
_UNLIMITED = 2**60  # cgroup v1 reports "no limit" as a number near 2**63


def _read(path: str | Path) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError:
        return None


def shard_memory(cgroup_files: Sequence[str | Path] = CGROUP_LIMIT_FILES,
                 meminfo: str | Path = MEMINFO_FILE) -> tuple[int, str]:
    """The memory the shard may use, in bytes, and where it came from: the container's cgroup limit
    when it has one (`max` and a v1 "unlimited" are not limits), else `MemAvailable`."""
    for path in cgroup_files:
        text = (_read(path) or "").strip()
        if text.isdigit() and 0 < int(text) < _UNLIMITED:
            return int(text), "cgroup"
    for line in (_read(meminfo) or "").splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024, "MemAvailable"
    raise GenerateError(f"no memory figure: no cgroup limit and no MemAvailable in {meminfo}")


def max_children(memory_bytes: int, child_gb: float) -> int:
    """mutmut's `max_children`: the shard's memory x 0.8 over one child's peak RSS (GB is 2**30
    bytes), rounded down and clamped to 1-6. A child of no measured size takes the top clamp."""
    low, high = CHILD_RANGE
    if child_gb <= 0:
        return high
    return max(low, min(high, math.floor(memory_bytes * CHILD_MEMORY_FRACTION / (child_gb * GIB))))


def child_rss(timing: AreaTiming, peak_gb) -> tuple[float, str]:
    """The peak RSS of one mutmut child that sizes `max_children`, in GB, and where it came from:
    the plan's recorded figure when the area has one, else the peak of the shard's own clean pass
    (one pytest process over every covering test: an estimate of a mutant's run, not a bound, since
    mutated code may use more memory; the shard's measured peak, taken after its mutants ran, is
    what `plan --from` records), else the stated fallback. The fallback is a guess that serves the planner before
    any build has measured the area; a shard that has measured its own child never sizes itself by
    the guess."""
    if timing.rss_source == "plan":
        return timing.peak_rss_gb, "plan"
    measured = peak_gb()
    if measured > 0:
        return round(measured, 3), "clean pass"
    return timing.peak_rss_gb, timing.rss_source


def per_test_bound(clean_seconds: Sequence[float]) -> float:
    """The per-test bound of the mutants' runs: 4x the slowest clean-pass duration of the shard's
    covering tests, clamped to 10-120 s. This bound is the mutation run's only; the gate's
    `--timeout=120` is not touched."""
    low, high = BOUND_RANGE
    return round(max(low, min(high, BOUND_MULTIPLE * max(clean_seconds, default=0.0))), 3)


def pressure_full_avg10(text: str) -> float | None:
    """`full avg10` of a /proc/pressure/memory text, or None when it has no such figure."""
    for line in text.splitlines():
        fields = line.split()
        if fields[:1] == ["full"]:
            for field in fields[1:]:
                key, _, value = field.partition("=")
                if key == "avg10":
                    try:
                        return float(value)
                    except ValueError:
                        return None
    return None


class StallWatchdog:
    """Memory-stall watchdog: the shard has stalled when `full avg10` of the node's memory pressure
    is at or above `threshold` percent in `samples` consecutive samples `interval` seconds apart.
    With no pressure file (no PSI on the node) it is off, and says so through `log`.

    `sample()` takes one sample and returns True once the stall holds; `watch(sleep)` samples,
    then `sleep(interval)`s, until the stall holds (True) or `stop` is set (False). `sleep` is
    injected, so a test never waits."""

    def __init__(self, path: str | Path | None = None, *, threshold: float | None = None,
                 samples: int | None = None, interval: float | None = None, log=print) -> None:
        self.path = Path(PRESSURE_FILE if path is None else path)
        self.threshold = STALL_PERCENT if threshold is None else threshold
        self.samples = STALL_SAMPLES if samples is None else samples
        self.interval = STALL_INTERVAL if interval is None else interval
        self.log = log
        self.streak = 0
        self.enabled = self.path.is_file()
        if not self.enabled:
            self._off("not found")

    def _off(self, why: str) -> None:
        self.enabled = False
        self.log(f"mutation.py: memory-stall watchdog off: {self.path} {why} (no PSI on this node)")

    def sample(self) -> bool:
        if not self.enabled:
            return False
        value = pressure_full_avg10(_read(self.path) or "")
        if value is None:
            self._off("is unreadable")
            return False
        self.streak = self.streak + 1 if value >= self.threshold else 0
        return self.streak >= self.samples

    def watch(self, sleep, stop: threading.Event | None = None) -> bool:
        while self.enabled and not (stop is not None and stop.is_set()):
            if self.sample():
                return True
            sleep(self.interval)
        return False


class DiskWatchdog:
    """The shard's disk watch: it has run out of room when the free space of the workspace's file
    system is under `floor` bytes, or when what the shard itself holds (`used()`: the prepared tree
    it started with plus its scratch) is over `budget` bytes, the peak its plan states.

    `check_start()` is the look before the clean pass: the node must have the budget and the floor
    free. `sample()` takes one look and returns the reason once the shard is out of room, else ''; the
    watch thread calls it every `interval` seconds and the shard once more as each mutant run ends.
    `watch(sleep, stop)` samples, then `sleep(interval)`s, until a look finds the shard out of room
    (True) or `stop` is set (False); `sleep` is injected, so a test never waits. `peak` is the most
    `used()` has been at any look. `free()` and `used()` are probes a test replaces."""

    def __init__(self, path: str | Path, *, budget: int, floor: int, used, free=None,
                 interval: float | None = None) -> None:
        self.path = Path(path)
        self.budget, self.floor = budget, floor
        self.used = used
        self.free = free or (lambda: shutil.disk_usage(self.path).free)
        self.interval = DISK_INTERVAL if interval is None else interval
        self.peak = 0
        self.reason = ""
        self._lock = threading.Lock()  # the watch thread and the shard's children look at once

    def _say(self, why: str, free: int, used: int) -> str:
        self.reason = self.reason or (f"{DISK_BUDGET_MARKER}: {why} (free {free / GIB:.2f} GiB of the workspace's file system, "
                       f"floor {self.floor / GIB:.2f} GiB; the shard holds {used / GIB:.2f} GiB, "
                       f"budget {self.budget / GIB:.2f} GiB)")
        return self.reason

    def check_start(self) -> str:
        free, used = self.free(), self.used()
        self.peak = max(self.peak, used)
        if free < self.budget + self.floor:
            return self._say("the node does not have the plan's peak and the floor free before the shard starts",
                             free, used)
        return ""

    def sample(self) -> str:
        used, free = self.used(), self.free()
        with self._lock:
            self.peak = max(self.peak, used)
        if free < self.floor:
            return self._say("the free space fell under the floor", free, used)
        if used > self.budget:
            return self._say("the shard holds more than its plan's peak", free, used)
        return ""

    def watch(self, sleep, stop: threading.Event | None = None) -> bool:
        while not (stop is not None and stop.is_set()):
            if self.sample():
                return True
            sleep(self.interval)
        return False


class DiskBudgetExceeded(Exception):
    """The disk watch stopped the shard: an infrastructure failure, retried on another node."""


class ShardStalled(Exception):
    """The memory-stall watchdog stopped the shard: an infrastructure failure, retried elsewhere."""


class CleanPassStopped(Exception):
    """The clean pass was killed because the shard was stopped (the watchdog tripped)."""


class OutputTee:
    """A pipe a child writes its output to: a thread copies it to this process's stdout as it comes (the
    console still shows the child's output live) and keeps its last `keep` bytes in memory, so what the
    child said is read back even when the disk is too full to hold a log of it. `fd` is the write end the
    child gets; `close()` closes it, waits for the copy and returns the kept tail, decoded."""

    def __init__(self, keep: int = LOG_TAIL_BYTES, sink=None) -> None:
        self._read, self.fd = os.pipe()
        self._keep, self._sink, self._tail = keep, sink, bytearray()
        self._thread = threading.Thread(target=self._pump, name="clean-pass-output", daemon=True)
        self._thread.start()

    def _pump(self) -> None:
        sink = self._sink if self._sink is not None else getattr(sys.stdout, "buffer", None)
        with os.fdopen(self._read, "rb", buffering=0) as source:
            while chunk := source.read(65536):
                self._tail += chunk
                del self._tail[:-self._keep]
                try:
                    if sink is not None:
                        sink.write(chunk)
                        sink.flush()
                    else:
                        sys.stdout.write(chunk.decode("utf-8", "replace"))
                        sys.stdout.flush()
                except (OSError, ValueError):  # a console that cannot take it loses the copy, not the tail
                    continue

    def close(self, wait: float = 5.0) -> str:
        with contextlib.suppress(OSError):
            os.close(self.fd)
        self._thread.join(wait)
        return bytes(self._tail).decode("utf-8", "replace")


def clean_pass(root: Path, tree: Path, tests: Sequence[str], junit: Path,
               python: str = sys.executable, *, stop: threading.Event | None = None,
               command=None, poll: float = 0.5,
               scratch: Path | None = None, room=free_bytes) -> tuple[float, dict[str, float]]:
    """mutmut's clean-test pass of a shard: the covering tests, serially, once, in one process,
    over the tree with no mutant active. Returns the seconds it took and each test's duration.
    It runs under the memory-stall watchdog like the mutants do: when `stop` is set it is killed
    with its process group and raises CleanPassStopped. `command(tests)` builds the argv (pytest
    by default). With `scratch` the pass writes its temporary files there. Its output goes to this
    process's stdout through an OutputTee, which keeps the tail. A pass that fails with an environment
    error (`environment_error`) in that tail or in its junit, or that leaves its filesystem with less than
    LOW_ROOM_BYTES free (`room(path)`), raises OSError with that errno (ENOSPC for the room): the shard
    reports it as infrastructure, not as a suite that is not clean, also when the child died before it
    could write any junit."""
    argv = (command(list(tests)) if command else
            [python, "-m", "pytest", "-q", "-p", "no:randomly", "-p", "no:cacheprovider", *RETENTION,
             f"--junitxml={junit}", *tests])
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str((Path(tree) / "src").resolve()),
                                                      env.get("PYTHONPATH", "")]))
    env.pop("MUTANT_UNDER_TEST", None)
    if scratch is not None:
        (Path(scratch) / "tmp").mkdir(parents=True, exist_ok=True)
        env["TMPDIR"] = str(Path(scratch) / "tmp")
    started = time.monotonic()
    tee = OutputTee()
    try:
        code, stopped = _run_until(argv, cwd=root, env=env, log=tee.fd, stop=stop, poll=poll)
    finally:
        output = tee.close()
    seconds = time.monotonic() - started
    if stopped:
        raise CleanPassStopped("the clean pass was stopped")
    if code != 0:
        try:
            recorded = Path(junit).read_text(encoding="utf-8", errors="replace")
        except OSError:  # no junit: the child died before it wrote one
            recorded = ""
        found = environment_error(output) or environment_error(html.unescape(recorded))
        if found is None:
            left = room(scratch if scratch is not None else root)
            if left is not None and left < LOW_ROOM_BYTES:
                found = errno.ENOSPC
        if found is not None:
            raise OSError(found, f"the clean pass over the shard's covering tests exited {code} by an "
                                 f"environment error ({os.strerror(found)}, [Errno {found}])")
        raise GenerateError(f"the clean pass over the shard's covering tests exited {code}: "
                            "mutants are only run against a clean suite")
    return seconds, junit_durations(junit, root)


class Ticker:
    """The heartbeat's wait: `wait(seconds)` returns True once `close()` has been called, False after
    `seconds` have passed. A test injects one that never waits."""

    def __init__(self) -> None:
        self._closed = threading.Event()

    def wait(self, seconds: float) -> bool:
        return self._closed.wait(seconds)

    def close(self) -> None:
        self._closed.set()


class Progress:
    """The shard's progress line, printed to the shard's console (so Jenkins shows it): mutants done
    of total, the killed/survived/timeout/uncovered counts so far, the time since the shard began
    and the phase. `heartbeat` prints one every `PROGRESS_INTERVAL` seconds even when no mutant
    finished, so a shard silent for more than two intervals is hung, not slow."""

    def __init__(self, area: str, total: int, *, clock=time.monotonic, log=None) -> None:
        self.area, self.total, self.clock = area, total, clock
        self.log = log or (lambda line: print(line, flush=True))
        self.began = clock()
        self.counts = {"killed": 0, "survived": 0, "timeout": 0, "uncovered": 0}
        self.done = 0
        self.phase = "setup"
        self._lock = threading.Lock()

    def record(self, status: str) -> None:
        key = "uncovered" if status in ("no tests", "uncovered") else status
        with self._lock:
            self.done += 1
            if key in self.counts:
                self.counts[key] += 1

    def line(self) -> str:
        seconds = int(self.clock() - self.began)
        hours, rest = divmod(seconds, 3600)
        counts = " ".join(f"{name}={count}" for name, count in self.counts.items())
        return (f"mutation.py: progress: {self.area} {self.done}/{self.total} mutants {counts} "
                f"elapsed={hours}:{rest // 60:02d}:{rest % 60:02d} phase={self.phase}")

    def emit(self, phase: str | None = None) -> None:
        with self._lock:
            if phase:
                self.phase = phase
            self.log(self.line())

    def heartbeat(self, ticker: Ticker) -> None:
        while not ticker.wait(PROGRESS_INTERVAL):
            self.emit()


def _peak_child_gb() -> float:
    import resource
    return resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / (1024 * 1024)  # KiB -> GiB


def run_shard(root: Path, out: Path, start: int, count: int, *, timing: AreaTiming,
              memory: tuple[int, str] | None = None, watchdog: StallWatchdog | None = None,
              clean=None, runner=None, clock=time.monotonic, peak_gb=None, sleep=None,
              ticker: Ticker | None = None, progress_log=None, disk: DiskWatchdog | None = None,
              scratch: Scratch | None = None, disk_sleep=None) -> dict:
    """Run mutants `start` .. `start + count` of the area manifest in `out` and return the result.

    The children count and the per-test bound are computed here, never given, and both are in the
    result. The watchdog starts before the shard's setup, so it watches the clean pass as well as
    the mutants; `sleep(seconds)` is its wait between samples (default: a wait that the shard's
    end cuts short). Raises ShardStalled when the watchdog trips, during the clean pass or the
    mutants (no result is written for a stalled shard). The disk watch (`disk`, see DiskWatchdog)
    looks before the clean pass, then every DISK_INTERVAL seconds (waited by `disk_sleep`, as the
    memory watchdog's are by `sleep`) and as each mutant run ends, and raises DiskBudgetExceeded
    the same way, once the node's free space is under the floor or the shard holds more than its
    plan's peak. Everything the shard writes is in `scratch` (default `<out>/scratch`): a mutant
    run's own directory is removed when its outcome is recorded, and the whole of it when the shard
    ends, however it ends. A progress line goes to `progress_log` (the
    console) at least every `PROGRESS_INTERVAL` seconds, waited by `ticker`, from before the setup
    to the last mutant. The last line says `phase=done` only when every runnable mutant ran; a shard
    that ends early for any reason (the watchdog, an error in the clean pass or a mutant run) ends
    with `phase=stopped`."""
    root, out = Path(root), Path(out)
    scratch = scratch or Scratch(out / "scratch")
    scratch.clear()
    fixed = tree_bytes(out)  # the prepared tree: the part of the shard's disk that does not depend on its mutants
    disk = disk or DiskWatchdog(out, budget=int(timing.peak_disk_gb * GIB), floor=int(DISK_FLOOR_GB * GIB),
                                used=lambda: fixed + tree_bytes(scratch.root))
    clean = clean or functools.partial(clean_pass, scratch=scratch.root / "clean")
    runner, peak_gb = runner or run_mutant, peak_gb or _peak_child_gb
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    chosen = manifest["mutants"][start:start + count]
    stats = json.loads((out / "mutants" / "mutmut-stats.json").read_text(encoding="utf-8"))
    by_function = stats["tests_by_mangled_function_name"]
    function = lambda mutant: function_of(mutant["id"])  # noqa: E731
    runnable, covering = shard_tests(chosen, by_function)  # the set the planner charged this shard's setup
    progress = Progress(manifest["area"], len(runnable), clock=clock, log=progress_log)
    ticker = ticker or Ticker()
    beat = threading.Thread(target=progress.heartbeat, args=(ticker,), daemon=True)
    beat.start()
    progress.emit()

    memory_bytes, memory_source = memory or shard_memory()

    watchdog = watchdog or StallWatchdog()
    stop = threading.Event()
    stalled = threading.Event()
    sleep = sleep or (lambda seconds: stop.wait(seconds))
    disk_sleep = disk_sleep or (lambda seconds: stop.wait(seconds))

    def watch() -> None:
        if watchdog.watch(sleep, stop):
            stalled.set()
            stop.set()

    def raise_if_stalled() -> None:
        if stalled.is_set():
            raise ShardStalled(f"memory pressure `full avg10` stayed at or above {watchdog.threshold:g} "
                               f"for {watchdog.samples} samples {watchdog.interval:g} s apart")

    out_of_room = threading.Event()

    def watch_disk() -> None:
        if disk.watch(disk_sleep, stop):
            out_of_room.set()
            stop.set()

    def raise_if_out_of_room() -> None:
        if out_of_room.is_set():
            raise DiskBudgetExceeded(disk.reason)

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    disk_watcher = threading.Thread(target=watch_disk, daemon=True)
    setup_seconds, durations = (0.0, {})
    try:
        if disk.check_start():  # before the first test runs
            out_of_room.set()
            raise_if_out_of_room()
        disk_watcher.start()
        if covering:
            setup_seconds, durations = clean(root, out / "mutants", covering, out / "clean-junit.xml",
                                             stop=stop)
        # a stall found as the clean pass returns ends the heartbeat like any other early end: the
        # check is inside the `try`, so the heartbeat thread never outlives the shard
        raise_if_stalled()
        raise_if_out_of_room()
    except BaseException:
        # a stall during setup is the infrastructure failure, whatever the clean pass then did
        stop.set()
        ticker.close()
        watcher.join(timeout=5)
        if disk_watcher.is_alive():
            disk_watcher.join(timeout=5)
        beat.join(timeout=5)
        scratch.clear()
        progress.emit("stopped")
        raise_if_stalled()
        raise_if_out_of_room()
        raise
    shutil.rmtree(scratch.root / "clean", ignore_errors=True)
    child_gb, child_source = child_rss(timing, peak_gb)
    children = max_children(memory_bytes, child_gb)
    print(f"mutation.py: shard: {manifest['area']} children={children} memory_gib={memory_bytes / GIB:.2f} "
          f"({memory_source}) child_rss_gb={child_gb:.2f} ({child_source}) cpus={os.cpu_count()} "
          f"runnable={len(runnable)} covering_tests={len(covering)} clean_pass_seconds={setup_seconds:.0f} "
          f"sum_of_test_seconds={sum(durations.get(t, 0.0) for t in covering):.0f}", flush=True)
    progress.emit("running")
    bound = per_test_bound([durations.get(t, 0.0) for t in covering])
    outcomes: dict[str, str] = {}
    run_peak = [0]  # the most one mutant run's own scratch held

    def one(mutant: dict) -> None:
        try:
            run(mutant)
        except BaseException:
            stop.set()  # an error in one run ends the others at once: the shard is over, whatever is queued
            raise

    def run(mutant: dict) -> None:
        if stop.is_set():
            return
        tests = by_function[function(mutant)]
        wall = BOUND_MULTIPLE * sum(durations.get(t, 0.0) for t in tests) + bound
        with scratch.run() as directory:
            result = runner(root, out / "mutants", mutant["id"], tests, timeout=wall, stop=stop,
                            command=lambda t: pytest_command(t, per_test_timeout=bound), scratch=directory)
            # a look the moment a run ends, with its scratch still there: a breach found here stops the shard
            # exactly as the watch thread's would, so a run that filled the disk between two looks is never scored
            if disk.sample():
                out_of_room.set()
                stop.set()
        run_peak[0] = max(run_peak[0], result.scratch_bytes)
        if out_of_room.is_set():
            return  # the shard is over as an infrastructure failure: no outcome of this run is recorded
        if result.status != "aborted":
            outcomes[mutant["id"]] = result.status
            progress.record(result.status)
            if result.status == "infrastructure":
                why = ENVIRONMENT_ERRNOS.get(environment_error(result.output) or errno.ENOSPC)
                print(f"mutation.py: infrastructure: {mutant['id']} failed by an environment error ({why}), "
                      "so it says nothing about the mutant: left out of the score", flush=True)

    from concurrent.futures import ThreadPoolExecutor
    began = clock()
    try:
        with ThreadPoolExecutor(max_workers=children) as pool:
            list(pool.map(one, runnable))
    finally:
        stop.set()
        ticker.close()
        watcher.join(timeout=5)
        disk_watcher.join(timeout=5)
        beat.join(timeout=5)
        scratch.clear()
        progress.emit("done" if progress.done == progress.total else "stopped")
    elapsed = clock() - began
    raise_if_stalled()
    raise_if_out_of_room()

    # what the shard holds at its worst: the prepared tree and every child on a run as big as the biggest seen.
    # Its sampled peak (`disk.peak`) is usually lower, because the children rarely all hold their biggest at once;
    # the plan states the larger of the two, so a shard of this size is never stopped by its own budget.
    worst = fixed + children * run_peak[0]
    mutants = []
    for m in chosen:
        if m.get("string_literal"):
            outcome = "string-literal"
        elif m["id"] in outcomes:
            # a run that ran out of room says nothing about its mutant: suspicious, never scored
            outcome = {"no tests": "uncovered", "infrastructure": "suspicious"}.get(outcomes[m["id"]],
                                                                                  outcomes[m["id"]])
        else:
            outcome = "uncovered"
        mutants.append({"id": m["id"], "file": m.get("file"), "line": m.get("line"), "outcome": outcome})
    return {
        "schema": SHARD_SCHEMA, "area": manifest["area"], "start": start, "count": len(chosen),
        "max_children": children, "memory_bytes": memory_bytes, "memory_source": memory_source,
        "child_rss_gb": child_gb, "child_rss_source": child_source, "per_test_bound": bound,
        "watchdog": {"enabled": watchdog.enabled, "threshold": watchdog.threshold,
                     "samples": watchdog.samples, "interval": watchdog.interval},
        "measured": {"setup_seconds": round(setup_seconds, 3),
                     "seconds_per_mutant": round(elapsed / len(runnable), 3) if runnable else 0.0,
                     "peak_child_rss_gb": round(peak_gb(), 3),
                     "peak_disk_gb": round(max(disk.peak, worst) / GIB, 3)},
        "disk": {"budget_gb": round(disk.budget / GIB, 3), "floor_gb": round(disk.floor / GIB, 3),
                 "fixed_gb": round(fixed / GIB, 3), "peak_gb": round(disk.peak / GIB, 3),
                 "peak_run_scratch_bytes": run_peak[0], "bound_gb": round(worst / GIB, 3)},
        "infrastructure": sorted(i for i, status in outcomes.items() if status == "infrastructure"),
        "mutants": mutants,
    }


def _shard_command(args) -> int:
    root = args.root.resolve()
    plan = read_plan(args.plan or root / PLAN_FILE)
    shard_plan_file = args.shard_plan or root / SHARD_PLAN_FILE
    shard_plan = json.loads(shard_plan_file.read_text(encoding="utf-8")) if shard_plan_file.is_file() else {}
    area = json.loads((args.out / "manifest.json").read_text(encoding="utf-8"))["area"]
    timing = area_timing(root, area, plan, shard_plan)
    try:
        result = run_shard(root, args.out, args.start, args.count, timing=timing)
        args.result.parent.mkdir(parents=True, exist_ok=True)
        args.result.write_text(json.dumps(result, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    except ShardStalled as exc:
        print(f"{INFRASTRUCTURE_MARKER}: memory stall: {exc}", file=sys.stderr)
        return INFRASTRUCTURE_EXIT
    except DiskBudgetExceeded as exc:
        print(f"{INFRASTRUCTURE_MARKER}: {exc}", file=sys.stderr)
        return INFRASTRUCTURE_EXIT
    except OSError as exc:
        if exc.errno not in ENVIRONMENT_ERRNOS:
            raise
        # the disk filled (or failed) under the shard, in the clean pass, in a file of its own, or while the
        # small result was written: the node's fault, whatever the shard was doing
        print(f"{INFRASTRUCTURE_MARKER}: {ENVIRONMENT_ERRNOS[exc.errno]}: {exc}", file=sys.stderr)
        shutil.rmtree(args.out / "scratch", ignore_errors=True)
        return INFRASTRUCTURE_EXIT
    print(f"{area}: shard {args.start}+{result['count']} with {result['max_children']} children, "
          f"per-test bound {result['per_test_bound']:g} s -> {args.result}")
    return 0


# --- merging shard results -----------------------------------------------------------------------

MERGE_SCHEMA = 1
THRESHOLD_Z = 1.96
THRESHOLD_FLOOR_PP = 1.0
OUTCOMES = ("killed", "survived", "timeout", "uncovered", "suspicious", "string-literal")


def threshold_pp(killed: int, n: int) -> float:
    """The drop, in percentage points, that is more than noise for a run with `killed` kills of n
    scored mutants: 1.96 * sqrt(2 p (1 - p) / n) for the exact p = killed / n (never the rounded
    score), rounded to 0.01 pp and never under 1 pp."""
    if not n:
        return THRESHOLD_FLOOR_PP
    p = killed / n
    return max(THRESHOLD_FLOOR_PP, round(100.0 * THRESHOLD_Z * math.sqrt(2 * p * (1 - p) / n), 2))


def merge_results(shards: Sequence[Mapping], manifest: Mapping | None = None, sha: str | None = None) -> dict:
    """One area result from its shard results: counts, score, threshold and every mutant once.
    `sha` is the commit the mutants were run at: a later build's `BEFORE` reads it as its base."""
    if not shards:
        raise GenerateError("merge: no shard result")
    areas = {s.get("area") for s in shards}
    if len(areas) != 1 or None in areas:
        raise GenerateError(f"merge: the shard results are of {sorted(map(str, areas))}, not one area")
    area = areas.pop()
    if manifest is not None and manifest.get("area") != area:
        raise GenerateError(f"merge: the manifest is of {manifest.get('area')!r}, the shards of {area!r}")
    seen: dict[str, int] = {}
    mutants = []
    for index, shard in enumerate(shards):
        for mutant in shard["mutants"]:
            if mutant["id"] in seen:
                raise GenerateError(f"merge: mutant {mutant['id']} is in shards {seen[mutant['id']]} "
                                    f"and {index}: every id is run once")
            if mutant["outcome"] not in OUTCOMES:
                raise GenerateError(f"merge: mutant {mutant['id']} has the outcome "
                                    f"{mutant['outcome']!r}, not one of {', '.join(OUTCOMES)}")
            seen[mutant["id"]] = index
            mutants.append({"id": mutant["id"], "file": mutant.get("file"), "line": mutant.get("line"),
                            "outcome": mutant["outcome"]})
    if manifest is not None:
        missing = [m["id"] for m in manifest["mutants"] if m["id"] not in seen]
        if missing:
            raise GenerateError(f"merge: {len(missing)} mutants of the manifest are in no shard, "
                                f"first {missing[0]}")
    counts = {o: sum(1 for m in mutants if m["outcome"] == o) for o in OUTCOMES}
    n = counts["killed"] + counts["survived"]
    score = round(100.0 * counts["killed"] / n, 2) if n else None
    weights = [s.get("count", len(s["mutants"])) for s in shards]
    measured = [s.get("measured") for s in shards]
    result = {
        "schema": MERGE_SCHEMA, "area": area, "score": score, "n": n,
        "killed": counts["killed"], "survived": counts["survived"], "uncovered": counts["uncovered"],
        "timeout": counts["timeout"], "suspicious": counts["suspicious"],
        "string_literal": counts["string-literal"], "threshold_pp": threshold_pp(counts["killed"], n),
        "mode": manifest.get("mode") if manifest else None,
        "seed": manifest.get("seed") if manifest else None,
        "base": manifest.get("base") if manifest else None,
        "sha": sha,
        "shards": [{"start": s.get("start"), "count": s.get("count"), "max_children": s.get("max_children"),
                    "per_test_bound": s.get("per_test_bound")} for s in shards],
        "mutants": sorted(mutants, key=lambda m: m["id"]),
    }
    if manifest and "changed_functions" in manifest:  # the functions that changed since the before build
        result["changed_functions"] = sorted(manifest["changed_functions"])
    if all(isinstance(m, dict) for m in measured):
        total = sum(weights) or 1
        result["measured"] = {
            "setup_seconds": max(m["setup_seconds"] for m in measured),
            "seconds_per_mutant": round(sum(m["seconds_per_mutant"] * w
                                            for m, w in zip(measured, weights)) / total, 3),
            "peak_child_rss_gb": max(m["peak_child_rss_gb"] for m in measured),
        }
        disks = [m["peak_disk_gb"] for m in measured if "peak_disk_gb" in m]
        if disks:  # the biggest a shard held; a shard of before the disk budget has none, and the others still count
            result["measured"]["peak_disk_gb"] = max(disks)
    return result


def _merge_command(args) -> int:
    shards = [json.loads(path.read_text(encoding="utf-8")) for path in args.shards]
    manifest = json.loads(args.manifest.read_text(encoding="utf-8")) if args.manifest else None
    result = merge_results(shards, manifest, args.sha or None)
    out = args.out or Path("mutation") / f"{result['area']}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{result['area']}: score {result['score']} over n={result['n']} "
          f"(threshold {result['threshold_pp']} pp, {result['uncovered']} uncovered, "
          f"{result['timeout']} timeout) -> {out}")
    return 0


# --- the paired comparison -----------------------------------------------------------------------

COMPARE_SCHEMA = 1
SCORED = ("killed", "survived")


def function_of(mutant_id: str) -> str:
    """The mangled function name of a mutant id (`ralphd.engine.pricing.x_cost`)."""
    return mutant_id.rpartition("__mutmut_")[0]


def _percent(killed: int, n: int) -> float | None:
    return round(100.0 * killed / n, 2) if n else None


def _tally(mutants: Sequence[Mapping]) -> dict:
    counts = {o: sum(1 for m in mutants if m["outcome"] == o) for o in OUTCOMES}
    n = counts["killed"] + counts["survived"]
    return {"score": _percent(counts["killed"], n), "n": n, "killed": counts["killed"],
            "survived": counts["survived"], "timeout": counts["timeout"],
            "uncovered": counts["uncovered"]}


def _by_id(side: str, result: Mapping) -> dict[str, Mapping]:
    out: dict[str, Mapping] = {}
    for mutant in result.get("mutants", []):
        if mutant["id"] in out:
            raise GenerateError(f"compare: mutant {mutant['id']} is twice in the {side} file")
        out[mutant["id"]] = mutant
    return out


def _where(new: Mapping, old: Mapping) -> dict:
    return {"id": new["id"], "file": new.get("file") or old.get("file"),
            "line": new.get("line") or old.get("line")}


def compare_results(before: Mapping, after: Mapping, diff: Mapping | None = None) -> dict:
    """The paired comparison of two results of one area: before/after scores over the pair, the
    before run's threshold, the verdict, the lost kills and the changed functions' own section."""
    if before.get("area") != after.get("area") or before.get("area") is None:
        raise GenerateError(f"compare: the files are of areas {before.get('area')!r} and "
                            f"{after.get('area')!r}, not one area")
    if not isinstance(before.get("threshold_pp"), (int, float)):
        raise GenerateError("compare: the before file records no threshold_pp: it is "
                            "computed when the before run is merged, never here")
    if diff is not None and diff.get("area") not in (None, before["area"]):
        raise GenerateError(f"compare: the diff result is of {diff.get('area')!r}, "
                            f"the area is {before['area']!r}")
    changed = set(after.get("changed_functions") or [])
    diff_mutants = list(diff["mutants"]) if diff is not None else []
    changed |= {function_of(m["id"]) for m in diff_mutants}
    old, new = _by_id("before", before), _by_id("after", after)
    old = {i: m for i, m in old.items() if function_of(i) not in changed}
    changed_after = [m for i, m in new.items() if function_of(i) in changed]
    new = {i: m for i, m in new.items() if function_of(i) not in changed}
    if set(old) != set(new):
        differing = set(old) ^ set(new)
        first = min(differing)
        side = "the before file only" if first in old else "the after file only"
        raise GenerateError(f"compare: the mutant ids differ: {first} is in {side} "
                            f"({len(differing)} ids differ in all)")
    paired = [i for i in sorted(old) if old[i]["outcome"] in SCORED and new[i]["outcome"] in SCORED]
    killed_before = sum(1 for i in paired if old[i]["outcome"] == "killed")
    killed_after = sum(1 for i in paired if new[i]["outcome"] == "killed")
    n = len(paired)
    lost = [_where(new[i], old[i]) for i in paired
            if old[i]["outcome"] == "killed" and new[i]["outcome"] == "survived"]
    lost_uncovered = [_where(new[i], old[i]) for i in sorted(old)
                      if old[i]["outcome"] == "killed" and new[i]["outcome"] == "uncovered"]
    threshold = float(before["threshold_pp"])
    drop = round(100.0 * (killed_before - killed_after) / n, 6) if n else None
    failed = drop > threshold if n else any(m["outcome"] in SCORED for m in old.values())
    changed_scored = diff_mutants if diff is not None else changed_after
    return {
        "schema": COMPARE_SCHEMA, "area": before["area"], "verdict": "fail" if failed else "pass",
        "before": {"score": _percent(killed_before, n), "n": n, "killed": killed_before},
        "after": {"score": _percent(killed_after, n), "n": n, "killed": killed_after},
        "drop_pp": drop, "threshold_pp": threshold, "n": n,
        "timeout": sum(1 for i in old if "timeout" in (old[i]["outcome"], new[i]["outcome"])),
        "uncovered": sum(1 for i in old if "uncovered" in (old[i]["outcome"], new[i]["outcome"])),
        "lost_kills": lost, "lost_to_uncovered": lost_uncovered,
        "changed": {"functions": sorted(changed), "mode": "diff" if diff is not None else "after",
                    **_tally(changed_scored),
                    "mutants": [{"id": m["id"], "file": m.get("file"), "line": m.get("line"),
                                 "outcome": m["outcome"]}
                                for m in sorted(changed_scored, key=lambda m: m["id"])]},
    }


def format_comparison(c: Mapping) -> list[str]:
    lines = [f"{c['area']}: before {c['before']['score']} ({c['before']['killed']}/{c['n']}) "
             f"after {c['after']['score']} ({c['after']['killed']}/{c['n']}) "
             f"threshold {c['threshold_pp']} pp verdict {c['verdict']}",
             f"  paired n={c['n']}, {c['timeout']} timeout and {c['uncovered']} uncovered left out, "
             f"{len(c['lost_kills'])} lost kills"]
    if not c["n"] and c["verdict"] == "fail":
        lines.append("  no mutant is scored on both sides, though the before run scored some: "
                     "the drop cannot be measured, so the area fails")
    lines += [f"  lost kill {m['id']} {m['file']}:{m['line']}" for m in c["lost_kills"]]
    lines += [f"  killed before, no test covers it now: {m['id']} {m['file']}:{m['line']}"
              for m in c["lost_to_uncovered"]]
    ch = c["changed"]
    if ch["functions"]:
        lines.append(f"  changed functions ({len(ch['functions'])}, {ch['mode']} mode): score {ch['score']} "
                     f"over n={ch['n']}, {ch['timeout']} timeout, {ch['uncovered']} uncovered, "
                     f"not in the verdict")
        lines += [f"  changed-function mutant {m['id']} {m['file']}:{m['line']} {m['outcome']}"
                  for m in ch["mutants"]]
    return lines


def _compare_command(args) -> int:
    before = json.loads(args.before.read_text(encoding="utf-8"))
    after = json.loads(args.after.read_text(encoding="utf-8"))
    diff = json.loads(args.diff.read_text(encoding="utf-8")) if args.diff else None
    comparison = compare_results(before, after, diff)
    after["comparison"] = comparison
    args.after.write_text(json.dumps(after, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print("\n".join(format_comparison(comparison)))
    return 1 if comparison["verdict"] == "fail" else 0


def _finalize_command(args) -> int:
    """`merge`, then (with --before) `compare`: the area's file is written, with its comparison, whatever
    the verdict, and the exit status is the verdict's (1), a refusal's (2) or 0."""
    shards = [json.loads(path.read_text(encoding="utf-8")) for path in args.shards]
    manifest = json.loads(args.manifest.read_text(encoding="utf-8")) if args.manifest else None
    result = merge_results(shards, manifest, args.sha or None)
    out = args.out or Path("mutation") / f"{result['area']}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    comparison = None
    if args.before is not None:
        before = json.loads(args.before.read_text(encoding="utf-8"))
        try:
            comparison = compare_results(before, result)
        finally:  # a refused pair still leaves the area's own result for the archive
            if comparison is None:
                out.write_text(json.dumps(result, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        result["comparison"] = comparison
    out.write_text(json.dumps(result, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{result['area']}: score {result['score']} over n={result['n']} "
          f"(threshold {result['threshold_pp']} pp, {result['uncovered']} uncovered, "
          f"{result['timeout']} timeout) -> {out}")
    if comparison is None:
        return 0
    print("\n".join(format_comparison(comparison)))
    return 1 if comparison["verdict"] == "fail" else 0


def before_sha(directory: Path, areas: Sequence[str], mode: str, seed: str) -> str:
    """The commit the `BEFORE` build ran its mutants at: every wanted area's file in `directory`
    (the build's archived `mutation/`) must exist, record that one sha and have been made by the
    same selection as this build (the same seed, or diff mode), or the build is refused
    here, before an hour of mutants is run against a before that `compare` would refuse."""
    shas = set()
    for area in areas:
        path = directory / f"{area}.json"
        if not path.is_file():
            raise GenerateError(f"BEFORE: the build archived no {path.name} for the area {area!r} "
                                f"(it ran {', '.join(sorted(p.stem for p in directory.glob('*.json'))) or 'no area'})")
        before = json.loads(path.read_text(encoding="utf-8"))
        if not before.get("sha"):
            raise GenerateError(f"BEFORE: {path.name} records no sha: the build ran before the pipeline "
                                "recorded the commit, so its changed functions cannot be told")
        if before.get("mode") == "sample" and (mode != "sample" or str(before.get("seed")) != seed):
            raise GenerateError(f"BEFORE: {path.name} is a sample of seed {before.get('seed')!r}; this build "
                                f"is MODE={mode} SEED={seed!r}, which picks other mutants")
        if before.get("mode") == "diff" and mode != "diff":
            raise GenerateError(f"BEFORE: {path.name} is a diff run; this build is MODE={mode}, "
                                "which picks other mutants")
        shas.add(before["sha"])
    if len(shas) != 1:
        raise GenerateError(f"BEFORE: the areas' files record {len(shas)} different shas: "
                            f"{', '.join(sorted(shas)) or 'none'}")
    return shas.pop()


def _before_command(args) -> int:
    areas = [a for a in _AREA_SEPARATORS.split(os.environ.get("AREAS", "")) if a]
    print(before_sha(args.dir, areas, (os.environ.get("MODE") or "").strip(),
                     (os.environ.get("SEED") or "").strip()))
    return 0


def _seed(text: str) -> int | str:
    return int(text) if text.lstrip("-").isdigit() else text


# --- the pipeline's parameters -------------------------------------------------------------------

MODES = ("sample", "diff")
_SHA_PATTERN = re.compile(r"[0-9a-fA-F]{7,40}")
_REF_PATTERN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/~^@{}-]*")
_SEED_PATTERN = re.compile(r"[A-Za-z0-9_.-]+")
_AREA_SEPARATORS = re.compile(r"[\s,]+")


def validate_parameters(root: Path, env: Mapping[str, str]) -> dict:
    """The pipeline's parameters (ci/mutation.Jenkinsfile), checked before any node is asked for:
    the resolved areas, mode, seed, base, before and shard minutes. A parameter that cannot be
    served raises GenerateError naming it, so a build fails in its first stage, in seconds."""
    known = sorted(set(tier_layers.load_area_table(root).values()))
    text = (env.get("AREAS") or "").strip()
    if not text:
        raise GenerateError(f"AREAS is empty: name areas ({', '.join(known)}) or `all`")
    names = [a for a in _AREA_SEPARATORS.split(text) if a]
    if names == ["all"]:
        names = known
    for name in names:
        if name not in known:
            raise GenerateError(f"AREAS names {name!r}, which is not an area; the area table has "
                                f"{', '.join(known)} (or `all`)")
    mode = (env.get("MODE") or "").strip()
    if mode not in MODES:
        raise GenerateError(f"MODE is {mode!r}, not one of {', '.join(MODES)}")
    base = (env.get("BASE") or "").strip()
    if mode == "diff" and not base:
        raise GenerateError("BASE is empty: MODE=diff scores the functions changed since BASE, "
                            "so it names a commit or branch")
    if base and not _REF_PATTERN.fullmatch(base):
        raise GenerateError(f"BASE {base!r} is not a git revision")
    seed = (env.get("SEED") or "").strip()
    if mode == "sample" and not _SEED_PATTERN.fullmatch(seed):
        raise GenerateError(f"SEED is {seed!r}: MODE=sample takes a seed of letters, digits, "
                            "`.`, `_` and `-`")
    sha = (env.get("SHA") or "").strip()
    if sha and not _SHA_PATTERN.fullmatch(sha):
        raise GenerateError(f"SHA {sha!r} is not a commit hash (7 to 40 hex digits), or empty")
    before = (env.get("BEFORE") or "").strip()
    if before and not (before.isascii() and before.isdigit() and int(before) > 0):
        raise GenerateError(f"BEFORE {before!r} is not a build number of an earlier mutation build")
    minutes_text = (env.get("SHARD_MINUTES") or "").strip() or str(DEFAULT_SHARD_MINUTES)
    try:
        minutes = float(minutes_text)
    except ValueError:
        raise GenerateError(f"SHARD_MINUTES {minutes_text!r} is not a number of minutes") from None
    if not math.isfinite(minutes) or minutes <= 0:
        raise GenerateError(f"SHARD_MINUTES must be a positive number of minutes, not {minutes_text}")
    return {"areas": names, "mode": mode, "seed": seed if mode == "sample" else "", "base": base,
            "sha": sha, "before": before, "shard_minutes": minutes}


def _validate_command(args) -> int:
    resolved = validate_parameters(args.root.resolve(), os.environ)
    print(f"areas={','.join(resolved['areas'])}")
    print(f"mode={resolved['mode']}")
    print(f"shard_minutes={resolved['shard_minutes']:g}")
    return 0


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
    gen.add_argument("--changed-since", default=None, metavar="REV",
                     help="also every mutant of the functions changed since REV (a BEFORE build's sha), "
                          "in full, named in the manifest's changed_functions")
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

    shard = sub.add_parser("shard", help="run one shard's mutants with computed children and bound")
    shard.add_argument("--out", type=Path, required=True, help="the area's generated and mapped directory")
    shard.add_argument("--start", type=int, required=True)
    shard.add_argument("--count", type=int, required=True)
    shard.add_argument("--result", type=Path, required=True, metavar="FILE")
    shard.add_argument("--plan", type=Path, default=None, metavar="FILE")
    shard.add_argument("--shard-plan", type=Path, default=None, metavar="FILE")
    shard.add_argument("--root", type=Path, default=REPO_ROOT)

    merge = sub.add_parser("merge", help="one scored mutation/AREA.json from an area's shard results")
    merge.add_argument("shards", nargs="+", type=Path, metavar="SHARD_RESULT")
    merge.add_argument("--out", type=Path, default=None, metavar="FILE", help="default: mutation/AREA.json")
    merge.add_argument("--manifest", type=Path, default=None, metavar="FILE",
                       help="the area's manifest: every mutant of it must be in a shard")

    merge.add_argument("--sha", default=None, help="the commit the mutants ran at, recorded in the result")

    final = sub.add_parser("finalize", help="merge an area's shard results and, with --before, compare them")
    final.add_argument("shards", nargs="+", type=Path, metavar="SHARD_RESULT")
    final.add_argument("--out", type=Path, default=None, metavar="FILE", help="default: mutation/AREA.json")
    final.add_argument("--manifest", type=Path, default=None, metavar="FILE",
                       help="the area's manifest: every mutant of it must be in a shard")
    final.add_argument("--sha", default=None, help="the commit the mutants ran at, recorded in the result")
    final.add_argument("--before", type=Path, default=None, metavar="BEFORE",
                       help="the BEFORE build's mutation/AREA.json: the comparison is written into the result")

    prior = sub.add_parser("before", help="the sha a BEFORE build ran at, its files checked (AREAS, MODE, SEED "
                           "read from the environment)")
    prior.add_argument("--dir", type=Path, required=True, help="the BEFORE build's archived mutation/ directory")

    compare = sub.add_parser("compare", help="the paired check of an area's result against its before")
    compare.add_argument("before", type=Path, metavar="BEFORE")
    compare.add_argument("after", type=Path, metavar="AFTER", help="the comparison is written into it")
    compare.add_argument("--diff", type=Path, default=None, metavar="DIFF_RESULT",
                         help="the diff-mode result of the functions changed between the two shas")

    excludes = sub.add_parser("excludes", help=f"check {EXCLUDE_FILE} against the tests")
    excludes.add_argument("--root", type=Path, default=REPO_ROOT)
    excludes.add_argument("--write", action="store_true", help="rewrite the file from the tests")
    planner = sub.add_parser("plan", help="pack each area's mutants into shards that fit SHARD_MINUTES")
    planner.add_argument("--areas", default=None, help="comma-separated areas, or `all` (default: "
                         "the --count areas, else every area with a manifest)")
    planner.add_argument("--manifests", type=Path, default=Path("mutation"), metavar="DIR",
                         help="DIR/AREA/manifest.json gives an area's mutant count (default: mutation)")
    planner.add_argument("--count", action="append", type=_count_pair, metavar="AREA=N",
                         help="the mutant count of an area, instead of its manifest")
    planner.add_argument("--shard-minutes", type=float, default=None, metavar="M",
                         help=f"default: ${SHARD_MINUTES_ENV}, else {DEFAULT_SHARD_MINUTES}")
    planner.add_argument("--plan", type=Path, default=None, metavar="FILE",
                         help=f"default: {PLAN_FILE} in the root")
    planner.add_argument("--shard-plan", type=Path, default=None, metavar="FILE",
                         help=f"the fallback's recorded durations (default: {SHARD_PLAN_FILE})")
    planner.add_argument("--from", dest="build", type=Path, default=None, metavar="BUILD",
                         help="rewrite the plan file from an archived build's results")
    planner.add_argument("--out", type=Path, default=None, help="default: stdout")
    planner.add_argument("--lines", action="store_true",
                         help="print one tab-separated line per shard (id, area, start, count, "
                              "expected seconds, peak disk GB) instead of the JSON document on stdout")
    planner.add_argument("--root", type=Path, default=REPO_ROOT)
    check = sub.add_parser("validate", help="check the pipeline's parameters (AREAS, MODE, SEED, BASE, "
                           "BEFORE, SHA, SHARD_MINUTES, read from the environment)")
    check.add_argument("--root", type=Path, default=REPO_ROOT)
    args = parser.parse_args(argv)

    try:
        if args.command == "plan":
            return _plan_command(args)
        if args.command == "validate":
            return _validate_command(args)
        if args.command == "generate":
            out = args.out or Path("mutation") / args.area
            manifest = generate(args.root, args.area, out, sample=args.sample, diff=args.diff,
                                changed_since=args.changed_since)
            print(f"{args.area}: {len(manifest['mutants'])} of {manifest['generated']} mutants "
                  f"({manifest['mode']}) -> {out}")
            return 0
        if args.command == "map":
            return _map_command(args)
        if args.command == "run":
            return _run_command(args)
        if args.command == "shard":
            return _shard_command(args)
        if args.command == "merge":
            return _merge_command(args)
        if args.command == "compare":
            return _compare_command(args)
        if args.command == "finalize":
            return _finalize_command(args)
        if args.command == "before":
            return _before_command(args)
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
