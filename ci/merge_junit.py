#!/usr/bin/env python3
"""ci/merge_junit.py <out.xml> <junit.xml>... -- merge JUnit XML files into one.

The gate's shards each write junit-<shard id>.xml. The controller merges them into the one
file the build archives and Jenkins' Test Result page reads (and ci/shard_plan.py --build-url
reads back as recorded durations): every <testsuite> of every input, under one <testsuites>
whose totals are the sums. A file that does not parse is named on stderr and fails the merge:
a shard's results are never dropped silently.

One exception, and only this one: a testcase that was SKIPPED in one file is dropped when
the same node (classname and name) PASSED in another file of the same merge. A node that
needs a client only one lane's image carries (the codex CLI behind the OpenAI Responses
proof) skips in every other lane by design; the report then holds the passing node once
instead of a pass beside a skip of the very same node. A skip with no pass, and a skip
beside a failing or erroring copy, stay exactly as they were.

Stdlib only.
"""
from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from pathlib import Path

TOTALS = ("tests", "failures", "errors", "skipped")


def _key(case: ET.Element) -> tuple[str, str]:
    return (case.get("classname", ""), case.get("name", ""))


def _outcome(case: ET.Element) -> str:
    for child in case:
        if child.tag in ("failure", "error", "skipped"):
            return child.tag
    return "passed"


def drop_superseded_skips(suites: list[ET.Element]) -> None:
    """Remove each skipped testcase whose node passed in another suite, fixing that suite's counts."""
    passed = {_key(c) for suite in suites for c in suite.iter("testcase") if _outcome(c) == "passed"}
    for suite in suites:
        for case in list(suite.findall("testcase")):
            if _outcome(case) == "skipped" and _key(case) in passed:
                suite.remove(case)
                for name in ("tests", "skipped"):
                    suite.set(name, str(max(0, int(suite.get(name, "0") or 0) - 1)))


def merge(paths: list[Path]) -> ET.Element:
    root = ET.Element("testsuites")
    totals = {name: 0 for name in TOTALS}
    seconds = 0.0
    parsed_suites: list[ET.Element] = []
    for path in paths:
        parsed = ET.parse(path).getroot()
        parsed_suites.extend([parsed] if parsed.tag == "testsuite" else list(parsed.iter("testsuite")))
    drop_superseded_skips(parsed_suites)
    for suite in parsed_suites:
        root.append(suite)
        for name in TOTALS:
            totals[name] += int(suite.get(name, "0") or 0)
        seconds += float(suite.get("time", "0") or 0)
    for name, value in totals.items():
        root.set(name, str(value))
    root.set("time", f"{seconds:.3f}")
    return root


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(__doc__.split("\n\n")[0], file=sys.stderr)
        return 2
    out, inputs = Path(argv[1]), [Path(a) for a in argv[2:]]
    try:
        merged = merge(inputs)
    except (ET.ParseError, OSError) as exc:
        print(f"merge_junit: {exc}", file=sys.stderr)
        return 1
    ET.indent(merged)
    ET.ElementTree(merged).write(out, encoding="utf-8", xml_declaration=True)
    print(f"merged {len(inputs)} junit file(s): tests={merged.get('tests')} "
          f"failures={merged.get('failures')} errors={merged.get('errors')} "
          f"skipped={merged.get('skipped')}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
