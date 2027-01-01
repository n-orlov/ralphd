"""Aborts (PRD P.12, the abort gate of P.4): which abort is bound, what is sent for it, its answer.

The admission scenarios run the real `abort` verb, ledger, welcome and frame handling
(``test_dist_commands_controller.Commanding``), the worker being the frames a test writes. The
negative admissions run the real controller and the real worker on one hand-moved link
(``test_dist_links.Answering``). The answers the worker reads from the launcher's effect record are
in ``test_dist_commands_worker``.
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import audit, commands
from ralphd.dist.protocol import codec, seam
from ralphd.testing.distfake import manifests
from tests.component.distributed.test_dist_commands_controller import Commanding, answer, pending, refused
from tests.component.distributed.test_dist_links import ANSWERS, Answering, assigned, decoded
from tests.component.distributed.test_dist_refusal_matrix_holds import refused_start
from tests.component.distributed import stores_agree

pytestmark = pytest.mark.component


class Aborts(Commanding):
    """A `Commanding` whose client aborts."""

    async def asking_abort(self, command: str = "c-1", *, run: str = "run-1"):
        """An `abort` request, run as far as it goes without an answer or the timeout."""
        return await self._asked({"verb": "abort", "id": command, "run": run})

    async def abort(self, command: str = "c-1", *, run: str = "run-1") -> dict:
        """The reply of one `abort` request, its timeout passing if nothing answers it."""
        return await self._finished(await self.asking_abort(command, run=run))


@pytest.fixture
def aborts(tmp_path):
    seam.reset_hits()
    one = Aborts(tmp_path)
    yield one
    one.conn.close()


# ---- admission ------------------------------------------------------------------------------------


async def test_an_abort_is_bound_to_the_accepted_assignment_sent_and_answered(aborts) -> None:
    await aborts.connect()

    task = await aborts.asking_abort()

    assert aborts.rows() == [("c-1", "run-1", 1, "a-1", "abort", "{}", None)]
    [frame] = aborts.taken()
    assert (frame.type, frame["command"], frame["kind"], frame["arguments"]) == ("command", "c-1", "abort", "{}")

    aborts.result(answer="stopped", result=None)
    assert await task == answer(answered="stopped", result=None)

    # a retry is the same binding, whatever has become of the run and its node since
    aborts.settle()
    aborts.disconnect()
    assert await aborts.abort() == answer(answered="stopped", result=None)


def never_linked(aborts: Aborts) -> None:
    pass


def not_eligible(aborts: Aborts) -> None:
    aborts.controller.links["node-a"].eligible = False


def not_accepted(aborts: Aborts) -> None:
    # a state the journal never had: the row is put back to before its acceptance
    stores_agree.CURRENT.damaged(aborts.path)
    aborts.write("UPDATE assignments SET delivery = 'sent' WHERE assignment_id = 'a-1'")


REFUSALS = {
    # set up, linked, run, reply
    "never-linked": (never_linked, False, "run-1", refused("abort_unavailable_offline", 503)),
    "disconnected": (Aborts.disconnect, True, "run-1", refused("abort_unavailable_offline", 503)),
    "not-welcomed": (not_eligible, True, "run-1", refused("abort_unavailable_offline", 503)),
    "not-accepted": (not_accepted, True, "run-1", refused("abort_not_accepted", 409)),
    "no-assignment": (never_linked, True, "run-new", refused("run_not_found", 404)),
    "finished": (Aborts.settle, True, "run-1", refused("already_finished", 409)),
    "finished-offline": (Aborts.settle, False, "run-1", refused("already_finished", 409)),
    "held": (Aborts.hold, True, "run-1", refused("held", 409)),
    "stopped": (Aborts.stop, True, "run-1", refused("stopped", 503)),
    "bad-run": (never_linked, True, "../run-1", refused("bad_run", 400)),
}


@pytest.mark.parametrize("case", REFUSALS)
async def test_a_refused_abort_binds_and_sends_nothing(aborts, case: str) -> None:
    set_up, linked, run, reply = REFUSALS[case]
    if linked:
        await aborts.connect()
    set_up(aborts)
    before = aborts.generation()

    assert await aborts.abort(run=run) == reply

    # the refusal's own audit row is all it commits
    assert aborts.rows() == [] and aborts.generation() == before + 1
    assert aborts.audited()[-1] == ("abort", "refused", reply["reason"])
    if "node-a" in aborts.controller.links:
        assert aborts.sent() == []


async def test_an_abort_with_no_id_is_a_bad_request(aborts) -> None:
    await aborts.connect()
    assert await aborts.abort("") == refused("bad_request", 400)
    assert aborts.rows() == []


@pytest.mark.parametrize("case", ["never-linked", "not-accepted", "finished"])
async def test_the_abort_refusals_are_the_live_link_decision(aborts, case: str) -> None:
    set_up, linked, run, _ = REFUSALS[case]
    if linked:
        await aborts.connect()
    set_up(aborts)

    with seam.disabled("abort_needs_live_link"):
        assert await aborts.abort(run=run) == pending()

    assert [row[0] for row in aborts.rows()] == ["c-1"]
    assert seam.bypassed() == {"abort_needs_live_link": 1}


@pytest.mark.parametrize(("command", "run"), [("c-note", "run-1"), ("c-1", "run-2")], ids=["a-command", "another-run"])
async def test_an_abort_of_an_id_bound_to_anything_else_is_refused(aborts, command: str, run: str) -> None:
    await aborts.connect()
    await aborts.ask("c-note")
    await aborts.abort()
    bound = aborts.rows()

    assert await aborts.abort(command, run=run) == refused("command_id_reused", 409)
    assert aborts.rows() == bound


async def test_an_unanswered_abort_is_pending_and_a_lost_one_is_delivered_at_each_welcome(aborts) -> None:
    await aborts.connect()
    assert await aborts.abort() == pending()
    aborts.disconnect()

    assert await aborts.connect() == [("command", "c-1")]


# ---- negative admissions ----------------------------------------------------------------------------


class Ending(Answering):
    """An `Answering` that keeps the cancels and stops its worker asks the launcher for."""

    def __init__(self, path) -> None:
        self.ends: list[str] = []
        super().__init__(path)

    async def request(self, message) -> dict:
        if message["verb"] in ("cancel", "stop"):
            self.ends.append(message["verb"])
        return await super().request(message)


@pytest.fixture
def ending(tmp_path):
    seam.reset_hits()
    one = Ending(tmp_path)
    yield one
    one.close()


@pytest.mark.parametrize("admission", ["authority_ended", "record_superseded"])
async def test_abort_negative_admission_is_superseded(ending, admission: str) -> None:
    """A lookup, after the run was settled, and a command for a record a later epoch supersedes: the
    worker executes neither, and the abort's answer is `superseded`."""
    if admission == "authority_ended":
        _, finished = await refused_start(ending)  # the run's end is on its way as the abort is bound
    else:
        await assigned(ending, "run-1")
    commands.request(ending.controller, ending.ledger, "c-1", "run-1", commands.ABORT, "{}", principal=audit.LOCAL)
    [frame] = ending.take_down()
    assert decoded(frame)["type"] == "command"

    if admission == "authority_ended":  # the frame is lost, and the verdict commits before the next welcome
        assert ending.give_up(finished)
        assert ending.rows("SELECT run_id, outcome FROM verdicts") == [("run-1", "failed")]
        await ending.connect()
    else:
        await ending.records.accept(manifests.assignment_frame(1, epoch=2, assignment="a-later"))
        await ending.give_down(frame)
    await ending.pump()

    superseded = codec.canonical_dumps({"answer": "superseded", "result": None}).decode()
    assert ending.rows(ANSWERS) == [("c-1", superseded)]
    assert ending.records.command("c-1")["state"] == "done"
    assert ending.ends == []
