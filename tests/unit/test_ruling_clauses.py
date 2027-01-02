"""PRD v0.46 R3.1: the one whole clause that `ralphctl amend --clause` names."""

from __future__ import annotations

import itertools

import pytest

from ralphd.engine.plan_ingestion import (clause_positions, clauses_of,
                                          with_clauses)

PROSE = "It reads `a. b` from  disk.\nIt stops! Does it start"
LIST = ("It holds these:\n"
        "1. It reads\n   the file.\n"
        "2. It stops; then it says so.\n"
        "3. It starts\n\n"
        "The rest is as before.")


@pytest.mark.parametrize("criteria,clauses", [
    (PROSE, ["It reads `a. b` from disk", "It stops", "Does it start"]),
    (LIST, ["It reads the file", "It stops; then it says so", "It starts",
            "The rest is as before"]),
    ("Done when (a) it runs, (b) it stops.", ["it runs", "it stops"]),
    ("Done when:\n1. It runs. It stops.", ["It runs. It stops"]),
    ("It prints a table\n- by name", ["It prints a table - by name"]),
    ("", []),
])
def test_every_printed_clause_can_be_named(criteria, clauses):
    assert clauses_of(criteria) == clauses
    for clause in clauses:
        for spelt in (clause, clause + ".", "\n " + clause.replace(" ", "  ")):
            assert len(clause_positions(criteria, spelt)) == 1


@pytest.mark.parametrize("criteria,clause", [
    (PROSE, "It reads"), (PROSE, "it stops"), (PROSE, "It stops! Does it start"),
    (LIST, "It stops"), (LIST, "1. It reads the file"), (LIST, "It holds these:"),
    (PROSE, " . "), ("It runs. It stops. It runs.", "It runs"),
])
def test_no_part_no_other_case_and_nothing_twice(criteria, clause):
    assert len(clause_positions(criteria, clause)) != 1


def _ruled(criteria, clause, new=None):
    [at] = clause_positions(criteria, clause)
    return with_clauses(criteria, {at: new})


@pytest.mark.parametrize("criteria,clause,new,after", [
    (PROSE, "It stops", "It halts.",
     "It reads `a. b` from  disk.\nIt halts! Does it start"),
    (PROSE, "Does it start", "It starts.",
     "It reads `a. b` from  disk.\nIt stops! It starts."),
    (LIST, "It reads the file.", "It reads both. And closes them.\n",
     LIST.replace("It reads\n   the file", "It reads both. And closes them")),
])
def test_only_the_named_clause_changes(criteria, clause, new, after):
    assert _ruled(criteria, clause, new) == after


INLINE = "Done when (a) it runs, (b) it stops, (c) it says so."


@pytest.mark.parametrize("criteria,clause,after", [
    (PROSE, "It stops.", "It reads `a. b` from  disk.\nDoes it start"),
    (PROSE, "It reads `a. b` from disk", "It stops! Does it start"),
    (PROSE, "Does it start", "It reads `a. b` from  disk.\nIt stops!"),
    (LIST, "It reads the file", "It holds these:\n1. It stops; then it says "
                                "so.\n2. It starts\n\nThe rest is as before."),
    (LIST, "It starts", LIST.replace("3. It starts\n\n", "\n")),
    (LIST, "The rest is as before", LIST[:LIST.index("\n\nThe rest")]),
    (INLINE, "it stops", "Done when (a) it runs, (b) it says so."),
    (INLINE, "it says so", "Done when (a) it runs, (b) it stops"),
    ("- It runs.\n- It stops.\n", "It runs", "- It stops.\n"),
    ("Done when (a) it runs, (b) it stops.", "it runs",
     "Done when:\n(a) it stops."),
    ("It is fast. So:\n- it runs", "it runs", "It is fast."),
    ("It is fast. So:\n- it runs", "It is fast", "So:\n- it runs"),
    ("So:\n- it runs\n\nIt is fast.", "it runs", "It is fast."),
    ("It runs.", "It runs", ""),
    ("So:\n- it runs", "it runs", ""),
])
def test_a_waived_clause_goes_and_the_others_stay(criteria, clause, after):
    left = _ruled(criteria, clause)
    assert left == after
    assert clauses_of(left) == [c for c in clauses_of(criteria)
                                if c != clause.rstrip(".")]


@pytest.mark.parametrize("criteria", [PROSE, LIST, INLINE])
def test_the_clauses_go_one_by_one_as_they_go_at_once(criteria):
    """Each keeps its name until it is waived, whatever went before it."""
    clauses = clauses_of(criteria)
    for order in itertools.permutations(range(len(clauses))):
        left = criteria
        for n, at in enumerate(order, 1):
            left = _ruled(left, clauses[at])
            assert clauses_of(left) == [
                c for i, c in enumerate(clauses) if i not in order[:n]]
            assert clauses_of(with_clauses(
                criteria, dict.fromkeys(order[:n]))) == clauses_of(left)
        assert left == ""


def test_edits_at_once_do_not_meet_each_other():
    """The new text looks like a list, and the clause behind it stays one."""
    assert with_clauses("It opens. It stops.", {
        0: "It does: (1) this (2) that", 1: None}) == (
        "It does: (1) this (2) that.")
    assert with_clauses(LIST, {0: "- a\n- b", 2: "It ends.", 3: "Be fast"}) == (
        "It holds these:\n1. - a\n- b.\n2. It stops; then it says so.\n"
        "3. It ends.\n\nBe fast.")
