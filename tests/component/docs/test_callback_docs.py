"""PRD G.4: the callback tables of `docs/cli.md` are the code's own.

Two tables are compared, each in both directions, so that a row dropped or
renamed in the document or in the code fails:

- the wake-ups under "Run callbacks", with the reasons of a park below them,
  against the table in `callbacks_reader` (read from the source of
  `_wakeup_of`, which is that table) and its lists of endings;
- the forms under "`ralphctl on-event`" (the options and verbs of PRD C.1)
  against the parser and the verbs `cmd_on_event` dispatches.
"""

from __future__ import annotations

import argparse
import ast
import inspect
import re

import pytest

from ralphd.cli import callbacks_reader, main
from tests.doc_corpus import REPO_ROOT

DOC = (REPO_ROOT / "docs" / "cli.md").read_text()
WAKEUPS = "## Run callbacks: what wakes one and what it receives"
FORMS = "### `ralphctl on-event "
CODE = re.compile(r"`([^`]*)`")


def section(doc: str, heading: str) -> str:
    start = doc.index(f"\n{heading}")
    end = re.search(r"\n##+ ", doc[start + 3:])
    return doc[start:start + 3 + end.start()]


def table(text: str, header: str) -> list[list[str]]:
    """The cells of the rows of the first table that starts with `header`."""
    lines = text[text.index(f"\n{header}"):].split("\n")[3:]
    rows = []
    for line in lines:
        if not line.startswith("|"):
            break
        rows.append([cell.strip() for cell in re.split(r"(?<!\\)\|", line)[1:-1]])
    return rows


# -- the wake-ups -------------------------------------------------------------

def park_reasons(doc: str) -> list[dict[str, str]]:
    """The reason of a park as the document maps it: by findings trigger, by
    the other kinds and by dead-end kind."""
    text = " ".join(section(doc, WAKEUPS).split())
    found = re.search(
        r"\*\*The reason of a park:\*\*.*?`trigger`:(.*?)\. For the other kinds:"
        r"(.*?), and for `dead_end` its `deadEndKind`:(.*?)\.", text)
    assert found, "docs/cli.md no longer says what the reason of a park is"
    return [{source: reason or source for source, reason in
             re.findall(r"`(\w+)`(?: as `(\w+)`)?", part)}
            for part in found.groups()]


def code_park_reasons() -> list[dict[str, str]]:
    return [callbacks_reader._FINDINGS_PARKS, callbacks_reader._OTHER_PARKS,
            callbacks_reader._DEAD_END_PARKS]


def doc_wakeups(doc: str) -> list[tuple[str | None, str, frozenset]]:
    """`(source event, type, reasons)` of every row."""
    rows = []
    for kind, reason, source, _when in table(section(doc, WAKEUPS), "| `type` |"):
        if reason.startswith("none"):
            reasons = {None}
        elif reason == "from the park, below":
            reasons = {value for part in park_reasons(doc) for value in part.values()}
        else:
            reasons = set(CODE.findall(reason))
        event = None if source == "no event" else CODE.findall(source)[0]
        rows.append((event, CODE.findall(kind)[0], frozenset(reasons)))
    return rows


def _tables_of(function: str) -> set[str]:
    """The reasons of every table `function` looks a value up in."""
    tree = ast.parse(inspect.getsource(getattr(callbacks_reader, function)))
    return {value for node in ast.walk(tree)
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "_listed"
            for value in getattr(callbacks_reader, node.args[0].id).values()}


def _reasons(node: ast.expr) -> set:
    """The reasons one `return` of `_wakeup_of` can give."""
    match node:
        case ast.Constant(value=value):
            return {value}
        case ast.Call(func=ast.Name(id="_listed"), args=[ast.Name(id=name), _]):
            return set(getattr(callbacks_reader, name).values())
        case ast.Call(func=ast.Name(id="_park_reason")):
            return _tables_of("_park_reason")
        case ast.Subscript(value=ast.Name(id=name)):
            return set(getattr(callbacks_reader, name).values())
    raise AssertionError(f"a reason this check cannot read: {ast.unparse(node)}")


def code_wakeups() -> list[tuple[str | None, str, frozenset]]:
    tree = ast.parse(inspect.getsource(callbacks_reader._wakeup_of))
    matched = next(n for n in ast.walk(tree) if isinstance(n, ast.Match))
    rows = []
    for case in matched.cases:
        event = case.pattern.value.value
        returned = [node.value for node in ast.walk(case)
                    if isinstance(node, ast.Return)]
        assert len(returned) == 1, f"one return for {event!r}"
        kind, reason, _task = returned[0].elts
        rows.append((event, kind.value, frozenset(_reasons(reason))))
    # the endings of launches, from a `state` line or without one
    recorded = frozenset(callbacks_reader._RECORD_ENDINGS)
    rows.append(("state", "run_ended", recorded))
    rows.append((None, "run_ended",
                 frozenset(callbacks_reader.ENDING_REASONS) - recorded))
    return rows


def wakeup_problems(doc: str) -> list[str]:
    stated, coded = doc_wakeups(doc), code_wakeups()
    problems = [f"only the document has the row {row}"
                for row in stated if row not in coded]
    problems += [f"only the code has the row {row}"
                 for row in coded if row not in stated]
    if len(stated) != len(coded):
        problems.append(f"{len(stated)} rows stated, {len(coded)} in the code")
    for said, held in zip(park_reasons(doc), code_park_reasons(), strict=True):
        if said != held:
            problems.append(f"the reasons of a park: stated {said}, code {held}")
    return problems


# -- the forms of the command -------------------------------------------------

def doc_forms(doc: str) -> list[str]:
    """Each documented form as `<command> <option or verb>`, listing as
    `on-event`."""
    forms = []
    for cell, _effect in table(section(doc, FORMS), "| form |"):
        for span in CODE.findall(cell):
            words = span.split()
            if words[0] != "ralphctl":  # a further verb: "install`, `uninstall"
                words = ["ralphctl", "on-event", *words]
            command, rest = words[1], words[2:]
            picked = [word.strip("[]") for word in rest
                      if word.startswith(("--", "[--"))]
            picked = picked or [word for word in rest if re.fullmatch(r"[a-z-]+", word)]
            forms.append(" ".join([command, *picked]))
    return forms


def code_forms() -> list[str]:
    subparsers = next(a for a in main.build_parser()._actions
                      if isinstance(a, argparse._SubParsersAction)).choices
    forms = [f"{name} --on-event" for name, parser in subparsers.items()
             if "--on-event" in parser._option_string_actions]
    on_event = subparsers["on-event"]
    forms += [f"on-event {option}" for option in on_event._option_string_actions
              if option not in ("-h", "--help")]
    if any(a.dest == "run_id" and a.nargs == "?" for a in on_event._actions):
        forms.append("on-event")
    return forms + [f"on-event {verb}" for verb in main._ON_EVENT_VERBS]


def form_problems(doc: str) -> list[str]:
    stated, coded = sorted(doc_forms(doc)), sorted(code_forms())
    if stated == coded:
        return []
    return [f"the forms of the callback commands: stated {stated}, code {coded}"]


# -- the checks ---------------------------------------------------------------

def test_the_wakeups_of_the_document_are_those_of_the_code():
    assert not wakeup_problems(DOC), "\n".join(wakeup_problems(DOC))


def test_the_on_event_forms_of_the_document_are_those_of_the_parser():
    assert not form_problems(DOC), "\n".join(form_problems(DOC))


def _rows(heading: str, header: str) -> list[str]:
    text = section(DOC, heading)
    lines = text[text.index(f"\n{header}"):].split("\n")[3:]
    return lines[:next(i for i, line in enumerate(lines) if not line.startswith("|"))]


def renamed(heading: str, old: str, new: str) -> str:
    """The document with `old` replaced once in that section."""
    text = section(DOC, heading)
    assert old in text
    return DOC.replace(text, text.replace(old, new, 1))


@pytest.mark.parametrize("row", _rows(WAKEUPS, "| `type` |"))
def test_a_dropped_wakeup_row_is_found(row):
    assert wakeup_problems(DOC.replace(f"{row}\n", "", 1))


@pytest.mark.parametrize("row", _rows(FORMS, "| form |"))
def test_a_dropped_form_row_is_found(row):
    assert form_problems(DOC.replace(f"{row}\n", "", 1))


@pytest.mark.parametrize("old, new", [
    ("| `plan_rejected` |", "| `plan_refused` |"),
    ("`peer_plan_review`", "`plan_review`"),
    ("`phase_gate.rejected`, by", "`phase_gate.refused`, by"),
    ("`aborted`, `exhausted` |", "`aborted` |"),
    ("`container_died`, `stopped` | no event", "`container_died` | no event"),
    ("`cure_rounds_spent` as `cure_ceiling`", "`cure_rounds_spent` as `ceiling`"),
    ("`petition_hold`, `verified_unchanged`", "`verified_unchanged`"),
])
def test_a_renamed_wakeup_in_the_document_is_found(old, new):
    assert wakeup_problems(renamed(WAKEUPS, old, new))


@pytest.mark.parametrize("old, new", [
    ("--exec CMD` |", "--run CMD` |"),
    ("--remove [ID]` |", "--delete [ID]` |"),
    ("`uninstall` |", "`remove` |"),
    ("--on-event CMD`](#ralphctl-start)", "--on-end CMD`](#ralphctl-start)"),
])
def test_a_renamed_form_in_the_document_is_found(old, new):
    assert form_problems(renamed(FORMS, old, new))


@pytest.mark.parametrize("name, value", [
    ("_BUDGETS", {"iterations": "iterations"}),
    ("_VERDICT_CHANNELS", {"review": "review", "verdictGate": "peer_gate"}),
    ("_FINDINGS_PARKS", {}),
    ("ENDING_REASONS", ("succeeded", "failed", "aborted", "exhausted", "stopped")),
])
def test_a_changed_list_in_the_code_is_found(monkeypatch, name, value):
    monkeypatch.setattr(callbacks_reader, name, value)
    assert wakeup_problems(DOC)


@pytest.mark.parametrize("verbs", [["install"], ["install", "remove"]])
def test_a_changed_verb_in_the_code_is_found(monkeypatch, verbs):
    monkeypatch.setattr(main, "_ON_EVENT_VERBS", dict.fromkeys(verbs))
    assert form_problems(DOC)
