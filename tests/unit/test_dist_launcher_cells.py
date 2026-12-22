"""The (cell, barrier) pairs the launcher's process tests run are those of P.5's table (PRD E.2).

The table is read from docs/distributed.md: a row per state, a column per request. A cell's path is
what brings an assignment to its state and then what the cell itself writes (each ``→ `state` `` in
it), and each durable step on the path is a barrier the launcher is killed at.
"""

from __future__ import annotations

import re
from pathlib import Path

from tests.component.distributed import test_dist_launcher_processes as processes

DOC = Path(__file__).resolve().parents[2] / "docs" / "distributed.md"
HEADER = "| State | `start` | `cancel` or `stop` |"
STATES = ("none", "starting", "live", "exited", "cancelled", "refused", "ambiguous")

# what a cell that writes this state passes
SPAWN = ("starting", "spawned")
NEVER_STARTED = ("unconfirmed", "decided")  # after each of the two writes of the decision
WRITES = {"starting": SPAWN, "refused": NEVER_STARTED, "cancelled": NEVER_STARTED, "ambiguous": ()}

# what an assignment passed to be at a state
TO_STATE = {
    "none": (),
    "starting": SPAWN,
    "live": (*SPAWN, "live"),
    "exited": (*SPAWN, "live", "exit_record", "exited"),
    "cancelled": NEVER_STARTED,
    "refused": NEVER_STARTED,
    "ambiguous": SPAWN,  # an engine that ended unidentified
}


def table() -> dict[tuple[str, str], str]:
    """(state, column) -> the cell's text."""
    lines = DOC.read_text(encoding="utf-8").split(HEADER + "\n")
    assert len(lines) == 2, "one launcher table"
    cells = {}
    for line in lines[1].splitlines()[1:]:
        if not line.startswith("|"):
            break
        state, start, end = (part.strip() for part in line.strip("|").split("|"))
        cells[state.strip("`"), "start"] = start
        cells[state.strip("`"), "end"] = end
    return cells


def test_the_table_has_every_state_and_both_columns() -> None:
    assert sorted(table()) == sorted((state, column) for state in STATES for column in ("start", "end"))


def test_the_modules_pairs_are_every_cell_with_every_barrier_its_path_reaches() -> None:
    expected = set()
    for (state, column), text in table().items():
        written = [barrier for name in re.findall(r"→ `(\w+)`", text) for barrier in WRITES[name]]
        expected |= {(state, column, barrier) for barrier in (*TO_STATE[state], *written)}

    assert set(processes.PAIRS) == expected
    assert len(processes.PAIRS) == len(expected)  # none twice
    assert {barrier for *_, barrier in expected} == set(processes.BARRIERS)


def test_every_listed_pair_is_run_for_each_request_of_its_column() -> None:
    marks = processes.test_the_launcher_killed_at_a_barrier_of_a_cells_path.pytestmark
    [rows] = [mark.args[1] for mark in marks if mark.name == "parametrize"]
    run = [tuple(row.values) for row in rows]

    assert sorted(run) == sorted(
        (state, column, barrier, verb)
        for state, column, barrier in processes.PAIRS
        for verb in (("start",) if column == "start" else ("cancel", "stop"))
    )
