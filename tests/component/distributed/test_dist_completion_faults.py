"""Failures while a worker's records are completed from the authority directory (PRD P.6, "How failures
and recoveries are built and judged"): each step of the completion, and each write of it, fails. Nothing rests
on what is not durable, no inventory passes for a completion that was not made, and the next one without a
fault makes it.
"""

from __future__ import annotations

import contextlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from ralphd.testing.distfake import manifests, needs

needs.require_websockets()

from ralphd.dist.protocol.durable import UnreadableRecord
from ralphd.dist.worker.records import ScanFailed
from tests.component.distributed.test_dist_worker_pace import syncs_not_made
from tests.component.distributed.test_refusal import (
    BINDING,
    ID,
    NEW,
    RUN,
    Node,
    _refused,
    assert_abort_answered,
    entry_of,
    give_abort,
    inventory,
    node_of,
    start,
)

pytestmark = pytest.mark.component


@pytest.fixture(autouse=True)
def unsynced(monkeypatch: pytest.MonkeyPatch) -> None:
    syncs_not_made(monkeypatch)


async def owing_completion(tmp_path: Path) -> Node:
    """A new worker over an abort of a record and an acceptance that only the authority directory knows of."""
    node = await node_of(tmp_path)
    await node.records.begin_command("c-1", BINDING)
    await node.records.refuse("abort", RUN, 1, ID, "abort", command="c-1", binding=BINDING)
    node.held(lambda held: held.assign(NEW))
    node.restart()
    return node


def assert_completed(node: Node, hello: Mapping[str, Any]) -> None:
    assert_abort_answered(node, hello)
    assert entry_of(hello, NEW["assignment"])["state"] == "pending"


@pytest.mark.parametrize("names", ["kept", "lost"])
@pytest.mark.parametrize("what", ["record", "log"])
async def test_nothing_rests_on_a_completion_whose_directory_sync_failed_after_its_rename(
    tmp_path, what: str, names: str
) -> None:
    node = await owing_completion(tmp_path)
    place = str(node.tmp_path / "state" / ("assignments" if what == "record" else "commands"))
    renamed = False

    def failing(step: str, path: str) -> bool:
        nonlocal renamed
        renamed = renamed or (step == "rename" and path.startswith(place))
        return renamed and step == "fsync_dir" and path == place

    node.fs.failing = failing

    await start(node)
    for _ in range(2):  # the second use, while the sync still fails
        failed, hello = await inventory(node)
        assert failed is not None and hello["entries"] == []
    assert renamed
    node.fs.live()
    if names == "lost":
        node.fs.power_loss()
        node.restart()
    assert_completed(node, (await inventory(node))[1])
    node.fs.power_loss()
    node.restart()
    assert_completed(node, (await inventory(node))[1])


def fail_at(node: Node, number: int, lasting: bool) -> None:
    """From here on the step numbered `number` fails, and with `lasting` every one after it."""
    del node.fs.tried[:]

    def failing(step: str, path: str) -> bool:
        tried = len(node.fs.tried)
        return tried > number if lasting else tried == number + 1

    node.fs.failing = failing


@pytest.mark.parametrize("lasting", [False, True], ids=["once", "lasting"])
async def test_no_failed_step_of_an_inventory_s_completion_passes_for_a_completion(tmp_path, lasting: bool) -> None:
    """Each step of the completion fails, once or from there on: the inventory fails, or it shows what the
    writes said. No abort is marked ``unfinished``, and the next inventory without a fault shows all."""
    clean = await owing_completion(tmp_path / "clean")
    del clean.fs.tried[:]
    await clean.records.complete_from_authority()
    steps = len(clean.fs.tried)
    failures = 0
    for number in range(steps):
        node = await owing_completion(tmp_path / str(number))
        fail_at(node, number, lasting)

        try:
            failed, hello = await inventory(node)
        except (OSError, UnreadableRecord):  # a1's scan, of a binding or another file that it reads past these
            failed, hello = "raised", None

        if failed is None:
            assert_completed(node, hello)
        failures += failed is not None
        node.fs.live()
        assert node.records.unfinished_commands() == []
        failed, hello = await inventory(node)
        assert failed is None
        assert_completed(node, hello)
    assert failures > steps // 4


@pytest.mark.parametrize("step", ["create_temp", "write", "fsync", "rename", "fsync_dir"])
@pytest.mark.parametrize("what", ["record", "log"])
async def test_a_completion_whose_write_fails_fails_the_inventory_and_is_made_later(
    tmp_path, what: str, step: str
) -> None:
    node = await node_of(tmp_path)
    await node.records.begin_command("c-1", BINDING)
    await node.records.refuse("abort", RUN, 1, ID, "abort", command="c-1", binding=BINDING)
    node.held(lambda held: held.assign(NEW))
    node.restart()
    place = str(node.tmp_path / "state" / ("assignments" if what == "record" else "commands"))
    node.fs.failing = lambda tried, path: tried == step and path.startswith(place)

    await start(node)
    failed, hello = await inventory(node)

    assert failed is not None and hello["entries"] == []
    node.fs.live()
    assert node.records.unfinished_commands() == []
    failed, hello = await inventory(node)
    assert failed is None
    assert_abort_answered(node, hello)
    assert entry_of(hello, NEW["assignment"])["state"] == "pending"
    node.fs.power_loss()
    node.restart()
    assert_abort_answered(node, (await inventory(node))[1])


@pytest.mark.parametrize("lasting", [False, True], ids=["once", "lasting"])
async def test_no_failed_step_of_an_abort_loses_its_answer_once_its_stop_ended_the_record(
    tmp_path, lasting: bool
) -> None:
    """Each step of taking an abort fails, and the launcher's `cancelled` ends the record before the next
    completion: whatever was left unwritten, the stored refusal is answered by the next inventory."""
    taken = []
    for number in range(400):
        node = await node_of(tmp_path / str(number))
        fail_at(node, number, lasting)
        with contextlib.suppress(OSError, UnreadableRecord, ScanFailed):
            await give_abort(node)
        reached = len(node.fs.tried) > number
        node.fs.live()
        if not reached:
            break
        taken.append(_refused("abort")(node))
        if not taken[-1]:
            continue  # not received: the command is given again
        cancelled = manifests.completion(1, outcome="aborted", evidence="cancelled", final=0)
        await node.records.never_start(ID, cancelled)
        node.restart()
        await start(node)
        reason, hello = await inventory(node)
        assert reason is None
        assert entry_of(hello, ID)["state"] == "never_started"
        assert_abort_answered(node, hello)
    else:
        pytest.fail("the abort never ran to its end")

    assert True in taken and False in taken
