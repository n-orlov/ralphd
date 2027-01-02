"""Where a fenced copy's stop time comes from (PRD P.5.9, P.7.3).

The worker takes it from its authority directory. While it cannot have it from there, the stop that is owed
is sent all the same, without a time: the engine gets ``SIGTERM``, and no other value stands in. The
launcher keeps the first stop time that it records. The launcher, worker and engine are those of
test_dist_launcher_stops.py: a fake clock, and a real child that ignores ``SIGTERM``.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from collections.abc import Callable
from pathlib import Path

import pytest

from ralphd.dist.protocol import authority_dir
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.faults import FaultingFilesystem
from tests.component.distributed.test_dist_launcher_stops import (  # noqa: F401 - fixtures
    OWN,
    Machine,
    advance,
    children,
    did,
    effects,
    gone,
    kills,
    node,
    order,
    running,
    signals,
    terms,
)
from tests.event_wait import wait_for_event_async

pytestmark = pytest.mark.component

STOP_TIME = 45  # neither the default nor shorter than it
LONG = 20 * STOP_TIME  # long after any time that might be guessed
NAMED = {"run": "run-1", "assignment": "a-1"}


async def owed(node, children, state: Path) -> Machine:
    """A worker whose assignment came with `STOP_TIME`, and a fenced stop of it that is not told yet."""
    machine = Machine(node, children, state, STOP_TIME)
    await machine.welcome()
    await machine.arrives("assignment")
    await machine.records.refuse("stop", "run-1", 1, "a-1", "copy")
    return machine


def hidden(machine: Machine, how: str) -> Callable[[], None]:
    """Keep the stored stop time from the worker, in the way `how`; what gives it back."""
    authority = machine.records.authority
    path = authority.path_of(authority_dir.ASSIGNMENT, NAMED)
    if how in ("missing", "damaged"):
        stored = Path(path).read_bytes()
        if how == "missing":
            os.unlink(path)
        else:
            Path(path).write_bytes(b"{")
        return lambda: Path(path).write_bytes(stored)
    failing = {
        "opening": ("open_read", path),
        "file-sync": ("fsync", path),
        "directory-sync": ("fsync_dir", os.path.dirname(path)),
        "lock": None,
    }[how]
    filesystem = FaultingFilesystem()
    filesystem.failing = lambda step, where: step == "lock_file" if failing is None else (step, where) == failing
    authority.fs = filesystem

    def heal() -> None:
        filesystem.failing = lambda step, where: False

    return heal


def still_running(children, signals) -> None:
    assert kills(signals) == 0 and children.processes[-1].poll() is None


def killed_after(node, machine: Machine, children, signals, seconds: float) -> None:
    advance(node, machine.launcher, seconds - 0.5)
    still_running(children, signals)
    advance(node, machine.launcher, 0.5)
    assert kills(signals) == 1 and gone(children) == -signal.SIGKILL


HOW = ["opening", "file-sync", "directory-sync", "lock", "missing", "damaged"]


@pytest.mark.parametrize("restarted", ["worker", "both"])
@pytest.mark.parametrize("how", ["opening", "missing"])
async def test_an_unreadable_stop_time_moves_no_running_kill(
    node, children, signals, tmp_path, how: str, restarted: str
) -> None:
    machine = await owed(node, children, tmp_path / "state")
    assert await machine.launches.send_stops()
    assert terms(signals) == 1 and effects(node)[OWN]["stop_timeout_seconds"] == STOP_TIME
    advance(node, machine.launcher, 10)
    machine.restart_worker()
    hidden(machine, how)
    left = STOP_TIME - 10
    if restarted == "both":
        machine.launcher = node.open()  # it counts anew from its start, by the time it recorded
        left = STOP_TIME

    assert await machine.launches.send_stops()

    assert effects(node)[OWN]["stop_timeout_seconds"] == STOP_TIME
    killed_after(node, machine, children, signals, left)


@pytest.mark.parametrize("restarted", ["neither", "launcher"])
@pytest.mark.parametrize("how", HOW)
async def test_a_stop_without_its_time_ends_nothing_by_a_guess_and_escalates_once_it_has_it(
    node, children, signals, tmp_path, how: str, restarted: str
) -> None:
    machine = await owed(node, children, tmp_path / "state")
    if how != "lock":
        machine.restart_worker()  # nothing of it is in memory
    heal = hidden(machine, how)

    assert await machine.launches.send_stops()

    assert terms(signals) == 1 and effects(node)[OWN]["effect"] == "signalled"
    assert "stop_timeout_seconds" not in effects(node)[OWN]
    if restarted == "launcher":
        machine.launcher = node.open()
        assert terms(signals) == 2  # the unfinished stop goes on
    advance(node, machine.launcher, LONG)
    still_running(children, signals)

    heal()
    assert await machine.launches.send_stops()

    assert effects(node)[OWN]["stop_timeout_seconds"] == STOP_TIME
    killed_after(node, machine, children, signals, STOP_TIME)


async def test_the_worker_s_own_next_look_brings_the_stop_time(node, children, signals, tmp_path) -> None:
    machine = await owed(node, children, tmp_path / "state")
    machine.restart_worker()
    heal = hidden(machine, "opening")
    looking = asyncio.create_task(machine.launches.run())
    try:
        await wait_for_event_async(
            lambda: effects(node).get(OWN, {}).get("effect") == "signalled" or None, what="the stop"
        )
        assert "stop_timeout_seconds" not in effects(node)[OWN]
        heal()

        machine.launches.clock.advance(machine.launches.look_again)

        await wait_for_event_async(
            lambda: effects(node)[OWN].get("stop_timeout_seconds") == STOP_TIME or None, what="its time"
        )
    finally:
        looking.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await looking
    killed_after(node, machine, children, signals, STOP_TIME)


async def test_an_abort_fenced_while_the_time_is_unreadable_is_killed_once_it_is_read(
    node, children, signals, tmp_path
) -> None:
    machine = Machine(node, children, tmp_path / "state", STOP_TIME)
    await machine.welcome()
    await machine.arrives("assignment")
    binding = {**manifests.refusal("abort")["binding"], "run": "run-1", "epoch": 1, "assignment": "a-1"}
    await machine.records.refuse("abort", "run-1", 1, "a-1", "abort", command="c-1", binding=binding)
    assert await machine.launches.send_stops()
    heal = hidden(machine, "opening")
    await machine.records.refuse("verdict", "run-1", 1, "a-1", "node_lost")

    assert await machine.launches.send_stops()
    advance(node, machine.launcher, LONG)

    still_running(children, signals)
    assert "stop_timeout_seconds" not in effects(node)["c-1"]
    heal()
    assert await machine.launches.send_stops()
    killed_after(node, machine, children, signals, STOP_TIME)


@pytest.mark.parametrize("restart", [False, True], ids=["same", "restarted"])
@pytest.mark.parametrize("command", [OWN, "c-2"], ids=["the-same-id", "another-id"])
@pytest.mark.parametrize("other", [30, 2 * STOP_TIME], ids=["shorter", "longer"])
def test_the_first_recorded_stop_time_is_the_one_that_is_kept(
    node, children, signals, other: int, command: str, restart: bool
) -> None:
    launcher, _ = running(node, children, "stubborn")
    order(launcher, OWN, seconds=STOP_TIME)
    advance(node, launcher, 10)

    did(order(launcher, command, seconds=other))

    assert {one["stop_timeout_seconds"] for one in effects(node).values()} == {STOP_TIME}
    left = STOP_TIME - 10
    if restart:
        launcher = node.open()
        left = STOP_TIME
    advance(node, launcher, left - 0.5)
    still_running(children, signals)
    advance(node, launcher, 0.5)
    assert kills(signals) == 1 and gone(children) == -signal.SIGKILL
