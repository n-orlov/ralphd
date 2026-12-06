"""Guard (PRD E.3): the Jenkinsfile never calls a closure method on the String[] that `split()` returns.

Jenkins runs the pipeline as CPS-transformed Groovy and saves its state whenever a step finishes. A
closure method such as `findAll { ... }` or `each { ... }` on a String[] keeps a
`org.codehaus.groovy.util.ArrayIterator` in that state, and an array iterator is not serializable: a
save while one is live (another parallel branch finishing a step is enough) fails the stage with
NotSerializableException, intermittently and only on builds with many parallel branches. A split
result is turned into a List (`as List`) and walked by index instead.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
JENKINSFILE = REPO / "Jenkinsfile"

CLOSURE_METHODS = (
    "findAll", "find", "each", "eachWithIndex", "collect", "any", "every", "sum", "inject",
    "groupBy", "countBy", "sort", "unique", "findResults", "collectEntries", "grep",
)
# `.split(<one argument, at most one nested call>)` straight followed by a closure method.
_SPLIT_THEN_CLOSURE = re.compile(
    r"\.split\((?:[^()]|\([^()]*\))*\)\s*\.\s*(?:" + "|".join(CLOSURE_METHODS) + r")\b"
)


def split_array_closure_calls(text: str) -> list[str]:
    """Each `.split(...).<closure method>` in the Jenkinsfile text, comments left out."""
    code = "\n".join(line.split("//", 1)[0] if not re.search(r"['\"/].*//", line) else line
                     for line in text.splitlines())
    return [m.group(0) for m in _SPLIT_THEN_CLOSURE.finditer(code)]


def test_the_jenkinsfile_walks_no_split_array_with_a_closure_method():
    found = split_array_closure_calls(JENKINSFILE.read_text())
    assert found == [], (
        f"a closure method on split()'s String[] holds a non-serializable array iterator in the "
        f"pipeline state (NotSerializableException when a save races it); use `as List` and a "
        f"for loop by index: {found}"
    )


def test_the_jenkinsfile_still_splits_and_walks_a_list_by_index():
    text = JENKINSFILE.read_text()
    helper = text[text.index("def splitWords("):]
    helper = helper[: helper.index("\n}\n")]
    assert "split(/[\\s,]+/) as List" in helper
    assert "for (int i = 0; i < parts.size(); i++)" in helper
    for caller in ("extendedArches", "gateWorkerArches", "onlyStages"):
        body = text[text.index(f"def {caller}("):]
        body = body[: body.index("\n}\n")]
        assert "splitWords(" in body, f"{caller} must take its words from splitWords"


@pytest.mark.parametrize(
    "line",
    [
        "return v.split(/[\\s,]+/).findAll { it }",
        "readFile('x').split('\\n').each { line ->",
        "def n = s.trim().split(/\\s+/).collect { it.trim() }",
        "def ok = v.split(',').any { it == 'a' }",
        "def x = v.split(',')\n  .findAll { it }",
    ],
)
def test_the_guard_rejects_a_closure_method_on_a_split_array(line):
    assert split_array_closure_calls(line), line


@pytest.mark.parametrize(
    "line",
    [
        "def parts = v.split(/[\\s,]+/) as List",
        "def toks = s.trim().split(/\\s+/) as List",
        "def f = lines[i].trim().split('\\t')",
        "// v.split(',').findAll { it } would hold an array iterator",
        "def unknown = onlyStages().findAll { !known.contains(it) }",
    ],
)
def test_the_guard_accepts_a_split_list_or_a_comment(line):
    assert split_array_closure_calls(line) == [], line
