"""D.3-D.6, B.4: `abort` and `command` of a token's principal.

The principal cases call the layer under the interfaces, the typing of a line or of a route's body and
``Admin.perform``; the others run the two real interfaces. The last one runs real processes, up to the
engine.

The principal cases run the real worker records and command handling against the fake engine, over the
`Rig` of ``test_dist_events_faults``. The waits and the retries run over the real socket and the real
listener of ``test_dist_api_ids``, with a worker that is the frames a test writes. A controller killed
on either side of the commit is in ``test_dist_command_principal_crashes``.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import admin_server, api, audit, commands, credentials
from ralphd.dist.protocol import codec, command_records, engine_records, equality, frames, seam
from ralphd.dist.protocol import line as wire
from ralphd.dist.protocol.durable import Filesystem
from ralphd.testing.distfake import manifests
from ralphd.testing.distfake.engine import read_oracle
from tests.component.distributed import test_dist_api_gate as gate
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixture
from tests.component.distributed.test_dist_api_ids import (
    API,
    PAIR_IDS,
    PAIRS,
    REUSED,
    REVOKED,
    SOCKET,
    Asked,
    Both,
    both,
    checked,  # noqa: F401 - fixture
    id_of,
    line_write,
    refusal,
    replied,
    revoking_during,
    written,
)
from tests.component.distributed.test_dist_api_ids_crashes import Tokened
from tests.component.distributed.test_dist_api_writes import RUNS, post
from tests.component.distributed.test_dist_command_kinds import applied
from tests.component.distributed.test_dist_commands import given, settle_at_the_controller
from tests.component.distributed.test_dist_events_faults import Rig, commandable, turns
from tests.component.distributed.test_dist_loopback import HELD, NODE, RUN, loopback
from tests.component.distributed.test_dist_version2_crashes import _rows, _verdicts
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

FAMILY = ("command", "abort")
INTERFACES = (API, SOCKET)
ID = "r-1"
CLAIM = {"id": "someone-else", "name": "someone-else"}


def action_of(verb: str) -> str:
    return "note" if verb == "command" else verb


def family(verb: str, run: str = "run-1", kind: str = "note", arguments: dict | None = None) -> Asked:
    """A `command` or an `abort` as either interface takes it."""
    args: dict = {"run": run}
    if verb == "command":
        args |= {"kind": kind, "arguments": {} if arguments is None else arguments}
    return line_write(verb, args)


def answer_of(verb: str) -> dict:
    """What `Socketed.answers` makes the worker say."""
    said = ("stopped", None) if verb == "abort" else ("ok", 1)
    return {"ok": True, "id": ID, "state": "answered", "answer": said[0], "result": said[1]}


PENDING = {"ok": True, "id": ID, "state": "pending"}


# ---- (1): the principal, from the request to the engine ---------------------------------------------------


@pytest.fixture
def tokened_rig(tmp_path, monkeypatch):
    monkeypatch.setattr(manifests, "CATALOGUE", "a" * 32)  # a token names it
    seam.reset_hits()
    one = Rig(tmp_path, seed=62)  # no fault is drawn: it only orders the two directions
    yield one
    one.close()


async def an_operator(rig: Rig) -> dict[str, str]:
    """A run that is live, then ``auth: token``: the principal that a new operator token judges as."""
    await commandable(rig)
    rig.controller.auth = "token"
    bearer = gate.token(rig.controlling, "operator")
    return rig.ledger.read(
        lambda view: credentials.judge(view, credentials.from_line(bearer), auth="token", now=rig.clock.time())
    )


def below(interface: str, principal: audit.Principal, action: str, arguments: dict) -> audit.Request:
    """The request that the layer under the interfaces types: a line's, or a route's body."""
    if action == "abort":
        verb, body = "abort", {}
    else:
        verb, body = "command", {"arguments": arguments}
    if interface == SOCKET:
        args = {"run": "run-1", **body, **({"kind": action} if verb == "command" else {})}
        return admin_server.typed(wire.Line(None, ID, verb, args), principal)
    typing = api._abort_asked if verb == "abort" else api._command_asked
    return typing(audit.Request(principal, API, action, "run-1", b"", ID), body)


def performing(rig: Rig, interface: str, request: audit.Request) -> asyncio.Task[dict]:
    admin = rig.controlling.admin
    if interface == API:
        admin = api.Gate(rig.controller, rig.ledger, host="127.0.0.1", names=(), max_body=4096).admin
    return asyncio.create_task(admin.perform(str(request.action), request))


def bound_principals(rig: Rig) -> tuple[list, list]:
    return (
        rig.rows(f"SELECT principal FROM request_bindings WHERE request_id = '{ID}'"),
        rig.rows(f"SELECT principal, principal_name FROM command_bindings WHERE command_id = '{ID}'"),
    )


@pytest.mark.parametrize("kind", ["note", "steer"])
@pytest.mark.parametrize("interface", INTERFACES)
async def test_a_token_s_principal_reaches_the_engine_and_a_claimed_one_does_not(
    tokened_rig: Rig, interface: str, kind: str
) -> None:
    rig = tokened_rig
    principal = await an_operator(rig)
    who = {"id": principal.id, "name": principal.name}
    arguments = {"principal": CLAIM, "text": "x"}

    asked = performing(rig, interface, below(interface, principal, kind, arguments))
    await turns()
    await rig.serve(None)  # the engine does not look yet: the inbox has the entry

    assert bound_principals(rig) == ([(principal.id,)], [(principal.id, principal.name)])
    [frame] = rig.frames_sent(frames.CONTROLLER, "command")
    assert frame["principal"] == who
    assert rig.records.command(ID)["binding"]["principal"] == who
    inbox = engine_records.inbox_dir(rig.run_root / "run-1", 1)
    [entry] = [command_records.read_inbox(f"{inbox}/{name}", Filesystem()) for name in given(rig)]
    assert entry["principal"] == who and not entry["legacy"]

    await rig.serve()

    assert (await asked)["answer"] == "ok"
    [(command, applied_kind, recorded, author)] = applied(rig)
    assert (command, applied_kind, author) == (ID, kind, who)
    assert CLAIM["id"] in recorded  # the claim is content of the arguments, and no author
    assert rig.holds() == [] and rig.broken == []


@pytest.mark.parametrize("interface", INTERFACES)
async def test_a_token_s_principal_reaches_an_abort_s_binding_frame_and_log(tokened_rig: Rig, interface: str) -> None:
    rig = tokened_rig
    principal = await an_operator(rig)
    who = {"id": principal.id, "name": principal.name}

    asked = performing(rig, interface, below(interface, principal, "abort", {}))
    await turns()
    await rig.serve(None)

    assert bound_principals(rig) == ([(principal.id,)], [(principal.id, principal.name)])
    [frame] = rig.frames_sent(frames.CONTROLLER, "command")
    assert (frame["kind"], frame["principal"]) == ("abort", who)
    assert rig.records.command(ID)["binding"]["principal"] == who
    rig.clock.advance(rig.controller.request_timeout)
    await asked


@pytest.mark.parametrize("interface", INTERFACES)
async def test_a_lookup_carries_the_binding_s_principal(tokened_rig: Rig, interface: str) -> None:
    rig = tokened_rig
    principal = await an_operator(rig)
    settle_at_the_controller(rig)  # its assignment's authority has ended: what is sent is a lookup
    asked = performing(rig, interface, below(interface, principal, "note", {}))
    await turns()
    await rig.serve(None)

    [sent] = rig.frames_sent(frames.CONTROLLER, "lookup")
    assert sent["principal"] == {"id": principal.id, "name": principal.name}
    assert rig.frames_sent(frames.CONTROLLER, "command") == []
    if not asked.done():
        rig.clock.advance(rig.controller.request_timeout)
    await asked


@pytest.mark.parametrize("interface", INTERFACES)
@pytest.mark.parametrize("action", ["note", "abort"])
async def test_a_principal_that_is_a_member_of_the_body_is_no_part_of_the_request(
    tokened_rig: Rig, interface: str, action: str
) -> None:
    rig = tokened_rig
    principal = await an_operator(rig)
    verb = "abort" if action == "abort" else "command"
    body = {"principal": CLAIM} | ({} if verb == "abort" else {"arguments": {}})

    with pytest.raises(wire.LineRefused, match="bad_request"):
        if interface == SOCKET:
            args = {"run": "run-1", **body, **({} if verb == "abort" else {"kind": action})}
            admin_server.typed(wire.Line(None, ID, verb, args), principal)
        else:
            typing = api._abort_asked if verb == "abort" else api._command_asked
            typing(audit.Request(principal, API, action, "run-1", b"", ID), body)

    assert bound_principals(rig) == ([], [])


# ---- the two interfaces ---------------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def serving(directory) -> AsyncIterator[Both]:
    """`both`, its waiting requests released before the listener closes."""
    async with both(directory) as one:
        try:
            yield one
        finally:
            one.world.times_out()


async def waiting(one: Both, interface: str, asked: Asked, bearer: str) -> asyncio.StreamReader:
    """One attempt that is bound, or found bound, and now waits for its answer; where its reply comes."""
    before = len(one.world.controller.awaited.get(ID, []))
    reader, writer = await written(one.world.socket, one.port, interface, asked, ID, bearer)
    one.world.clients.append(writer)
    await one.world.waiting(before + 1, ID)
    return reader


def both_bindings(one: Both) -> tuple[list, list]:
    return one.world.bindings(ID)


def family_frames(one: Both) -> list[tuple]:
    """The command and lookup frames queued for node-a since the last look."""
    return [frame for frame in one.world.sent() if frame[0] in ("command", "lookup")]


def ended(one: Both, bearer: str, how: str) -> None:
    """Revoke the token, or let it have expired by now. The clock does not move: it would end the wait."""
    if how == "revoked":
        gate.revoke(one.world, bearer)
    else:
        one.world.write(
            "UPDATE api_tokens SET expires_at = ? WHERE token_id = ?",
            (int(one.world.controller.clock.time()), id_of(bearer)),
        )


def audit_rows(one: Both) -> int:
    return len(one.world.rows("SELECT number FROM audit_log"))


# ---- (2): the wait, and the credential once more when it ends -------------------------------------------


@pytest.mark.parametrize("verb", FAMILY)
async def test_the_api_answers_202_pending_once_the_request_timeout_passed(checked, verb) -> None:
    async with serving(checked) as one:
        controller = one.world.controller
        controller.request_timeout = 3.0
        bearer, asked = one.token("operator"), family(verb)
        reply = asyncio.create_task(post(one.port, asked.path, asked.body, bearer=bearer, ident=ID))
        await one.world.waiting(1, ID)

        controller.clock.advance(2.0)
        one.token("viewer")  # a write commits meanwhile: the wait holds no transition
        await turns()
        assert not reply.done() and len(controller.awaited[ID]) == 1
        controller.clock.advance(1.0)

        assert await reply == (202, {"id": ID, "state": "pending"})


@pytest.mark.parametrize("how", ["revoked", "expired"])
@pytest.mark.parametrize("ends", ["answer", "timeout"])
@pytest.mark.parametrize("attempt", ["original", "replay"])
@pytest.mark.parametrize("interface", INTERFACES)
@pytest.mark.parametrize("verb", FAMILY)
async def test_a_token_ended_during_the_wait_is_401_and_the_binding_stays(
    checked, verb, interface, attempt, ends, how
) -> None:
    async with serving(checked) as one:
        bearer, asked = one.token("operator"), family(verb)
        if attempt == "replay":
            first = await waiting(one, interface, asked, bearer)
            one.world.times_out()
            assert await replied(interface, first) == PENDING
        reader = await waiting(one, interface, asked, bearer)
        binding = both_bindings(one)
        ended(one, bearer, how)
        rows = audit_rows(one)

        if ends == "answer":
            one.world.answers(verb)
        else:
            one.world.times_out()

        assert await replied(interface, reader) == refusal(how, 401)
        assert both_bindings(one) == binding and audit_rows(one) == rows
        answered = one.world.rows(f"SELECT answer IS NOT NULL FROM command_bindings WHERE command_id = '{ID}'")
        assert answered == [(ends == "answer",)]
        assert family_frames(one) == [("command", ID)]  # what was bound is carried out


@pytest.mark.parametrize("how", ["revoked", "expired"])
@pytest.mark.parametrize("interface", INTERFACES)
@pytest.mark.parametrize("verb", FAMILY)
async def test_a_token_ended_before_a_recorded_answer_is_read_is_401(
    checked, monkeypatch, verb, interface, how
) -> None:
    async with serving(checked) as one:
        bearer, asked = one.token("operator"), family(verb)
        reader = await waiting(one, interface, asked, bearer)
        one.world.answers(verb)
        assert await replied(interface, reader) == answer_of(verb)
        binding = both_bindings(one)
        bind = commands.bind

        def then_end(controller, ledger, request) -> None:
            bind(controller, ledger, request)  # the replay's commit, with the token still good
            ended(one, bearer, how)

        monkeypatch.setattr(commands, "bind", then_end)

        assert await one.call(interface, asked, bearer) == refusal(how, 401)
        assert both_bindings(one) == binding
        assert [row[3] for row in one.rows()] == ["accepted", "replayed"]


# ---- (3): D.3 over the ordered pairs ----------------------------------------------------------------------


@pytest.mark.parametrize(("first", "then"), PAIRS, ids=PAIR_IDS)
@pytest.mark.parametrize("verb", FAMILY)
async def test_a_retry_after_a_lost_response_answers_the_outcome(checked, verb, first, then) -> None:
    async with serving(checked) as one:
        bearer, asked = one.token("operator"), family(verb)
        await one.lost(first, asked, bearer)
        binding = both_bindings(one)
        one.world.answers(verb)

        assert await one.call(then, asked, bearer) == answer_of(verb)

        assert both_bindings(one) == binding and family_frames(one) == [("command", ID)]
        who, action = id_of(bearer), action_of(verb)
        assert one.rows() == [(first, who, action, "accepted", None), (then, who, action, "replayed", None)]


@pytest.mark.parametrize(("first", "then"), PAIRS, ids=PAIR_IDS)
@pytest.mark.parametrize("verb", FAMILY)
async def test_two_concurrent_retries_get_the_one_answer(checked, verb, first, then) -> None:
    async with serving(checked) as one:
        bearer, asked = one.token("operator"), family(verb)
        await one.lost(first, asked, bearer)
        retries = [await waiting(one, then, asked, bearer), await waiting(one, then, asked, bearer)]

        one.world.answers(verb)

        assert [await replied(then, reader) for reader in retries] == [answer_of(verb)] * 2
        assert family_frames(one) == [("command", ID)]
        assert [row[3] for row in one.rows()] == ["accepted", "replayed", "replayed"]


@pytest.mark.parametrize(("first", "then"), PAIRS, ids=PAIR_IDS)
@pytest.mark.parametrize("verb", FAMILY)
async def test_a_retry_while_pending_waits_and_one_after_has_the_answer(checked, verb, first, then) -> None:
    async with serving(checked) as one:
        bearer, asked = one.token("operator"), family(verb)
        for interface in (first, then):
            reader = await waiting(one, interface, asked, bearer)
            one.world.times_out()
            assert await replied(interface, reader) == PENDING
        reader = await waiting(one, then, asked, bearer)
        one.world.answers(verb)
        assert await replied(then, reader) == answer_of(verb)

        assert await one.call(then, asked, bearer) == answer_of(verb)

        assert one.world.attempts(ID) == [
            ("accepted", None, "pending"), ("replayed", None, "pending"), ("replayed", None, "pending"),
            ("replayed", None, "final"),
        ]
        assert family_frames(one) == [("command", ID)]


def reused_by(verb: str, case: str) -> Asked:
    """A request that differs from `family(verb)` as `case` says."""
    if case == "other_run":
        return family(verb, run="run-2")
    if case == "other_action":
        return family("abort" if verb == "command" else "command")
    if case == "other_kind":
        return family(verb, kind="release")
    if case == "other_arguments":
        return family(verb, arguments={"n": 1})
    return family(verb)  # another principal's same request


REUSES = [
    *[("command", case) for case in ("another_principal", "other_run", "other_kind", "other_arguments")],
    *[("abort", case) for case in ("another_principal", "other_run")],
    ("command", "other_action"), ("abort", "other_action"),
]


@pytest.mark.parametrize(("first", "then"), PAIRS, ids=PAIR_IDS)
@pytest.mark.parametrize(("verb", "case"), REUSES, ids=[f"{verb}-{case}" for verb, case in REUSES])
async def test_another_principal_or_other_content_is_refused(checked, verb, case, first, then) -> None:
    async with serving(checked) as one:
        bearer = one.token("operator")
        second = one.token("operator") if case == "another_principal" else bearer
        await one.lost(first, family(verb), bearer)
        binding = both_bindings(one)

        assert await one.call(then, reused_by(verb, case), second) == REUSED

        assert both_bindings(one) == binding and family_frames(one) == [("command", ID)]
        assert [(row[0], row[1], row[3], row[4]) for row in one.rows()] == [
            (first, id_of(bearer), "accepted", None), (then, id_of(second), "refused", "command_id_reused"),
        ]


@pytest.mark.parametrize(("first", "then"), PAIRS, ids=PAIR_IDS)
@pytest.mark.parametrize("verb", FAMILY)
async def test_a_legacy_id_is_refused(checked, verb, first, then) -> None:
    async with serving(checked) as one:
        bearer = one.token("operator")
        one.world.write(
            "INSERT INTO command_bindings VALUES (?, 'run-1', 1, 'a-1', 'note', '{}', 3, ?, NULL, NULL, 1)",
            (ID, equality.answer_record({"answer": "ok", "result": 7})),
        )
        binding = both_bindings(one)

        for interface in (first, then):
            assert await one.call(interface, family(verb), bearer) == REUSED

        assert both_bindings(one) == binding and family_frames(one) == []


@pytest.mark.parametrize("answered", ["before-the-resume", "after-the-resume"])
@pytest.mark.parametrize(("first", "then"), PAIRS, ids=PAIR_IDS)
@pytest.mark.parametrize("verb", FAMILY)
async def test_a_retry_after_the_run_was_resumed_never_reaches_the_new_epoch(
    checked, verb, first, then, answered
) -> None:
    async with serving(checked) as one:
        bearer, asked = one.token("operator"), family(verb)
        await one.lost(first, asked, bearer)
        binding = both_bindings(one)
        if answered == "before-the-resume":
            one.world.answers(verb)
        one.settle("run-1")
        resumed = await one.call(then, line_write("resume", {"run": "run-1"}), bearer, "m-2")
        assert resumed["epoch"] == 2, resumed

        if answered == "before-the-resume":
            assert await one.call(then, asked, bearer) == answer_of(verb)
        else:
            reader = await waiting(one, then, asked, bearer)
            one.world.answers(verb)  # for the epoch it was bound to
            assert await replied(then, reader) == answer_of(verb)

        assert both_bindings(one) == binding and [row[1] for row in binding[1]] == [1]
        assert [frame for frame in family_frames(one) if frame[1] == ID] == [("command", ID)]


@pytest.mark.parametrize(("first", "then"), PAIRS, ids=PAIR_IDS)
@pytest.mark.parametrize("verb", FAMILY)
async def test_a_token_revoked_before_the_retry_learns_nothing(checked, verb, first, then) -> None:
    async with serving(checked) as one:
        bearer, asked = one.token("operator"), family(verb)
        await one.lost(first, asked, bearer)
        one.world.answers(verb)
        binding, rows = both_bindings(one), one.rows()
        gate.revoke(one.world, bearer)

        assert await one.call(then, asked, bearer) == REVOKED

        assert (both_bindings(one), one.rows()) == (binding, rows)
        assert one.last_row() == (then, None, action_of(verb), "refused", "revoked")


@pytest.mark.parametrize("during", ["judgement", "wait"])
@pytest.mark.parametrize(("first", "then"), PAIRS, ids=PAIR_IDS)
@pytest.mark.parametrize("verb", FAMILY)
async def test_a_token_revoked_during_the_retry_gets_no_answer(
    checked, monkeypatch, verb, first, then, during
) -> None:
    async with serving(checked) as one:
        bearer, asked = one.token("operator"), family(verb)
        await one.lost(first, asked, bearer)
        binding = both_bindings(one)

        if during == "judgement":  # between the retry's authentication and its transition
            met = revoking_during(one, monkeypatch, bearer, action_of(verb))
            assert await one.call(then, asked, bearer) == REVOKED
            assert met == [id_of(bearer)]
            said = ["accepted", "refused"]
        else:
            reader = await waiting(one, then, asked, bearer)
            gate.revoke(one.world, bearer)
            one.world.answers(verb)
            assert await replied(then, reader) == REVOKED
            said = ["accepted", "replayed"]

        assert both_bindings(one) == binding and [row[3] for row in one.rows()] == said


# ---- (4): the node absent ---------------------------------------------------------------------------------

OFFLINE = {"command": "node_unreachable", "abort": "abort_unavailable_offline"}


@pytest.mark.parametrize("interface", INTERFACES)
@pytest.mark.parametrize("verb", FAMILY)
async def test_with_the_node_absent_nothing_is_bound_or_delivered(checked, verb, interface) -> None:
    async with serving(checked) as one:
        bearer = one.token("operator")
        one.world.disconnect()

        assert await one.call(interface, family(verb), bearer) == refusal(OFFLINE[verb], 503)

        assert both_bindings(one) == ([], [])
        assert await one.world.connect() == []  # the node returns: nothing was kept for it


# ---- (5): indeterminate -----------------------------------------------------------------------------------


@pytest.mark.parametrize("interface", INTERFACES)
@pytest.mark.parametrize("verb", FAMILY)
async def test_an_indeterminate_answer_is_reported_as_such(checked, verb, interface) -> None:
    said = {"ok": True, "id": ID, "state": "answered", "answer": "indeterminate", "result": None}
    async with serving(checked) as one:
        bearer, asked = one.token("operator"), family(verb)
        reader = await waiting(one, interface, asked, bearer)

        one.world.result(ID, answer="indeterminate", result=None)

        assert await replied(interface, reader) == said
        assert await one.call(interface, asked, bearer) == said


# ---- real processes, from the API to the engine ---------------------------------------------------------


async def test_an_operator_s_steer_release_and_abort_reach_a_real_engine() -> None:
    async with loopback() as one:
        await one.join()
        await one.linked()
        await one.ask("submit", id="seed", run=RUN, payload=HELD, node=NODE)
        await one.held()
        served = Tokened(one)
        await served.switch()
        await served.welcomed()
        status, made = await post(
            served.port, "/api/v1/tokens", {"name": "operator-a", "role": "operator"}, bearer=served.bearer
        )
        assert status == 200, made
        operator, who = made["token"], {"id": made["id"], "name": "operator-a"}

        async def answered(path: str, body: dict, ident: str) -> dict:
            """What the write answers once the worker has answered: `pending` is asked again under its id."""

            async def final() -> dict:
                while True:
                    status, said = await post(served.port, path, body, bearer=operator, ident=ident)
                    if status != 202:
                        assert status == 200, said
                        return said

            return await asyncio.wait_for(final(), wait_bound())

        def of_the_engine(run: str) -> list[tuple]:
            return [
                (record["command"], record["kind"], record.get("principal"))
                for record in read_oracle(one.root / run)
                if record["record"] == "command"
            ]

        said = await answered(f"{RUNS}/{RUN}/commands/steer", {"arguments": {"text": "x"}}, "c-steer")
        assert said["answer"] == "ok", said
        said = await answered(f"{RUNS}/{RUN}/commands/release", {"arguments": {}}, "c-release")
        assert said["answer"] == "ok", said
        await _verdicts(one, 1)
        assert of_the_engine(RUN) == [("c-steer", "steer", who), ("c-release", "release", who)]

        status, said = await post(
            served.port, RUNS, {"run": "run-2", "payload": HELD, "node": NODE}, bearer=operator
        )
        assert status == 200, said
        await wait_for_event_async(
            lambda: (one.root / "run-2" / "oracle.jsonl").exists() and _rows(
                one, "SELECT 1 FROM events JOIN runs USING (run_id) WHERE run_id = 'run-2' LIMIT 1"
            ) or None,
            what="the second run's engine to emit",
        )
        said = await answered(f"{RUNS}/run-2/abort", {}, "c-abort")
        assert said["answer"] == "stopped", said
        await _verdicts(one, 2)

        assert _rows(one, "SELECT assignments.run_id, outcome FROM verdicts JOIN assignments USING (assignment_id) ORDER BY 1") == [
            (RUN, "succeeded"), ("run-2", "aborted")
        ]
        steered = codec.canonical_dumps({"text": "x"})
        assert _rows(
            one,
            "SELECT principal, action, target, request_id, outcome, kind, arguments_sha256, arguments_length"
            " FROM audit_log WHERE request_id IN ('c-steer', 'c-release', 'c-abort') AND outcome = 'accepted'"
            " ORDER BY number",
        ) == [
            (who["id"], kind, run, ident, "accepted", kind, audit.digest(given), len(given))
            for kind, run, ident, given in (
                ("steer", RUN, "c-steer", steered),
                ("release", RUN, "c-release", b"{}"),
                ("abort", "run-2", "c-abort", b"{}"),
            )
        ]
