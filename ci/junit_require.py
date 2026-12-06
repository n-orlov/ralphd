#!/usr/bin/env python3
"""ci/junit_require.py <junit.xml> <test_module.py> -- fail unless every test of the module ran
and passed.

A lane whose job is to run one module (the full matrix's arm64 worker, ci/jenkins-tier.sh
arm64-worker) is green only when that module's tests actually executed. A pytest exit status of 0
does not say so: a run that only collected (--collect-only), deselected everything, or skipped
every node (no docker daemon) exits 0 too. This reads the lane's JUnit XML and requires, for every
top-level `test_*` function of the module, at least one <testcase> of that module with that name
(a parametrized node counts as `name[...]`), and no such <testcase> skipped, failed or errored.
A module with no test function, a JUnit file that is missing or does not parse, or one that
records none of the module's tests, fails.

Stdlib only.
"""
from __future__ import annotations

import ast
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

NOT_PASSED = ("skipped", "failure", "error")


def module_tests(module: Path) -> list[str]:
    """The names of the module's top-level test functions, in source order."""
    tree = ast.parse(module.read_text(), filename=str(module))
    return [node.name for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")]


def _of_module(case: ET.Element, module: Path) -> bool:
    dotted = ".".join(module.with_suffix("").parts)
    classname = case.get("classname", "")
    return classname == dotted or classname.endswith("." + module.stem) or classname == module.stem


def problems(junit: Path, module: Path) -> list[str]:
    wanted = module_tests(module)
    if not wanted:
        return [f"{module} defines no test function"]
    root = ET.parse(junit).getroot()
    cases = [c for c in root.iter("testcase") if _of_module(c, module)]
    found = []
    for name in wanted:
        mine = [c for c in cases if c.get("name", "") == name or c.get("name", "").startswith(name + "[")]
        if not mine:
            found.append(f"{name}: did not run")
            continue
        for case in mine:
            outcome = next((child.tag for child in case if child.tag in NOT_PASSED), None)
            if outcome:
                found.append(f"{case.get('name')}: {outcome}")
    return found


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__.split("\n\n")[0], file=sys.stderr)
        return 2
    junit, module = Path(argv[1]), Path(argv[2])
    try:
        found = problems(junit, module)
    except (ET.ParseError, SyntaxError, OSError) as exc:
        print(f"junit_require: {exc}", file=sys.stderr)
        return 1
    if found:
        for line in found:
            print(f"junit_require: {module}: {line}", file=sys.stderr)
        return 1
    print(f"junit_require: {module}: {len(module_tests(module))} test function(s) ran and passed")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
