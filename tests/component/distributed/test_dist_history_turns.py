"""How much one turn of a thread reads for a finite read of a run's history (PRD E.2): one data frame's
worth, whatever is read. The worker's own assignment records are read before every answer, and each holds
its job's payload, so they may be far longer than that."""

from __future__ import annotations

import os
from typing import Any

import pytest

from ralphd.dist.protocol import frames
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol.durable import write_record
from ralphd.dist.worker import history, reading as worker_reading
from tests.component.distributed.test_dist_history_acceptance import OPERATIONS
from tests.component.distributed.test_dist_history_reads import Turns, reading, world, written  # noqa: F401
from tests.component.distributed.test_dist_worker_start import node  # noqa: F401 - a fixture

pytestmark = pytest.mark.component

FRAME = frames.MAX_DATA_BYTES


def assigned(node, size: int, **changed: Any) -> str:
    """The record of assignment a-1, or of one like it, its payload so long that it holds `size` bytes."""
    record = {**node.records.assignment("a-1"), "payload": "", **changed}
    path = node.records._assignment_path(record["assignment"])
    write_record(path, record)
    write_record(path, {**record, "payload": "x" * (size - os.path.getsize(path))})
    assert os.path.getsize(path) == size
    return record["assignment"]


@pytest.mark.parametrize("size", [FRAME, FRAME + 1, 2 * FRAME, 65 * FRAME + 7])
async def test_no_read_of_a_history_takes_more_than_a_frame_s_worth_in_a_turn(world, node, monkeypatch, size) -> None:
    async with reading(world, node) as api_:
        written(node)
        assigned(node, size)
        turns = Turns(monkeypatch)

        for asked in OPERATIONS.values():
            del turns.taken[:]
            status, _, body = await api_.get(asked)
            assert status == 200, (asked, body)
            assert turns.bounded() >= size, asked  # the whole record was read, and seen here
        await api_.freed()


def body_of(node, operation: str, assignments: list[str]) -> worker_reading.Body:
    make = history.operations(str(node.run_root), node.records)[operation]
    arguments: dict[str, Any] = {"run": "run-1", "assignments": assignments, "after": 0, "limit": 100}
    if operation.startswith("artifact"):
        arguments.update(after=None, name="report.txt")
    return make(arguments)


@pytest.mark.parametrize(
    "operation", ["status", "tasks", "documents", "iterations", "cost", "logs", "artifacts", "artifact"]
)
async def test_the_records_of_several_assignments_are_not_read_in_one_turn(node, monkeypatch, operation: str) -> None:
    await node.take_assignments()
    written(node, finished=True)
    names = [assigned(node, FRAME - 1, assignment=f"a-1-{epoch}", epoch=epoch) for epoch in range(1, 4)]
    turns = Turns(monkeypatch)
    body = body_of(node, operation, names)

    said = None
    while said is None:
        with turns.turn():
            said = body.head()
    body.close()

    assert said[0] > 0
    assert turns.bounded() >= 3 * (FRAME - 1)


@pytest.mark.parametrize(
    "operation", ["status", "tasks", "documents", "iterations", "cost", "logs", "artifacts", "artifact"]
)
async def test_a_read_given_up_in_the_middle_of_an_assignment_record_holds_no_file(node, operation: str) -> None:
    await node.take_assignments()
    assigned(node, 3 * FRAME)
    held = set(os.listdir("/proc/self/fd"))
    body = body_of(node, operation, ["a-1"])

    assert body.head() is None
    assert len(os.listdir("/proc/self/fd")) > len(held)
    body.close()

    assert set(os.listdir("/proc/self/fd")) == held
