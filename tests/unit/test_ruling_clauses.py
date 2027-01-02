"""PRD v0.46 R3.1: the one whole clause that `ralphctl amend --clause` names."""

from __future__ import annotations

import pytest

from ralphd.engine.plan_ingestion import (clause_positions, clauses_of,
                                          drop_clause, replace_clause)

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
    assert replace_clause(criteria, clause, "x") is None


@pytest.mark.parametrize("criteria,clause,new,after", [
    (PROSE, "It stops", "It halts.",
     "It reads `a. b` from  disk.\nIt halts! Does it start"),
    (PROSE, "Does it start", "It starts.",
     "It reads `a. b` from  disk.\nIt stops! It starts."),
    (LIST, "It reads the file.", "It reads both. And closes them.\n",
     LIST.replace("It reads\n   the file", "It reads both. And closes them")),
])
def test_only_the_named_clause_changes(criteria, clause, new, after):
    assert replace_clause(criteria, clause, new) == after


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
    ("- It runs.\n- It stops.\n", "It runs", "It stops.\n"),
    ("It runs.", "It runs", ""),
    (PROSE, "It halts", None),
])
def test_a_waived_clause_goes_and_the_others_stay(criteria, clause, after):
    left = drop_clause(criteria, clause)
    assert left == after
    if left is not None:
        kept = [c for c in clauses_of(criteria)
                if c != clause.rstrip(".")]
        assert clauses_of(left) == kept
