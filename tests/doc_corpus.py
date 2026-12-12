"""The documents the conformance family checks, read once per session.

`tests/component/docs/conformance/` holds the document-against-code checks as named
clauses. A clause is a statement a document makes about the code (or about
another document), a check that returns the ways the statement is false, and --
where the statement can be broken by an edit -- the edit that breaks it. The
session-scoped `corpus` fixture (conformance/conftest.py) is the one `Corpus`
every clause reads: each document is read from disk, split into lines and
whitespace-flattened at most once, however many clauses ask for it.

A clause's failure message always begins with its id and the documents it
reads, so a drifted document fails a test that names the sentence it broke.
`Corpus.drifted` is how a test plants such a drift without touching the tree:
it returns a corpus that serves an edited copy of one document and shares every
other cached read with its parent.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _heading_level(heading: str) -> int:
    return len(heading) - len(heading.lstrip("#"))


class Corpus:
    """Documents of one checkout, each read and split at most once."""

    def __init__(self, root: Path = REPO_ROOT,
                 overrides: dict[str, str] | None = None) -> None:
        self.root = root
        self._overrides = dict(overrides or {})
        self._text: dict[str, str] = {}
        self._lines: dict[str, list[str]] = {}
        self._flat: dict[str, str] = {}
        self._docs: tuple[str, ...] | None = None

    def text(self, rel: str) -> str:
        if rel in self._overrides:
            return self._overrides[rel]
        if rel not in self._text:
            self._text[rel] = (self.root / rel).read_text(encoding="utf-8")
        return self._text[rel]

    def lines(self, rel: str) -> list[str]:
        if rel not in self._lines:
            self._lines[rel] = self.text(rel).splitlines()
        return self._lines[rel]

    def flat(self, rel: str) -> str:
        """The document with every run of whitespace collapsed to one space."""
        if rel not in self._flat:
            self._flat[rel] = " ".join(self.text(rel).split())
        return self._flat[rel]

    def section(self, rel: str, heading: str) -> str:
        """The section opened by the first line starting with `heading`, up to
        the next heading of the same or a shallower level."""
        lines = self.lines(rel)
        start = next(i for i, line in enumerate(lines) if line.startswith(heading))
        level = _heading_level(heading)
        end = len(lines)
        for i in range(start + 1, len(lines)):
            if re.match(rf"#{{1,{level}}} ", lines[i]):
                end = i
                break
        return "\n".join(lines[start:end])

    def docs(self) -> tuple[str, ...]:
        """README.md, SPEC.md and every docs/*.md, by repo-relative path."""
        if self._docs is None:
            extra = sorted(p.relative_to(self.root).as_posix()
                           for p in (self.root / "docs").glob("*.md"))
            self._docs = ("README.md", "SPEC.md", *extra)
        return self._docs

    def drifted(self, rel: str, edit: Callable[[str], str]) -> Corpus:
        """A corpus serving `edit(text)` for `rel`; the edit must change it."""
        before = self.text(rel)
        after = edit(before)
        assert after != before, f"the planted drift left {rel} unchanged"
        child = Corpus(self.root, {**self._overrides, rel: after})
        child._text = {k: v for k, v in self._text.items() if k != rel}
        child._lines = {k: v for k, v in self._lines.items() if k != rel}
        child._flat = {k: v for k, v in self._flat.items() if k != rel}
        child._docs = self._docs
        return child


def append(extra: str) -> Callable[[str], str]:
    """A drift that adds `extra` at the end of a document."""
    return lambda text: text + extra


def replace(old: str, new: str) -> Callable[[str], str]:
    """A drift that rewrites the one wording a clause pins."""
    def edit(text: str) -> str:
        assert old in text, f"planted drift: {old!r} is no longer in the document"
        return text.replace(old, new, 1)
    return edit


def drop_lines(prefix: str) -> Callable[[str], str]:
    """A drift that removes every line starting with `prefix`."""
    return lambda text: "\n".join(
        line for line in text.splitlines() if not line.startswith(prefix)) + "\n"


def after_heading(heading: str, extra: str) -> Callable[[str], str]:
    """A drift that adds a paragraph right under a heading line."""
    def edit(text: str) -> str:
        lines = text.splitlines()
        at = next(i for i, line in enumerate(lines) if line.startswith(heading))
        lines[at + 1:at + 1] = ["", extra, ""]
        return "\n".join(lines) + "\n"
    return edit


def within(heading: str, edit: Callable[[str], str]) -> Callable[[str], str]:
    """A drift confined to the section opened by `heading`."""
    def go(text: str) -> str:
        lines = text.splitlines()
        start = next(i for i, line in enumerate(lines) if line.startswith(heading))
        level = _heading_level(heading)
        end = next((i for i in range(start + 1, len(lines))
                    if re.match(rf"#{{1,{level}}} ", lines[i])), len(lines))
        body = edit("\n".join(lines[start:end]))
        return "\n".join([*lines[:start], *body.splitlines(), *lines[end:]]) + "\n"
    return go


@dataclass(frozen=True)
class Clause:
    """One checked statement: its id, its documents, the check and a drift."""

    id: str
    docs: tuple[str, ...]
    check: Callable[[Corpus], list[str]]
    drift: Callable[[Corpus], Corpus] | None = None


def _message(clause: Clause, problems: list[str]) -> str:
    return (f"conformance clause [{clause.id}] ({', '.join(clause.docs)}): "
            + "; ".join(problems))


def assert_clause(clause: Clause, corpus: Corpus) -> None:
    problems = clause.check(corpus)
    assert not problems, _message(clause, problems)


def assert_drift_is_named(clause: Clause, corpus: Corpus) -> None:
    """Planting the clause's drift makes `assert_clause` fail, naming the clause."""
    assert clause.drift is not None, f"clause [{clause.id}] plants no drift"
    drifted = clause.drift(corpus)
    with pytest.raises(AssertionError) as caught:
        assert_clause(clause, drifted)
    assert f"[{clause.id}]" in str(caught.value)


def drift_failures(clauses: list[Clause], corpus: Corpus) -> list[str]:
    """The clauses whose planted drift does NOT fail a test naming them."""
    failed = []
    for clause in clauses:
        try:
            assert_drift_is_named(clause, corpus)
        except (AssertionError, pytest.fail.Exception) as exc:
            failed.append(f"[{clause.id}]: {str(exc).splitlines()[0]}")
    return failed


def ids(clause: Clause) -> str:
    return clause.id
