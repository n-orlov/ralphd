"""The command kinds beyond `note` and `release`, on the path of `local` (PRD D.6, B.1).

The policy and the two interfaces are judged with the admin socket's verb and the API's route over one
catalogue. The delivery runs the real controller, ledger, link and worker against the fake engine, over
the frame fault proxy on the fake clock: the `Rig` of ``test_dist_events_faults``.
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import commands, policy
from ralphd.dist.protocol import codec, command_records, frames
from ralphd.testing.distfake.engine import read_oracle
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixture
from tests.component.distributed.test_dist_api_gate import refusal, token, world  # noqa: F401 - fixture
from tests.component.distributed.test_dist_api_writes import (
    RUNS,
    in_the_loop,
    listening,
    post,
    socket_says,
)
from tests.component.distributed.test_dist_closed_socket import running, state
from tests.component.distributed.test_dist_commands import (
    BOUND,
    answered,
    pending,
    reconnect,
    refused,
    rig,  # noqa: F401 - fixture
)
from tests.component.distributed.test_dist_events_faults import Rig, commandable, lose, restore

pytestmark = pytest.mark.component

FIVE = command_records.FURTHER_KINDS
ARGUMENTS = {"text": "x"}
LOCAL = {"id": "local", "name": "local"}
BINDINGS = "SELECT command_id, kind, arguments, principal FROM command_bindings ORDER BY rowid"


def applied(rig: Rig) -> list[tuple]:
    """Every command the engine of `run-1` applied: its id, kind, arguments and author."""
    return [
        (one["command"], one["kind"], one.get("arguments"), one.get("principal"))
        for one in read_oracle(rig.run_root / "run-1")
        if one["record"] == "command"
    ]


def recorded(command: str, kind: str) -> tuple:
    return (command, kind, '{"text":"x"}', LOCAL)


def test_the_five_are_the_operator_s_and_no_viewer_s() -> None:
    assert FIVE == ("steer", "budget", "answer", "rule", "amend")
    assert set(FIVE) <= set(policy.KINDS) and not set(FIVE) & policy.UNOFFERED
    assert set(FIVE) <= policy.grants("operator")
    assert not set(FIVE) & policy.grants("viewer")


@pytest.mark.parametrize("kind", FIVE)
async def test_local_is_accepted_over_the_socket_and_over_the_api(world, monkeypatch, kind: str) -> None:  # noqa: F811
    in_the_loop(world)
    link = running(world)
    world.controller.auth = "none"

    async def none_yet(controller, ledger, command, principal):
        return ledger.read(lambda view: commands._answer(view, command))

    monkeypatch.setattr(commands, "answered", none_yet)
    while not link.outbox.empty():
        link.outbox.get_nowait()

    line = {"run": "run-1", "kind": kind, "arguments": ARGUMENTS}
    assert await socket_says(world, "command", "c-socket", line) == pending("c-socket")
    async with listening(world) as port:
        by_api = await post(port, f"{RUNS}/run-1/commands/{kind}", {"arguments": ARGUMENTS}, ident="c-api")

    assert by_api == (202, {"id": "c-api", "state": "pending"})
    assert world.rows(BINDINGS) == [("c-socket", kind, '{"text":"x"}', "local"), ("c-api", kind, '{"text":"x"}', "local")]
    sent = [codec.decode(link.outbox.get_nowait()) for _ in range(link.outbox.qsize())]
    assert [(one["type"], one["command"], one["kind"], one["principal"]) for one in sent] == [
        ("command", "c-socket", kind, LOCAL), ("command", "c-api", kind, LOCAL),
    ]


@pytest.mark.parametrize("kind", FIVE)
async def test_a_token_s_role_decides_each_on_both_interfaces(world, monkeypatch, kind: str) -> None:  # noqa: F811
    in_the_loop(world)
    link = running(world)
    operator, viewer = token(world, "operator"), token(world, "viewer")
    while not link.outbox.empty():
        link.outbox.get_nowait()
    before = state(world)
    line = {"run": "run-1", "kind": kind, "arguments": ARGUMENTS}
    path = f"{RUNS}/run-1/commands/{kind}"

    async def none_yet(controller, ledger, command, principal):
        return ledger.read(lambda view: commands._answer(view, command))

    monkeypatch.setattr(commands, "answered", none_yet)

    async def by_socket(presented: str) -> dict:
        return await world.admin.handle(
            codec.canonical_dumps({"verb": "command", "id": "c-1", "token": presented, "args": line})
        )

    async with listening(world) as port:
        assert await by_socket(viewer) == refused("not_allowed", 403)
        said = await post(port, path, {"arguments": ARGUMENTS}, bearer=viewer, ident="c-1")
        assert said == refusal("not_allowed", 403)
        assert state(world) == before and link.outbox.empty()

        assert await by_socket(operator) == pending("c-1")
        said = await post(port, path, {"arguments": ARGUMENTS}, bearer=operator, ident="c-1")
        assert said == (202, {"id": "c-1", "state": "pending"})

    assert world.rows(BINDINGS) == [("c-1", kind, '{"text":"x"}', operator.split("_")[3])]
    rows = world.rows("SELECT interface, action, outcome, reason FROM audit_log ORDER BY number DESC LIMIT 4")
    assert rows == [
        ("api", kind, "replayed", None), ("socket", kind, "accepted", None),
        ("api", kind, "refused", "not_allowed"), ("socket", kind, "refused", "not_allowed"),
    ]


@pytest.mark.parametrize("kind", FIVE)
async def test_the_engine_takes_each_once_and_records_its_id_arguments_and_author(rig, kind: str) -> None:  # noqa: F811
    await commandable(rig)

    first = await rig.ask(kind=kind, arguments=ARGUMENTS)
    await rig.serve()
    assert await first == answered(result=None)
    again = await rig.ask(kind=kind, arguments=ARGUMENTS)
    assert await again == answered(result=None)
    await rig.settle()

    assert applied(rig) == [recorded("c-1", kind)]
    assert [(row[0], row[3], row[4]) for row in rig.rows(BOUND)] == [("c-1", kind, '{"text":"x"}')]
    logged = rig.records.command("c-1")
    assert logged["state"] == "done"
    assert {name: logged["binding"][name] for name in ("kind", "arguments", "principal")} == {
        "kind": kind, "arguments": '{"text":"x"}', "principal": LOCAL,
    }
    assert len(rig.frames_sent(frames.CONTROLLER, "command")) == 1 and rig.holds() == [] and rig.broken == []


@pytest.mark.parametrize("lost", ["command-frame", "result-frame"])
async def test_a_steer_through_a_disconnect_is_recorded_once_with_its_author(rig, lost: str) -> None:  # noqa: F811
    await commandable(rig)
    if lost == "command-frame":
        lose(rig, "command", sender=frames.CONTROLLER)
    else:
        lose(rig, "result", sender=frames.WORKER)
    first = await rig.ask(kind="steer", arguments=ARGUMENTS)
    await rig.serve()
    assert applied(rig) == ([] if lost == "command-frame" else [recorded("c-1", "steer")])
    rig.proxy.set_mode("cut")
    restore(rig)
    retry = await rig.ask(kind="steer", arguments=ARGUMENTS)  # the node is offline: the bound id waits

    await reconnect(rig)
    await rig.serve()

    assert [await first, await retry] == [answered(result=None)] * 2
    await rig.settle()
    assert applied(rig) == [recorded("c-1", "steer")] and rig.holds() == [] and rig.broken == []


async def test_an_engine_started_before_the_five_were_offered_takes_each(rig, monkeypatch) -> None:  # noqa: F811
    with monkeypatch.context() as before:
        before.setattr(policy, "KINDS", command_records.A1_KINDS)  # the controller's list until now
        await commandable(rig)
        engine = rig.engines["run-1"]
        for kind in FIVE:
            early = await rig.ask(f"early-{kind}", kind=kind, arguments=ARGUMENTS)
            assert await early == refused("unknown_command_kind", 400)

    for kind in FIVE:  # the same engine, neither restarted nor told anything
        asked = await rig.ask(f"c-{kind}", kind=kind, arguments=ARGUMENTS)
        await rig.serve()
        assert await asked == answered(f"c-{kind}", result=None), kind
    await rig.settle()

    assert rig.engines["run-1"] is engine
    assert applied(rig) == [recorded(f"c-{kind}", kind) for kind in FIVE]
    assert rig.holds() == [] and rig.broken == []
