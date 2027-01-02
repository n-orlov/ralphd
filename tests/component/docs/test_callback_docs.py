"""PRD G.4: the callback tables of `docs/cli.md` are the code's own.

Two tables are compared, each in both directions, so that a row dropped or
renamed in the document or in the code fails:

- the wake-ups under "Run callbacks", with the reasons of a park below them.
  The document is held against what the code does: a record with the line that
  a row describes is read with `callbacks_reader.read_run`, and has to give the
  row's type and reason. The code is held against the document by the rows in
  its source: the cases of `_wakeup_of`, the event of `_ending_of` and the
  lists both use;
- the forms under "`ralphctl on-event`" (the options and verbs of PRD C.1)
  against the parser and the verbs `cmd_on_event` dispatches.
"""

from __future__ import annotations

import argparse
import ast
import inspect
import json
import re
import sys
import tempfile
import types
from datetime import UTC, datetime
from itertools import zip_longest
from pathlib import Path
from typing import NamedTuple

import pytest

from ralphd.cli import callbacks_reader, main
from ralphd.cli.callbacks_store import Run
from ralphd.engine import waiting
from tests.doc_corpus import REPO_ROOT

DOC = (REPO_ROOT / "docs" / "cli.md").read_text()
WAKEUPS = "## Run callbacks: what wakes one and what it receives"
FORMS = "### `ralphctl on-event "
CODE = re.compile(r"`([^`]*)`")
SOURCE = re.compile(r'`([\w.]+)`(?: with `(\w+): "(\w+)"`)?(?:, by `(\w+)` \((.*)\))?')
NO_TIMEOUT = "Not when `timeoutAtPark` is true"
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
TS = "2026-01-02T03:03:20Z"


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

class Row(NamedTuple):
    """What one line of a record gives: a row of the table has one of these for
    each of its reasons. `event` is None for an ending that no line tells, and
    `value` is what the reason comes from, None when nothing does."""

    type: str
    event: str | None
    value: str | None
    reason: str | None


def park_reasons(doc: str) -> list[tuple[dict[str, str], str]]:
    """The fields of each park the document names, the last one being where the
    reason comes from, and the reason."""
    text = " ".join(section(doc, WAKEUPS).split())
    found = re.search(
        r"\*\*The reason of a park:\*\* for kind `(\w+)`, its `(\w+)`:(.*?)\. "
        r"For the other kinds:(.*?), and for `(\w+)` its `(\w+)`:(.*?)\.", text)
    assert found, "docs/cli.md no longer says what the reason of a park is"
    kind, field, findings, others, dead_end, end_field, dead_ends = found.groups()
    return [({**fixed, name: value}, reason or value)
            for fixed, name, part in (({"kind": kind}, field, findings),
                                      ({}, "kind", others),
                                      ({"kind": dead_end}, end_field, dead_ends))
            for value, reason in re.findall(r"`(\w+)`(?: as `(\w+)`)?", part)]


def doc_rows(doc: str) -> list[tuple[Row, dict[str, str], dict[str, str], str]]:
    """Each row with the fields of its line, those of them that are a condition
    of the row, and the row's last cell."""
    rows = []
    for kind, reason, source, when in table(section(doc, WAKEUPS), "| `type` |"):
        type_ = CODE.findall(kind)[0]
        reasons = [None] if reason.startswith("none") else CODE.findall(reason)
        if source == "no event":
            rows += [(Row(type_, None, None, reason), {}, {}, when)
                     for reason in reasons]
            continue
        said = SOURCE.fullmatch(source)
        assert said, f"a source this check cannot read: {source}"
        event, name, value, field, values = said.groups()
        condition = {name: value} if name else {}
        if reason == "from the park, below":
            lines = park_reasons(doc)
        elif field:
            lines = [({**condition, field: value}, reason) for value, reason
                     in zip_longest(CODE.findall(values), reasons)]
        else:
            lines = [(condition, reason) for reason in reasons]
        rows += [(Row(type_, event, None if fields == condition
                      else list(fields.values())[-1], reason),
                  fields, condition, when) for fields, reason in lines]
    return rows


def woken(row: Row, fields: dict) -> list[tuple]:
    """What the code makes of a record with the line of `row`: the types and
    reasons of the wake-ups."""
    launch = {"id": "launch-1", "offset": 0}
    event = {"id": 1, "ts": TS, "type": row.event, **fields}
    if row.event is None:
        launch["ending"] = {"reason": row.reason, "time": TS}
        event["type"] = "run.started"
    with tempfile.TemporaryDirectory() as state_dir:
        directory = Path(state_dir) / "runs" / "my-run"
        directory.mkdir(parents=True)
        (directory / "events.jsonl").write_text(json.dumps(event) + "\n")
        reading = callbacks_reader.read_run(
            Run.at(state_dir, "my-run"), callbacks_reader.Position(),
            launches=[launch], now=NOW)
    return [(wakeup.type, wakeup.reason) for wakeup in reading.events]


def _function(name: str) -> ast.FunctionDef:
    module = ast.parse(inspect.getsource(callbacks_reader))
    return next(node for node in module.body
                if isinstance(node, ast.FunctionDef) and node.name == name)


def _listed_in(tree: ast.AST, holder=None) -> list[tuple[str, str]]:
    """The entries of every table that `tree` looks a value up in with `_listed`."""
    return [entry for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and ast.unparse(node.func) in ("_listed", "listed")
            for entry in getattr(holder or callbacks_reader,
                                 node.args[0].id).items()]


def _reasons(node: ast.expr) -> list[tuple]:
    """`(value, reason)` of all that one `return` of `_wakeup_of` can give, but
    for `other`."""
    match node:
        case ast.Constant(value=reason):
            return [(None, reason)]
        case ast.Call(func=ast.Name(id="_listed")):
            return _listed_in(node)
        case ast.Call(func=ast.Name(id="_park_reason")):
            return _listed_in(
                ast.parse(inspect.getsource(waiting.park_reason)), waiting)
        case ast.Subscript(value=ast.Name(id=name)):
            return list(getattr(callbacks_reader, name).items())
    raise AssertionError(f"a reason this check cannot read: {ast.unparse(node)}")


def code_rows() -> list[Row]:
    """The rows in the source of the reader."""
    matched = next(n for n in ast.walk(_function("_wakeup_of"))
                   if isinstance(n, ast.Match))
    rows = []
    for case in matched.cases:
        event = case.pattern.value.value
        returned = [node.value for node in ast.walk(case)
                    if isinstance(node, ast.Return)]
        assert len(returned) == 1, f"one return for {event!r}"
        kind, reason, _task = returned[0].elts
        rows += [Row(kind.value, event, *entry) for entry in _reasons(reason)]
    # the endings of launches: the event types `_ending_of` takes one from, and
    # those that no line tells
    endings = [node.value for compared in ast.walk(_function("_ending_of"))
               if isinstance(compared, ast.Compare)
               and ast.unparse(compared.left) == "event['type']"
               for node in ast.walk(compared.comparators[0])
               if isinstance(node, ast.Constant)]
    assert endings, "this check no longer finds the event of an ending"
    rows += [Row("run_ended", event, reason, reason)
             for event in endings for reason in callbacks_reader._RECORD_ENDINGS]
    rows += [Row("run_ended", None, None, reason) for reason in callbacks_reader.ENDING_REASONS
             if reason not in callbacks_reader._RECORD_ENDINGS]
    return rows


def wakeup_problems(doc: str) -> list[str]:
    stated, coded = doc_rows(doc), code_rows()
    rows = [row for row, *_ in stated]
    problems = [f"only the document has {row}" for row in rows if row not in coded]
    problems += [f"only the code has {row}" for row in coded if row not in rows]
    if len(rows) != len(coded):
        problems.append(f"{len(rows)} reasons stated, {len(coded)} in the code")
    for row, fields, condition, when in stated:
        given = woken(row, fields)
        if given != [(row.type, row.reason)]:
            problems.append(f"the line of {row} gives {given}")
        # and the line that does not meet the row's condition
        problems += [f"{row} is given for another {name}" for name in condition
                     if woken(row, {**fields, name: "another"})]
        timed_out = woken(row, {**fields, "timeoutAtPark": True})
        if bool(timed_out) == (NO_TIMEOUT in when):
            problems.append(f"{row} with `timeoutAtPark` gives {timed_out}")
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
    ("| `state`, by", "| `run.state`, by"),
    ("by `state` (", "by `value` ("),
    ("by `channel` (`review`, `verdictGate`)", "by `channel` (`review`, `gate`)"),
    ("by `budget` (", "by `kind` ("),
    ("`newStatus: \"failed\"`", "`status: \"failed\"`"),
    ("Not when `timeoutAtPark` is true", "Also when `timeoutAtPark` is true"),
    ("`aborted`, `exhausted` |", "`aborted` |"),
    ("`container_died`, `stopped` | no event", "`container_died` | no event"),
    ("`cure_rounds_spent` as `cure_ceiling`", "`cure_rounds_spent` as `ceiling`"),
    ("`deadEndKind`: `unreachable`", "`endKind`: `unreachable`"),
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


@pytest.mark.parametrize("old, new", [
    # a source event renamed
    ('event["type"] == "state"', 'event["type"] == "state.renamed"'),
    ('"input.parked"', '"input.waiting"'),
    ('case "task" ', 'case "task.status" '),
    ('"plan_review.rejected"', '"plan_review.refused"'),
    ('"approach.verdict_recorded"', '"approach.verdict"'),
    ('"phase_gate.rejected"', '"phase_gate.refused"'),
    ('"approach.mid_plan_review_cure"', '"approach.review_cure"'),
    ('"budget.warning"', '"budget.near"'),
    ('"spend.warning"', '"spend.near"'),
    # the field or the value a reason comes from, or a condition
    ('event.get("state")', 'event.get("value")'),
    ('event.get("newStatus") == "failed"', 'event.get("newStatus")'),
    ('event.get("verdict") == "rejected"', 'event.get("verdict")'),
    ('event.get("channel")', 'event.get("judge")'),
    ('event.get("judge")', 'event.get("channel")'),
    ('event.get("budget")', 'event.get("kind")'),
    (' if event.get("timeoutAtPark") is not True', ''),
    ('"verdictGate": ', '"gate": '),
    # a type or a reason
    ('"run_ended"', '"ended"'),
    ('"exhausted")', '"spent")'),
    ('"container_died", "stopped")', '"container_died")'),
    # a row dropped, or added
    ('        case "spend.warning":\n            return "budget_near", "spend", None\n', ''),
    ('        case "spend.warning":',
     ('        case "run.paused":\n            return "input_needed", "secret", None\n'
      '        case "spend.warning":')),
    ('event["type"] == "state"', 'event["type"] in ("state", "run.ended")'),
])
def test_a_changed_row_in_the_code_is_found(monkeypatch, tmp_path, old, new):
    source = Path(callbacks_reader.__file__).read_text()
    assert old in source
    changed = tmp_path / "callbacks_reader_changed.py"
    changed.write_text(source.replace(old, new))
    reader = types.ModuleType(f"ralphd.cli.{changed.stem}")
    reader.__file__ = str(changed)
    monkeypatch.setitem(sys.modules, reader.__name__, reader)
    # under its path, coverage would list the module as a file of ralphd, and the
    # combined report fails on a file that is gone by then
    exec(compile(source.replace(old, new), "<changed reader>", "exec"), vars(reader))
    monkeypatch.setattr(sys.modules[__name__], "callbacks_reader", reader)
    assert wakeup_problems(DOC)


@pytest.mark.parametrize("old, new", [
    ('question.get("trigger")', 'question.get("cause")'),
    ('question.get("deadEndKind")', 'question.get("endKind")'),
])
def test_a_changed_reason_of_a_park_in_the_code_is_found(monkeypatch, old, new):
    source = inspect.getsource(waiting.park_reason)
    assert old in source
    changed = dict(vars(waiting))
    exec(source.replace(old, new), changed)
    monkeypatch.setattr(callbacks_reader, "_park_reason", changed["park_reason"])
    assert wakeup_problems(DOC)


@pytest.mark.parametrize("holder, name, value", [
    (callbacks_reader, "_BUDGETS", {"iterations": "iterations"}),
    (callbacks_reader, "_VERDICT_CHANNELS",
     {"review": "review", "verdictGate": "peer_gate"}),
    (waiting, "FINDINGS_PARKS", {}),
    (callbacks_reader, "ENDING_REASONS",
     ("succeeded", "failed", "aborted", "exhausted", "stopped")),
], ids=["_BUDGETS", "_VERDICT_CHANNELS", "FINDINGS_PARKS", "ENDING_REASONS"])
def test_a_changed_list_in_the_code_is_found(monkeypatch, holder, name, value):
    monkeypatch.setattr(holder, name, value)
    assert wakeup_problems(DOC)


@pytest.mark.parametrize("verbs", [["install"], ["install", "remove"]])
def test_a_changed_verb_in_the_code_is_found(monkeypatch, verbs):
    monkeypatch.setattr(main, "_ON_EVENT_VERBS", dict.fromkeys(verbs))
    assert form_problems(DOC)
