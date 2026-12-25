"""PRD v0.44 requirement D, rulings: a request that names a principal has it on
a `principal:` header line of the ruling file, for `POST /rule` and for the note
sent with `POST /answer`. Without one the file is what it was before.

The requests go through the real app over httpx's ASGI transport.
"""

from __future__ import annotations

import asyncio
import re
import shutil
from pathlib import Path

import httpx
import pytest

from ralphd.engine import state
from ralphd.engine.api import create_app
from tests.conftest import make_supervisor

PRINCIPAL_HEADER = "X-Ralphd-Principal"
PRINCIPAL = "Ada Operator <ada@example.invalid>"
TEXT = "criterion three is met by the unit test"
SIGNATURE = "review: criterion three"
FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "principal_037"

WITH_AND_WITHOUT = pytest.mark.parametrize(
    "principal", [PRINCIPAL, None], ids=["principal", "unattributed"])

#: One question of each kind `LoopSupervisor.answer` has its own note write for,
#: with what else its answer needs.
QUESTIONS = {
    "findings": ({"kind": "findings", "approach": 1, "judge": "review",
                  "findings": [{"id": "F1", "blocking": True, "curable": True,
                                "clause": "requirement A",
                                "text": "A is not there"}]}, {}),
    "petition_hold": ({"kind": state.PETITION_HOLD_KIND, "approach": 1}, {}),
    "dead_end": ({"kind": state.DEAD_END_KIND, "approach": 1}, {}),
    "verified_unchanged": (
        {"kind": state.VERIFIED_UNCHANGED_KIND, "approach": 1}, {}),
    "secret": ({"kind": "secret", "approach": 1}, {"secretHandled": True}),
}


def _post(sup, path: str, body: dict, principal) -> dict:
    async def send():
        transport = httpx.ASGITransport(app=create_app(sup.cfg, sup.run, sup))
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://engine") as client:
            headers = {} if principal is None else {
                PRINCIPAL_HEADER: principal}
            return await client.post(path, headers=headers, json=body)
    response = asyncio.run(send())
    assert response.is_success, response.text
    return response.json()


def _supervisor(root: Path, **status):
    return make_supervisor(
        root, approach=1, tasks=[],
        status={"approach": 1, "rejectionSignatures": {"1": SIGNATURE},
                **status})


def _assert_ruling_file(sup, name: str, principal) -> None:
    """The whole file, so without a principal it is today's but for the time."""
    attributed = "" if principal is None else f"principal: {principal}\n"
    raw = (state.rulings_dir(sup.run.root) / name).read_text()
    assert re.sub(r"(?m)^ts: \S+$", "ts: <ts>", raw, count=1) == (
        f"signature: {SIGNATURE}\nts: <ts>\n{attributed}\n{TEXT}\n")
    (entry,) = sup.run.ruling_entries()
    assert entry == {"seq": 1, "file": name, "signature": SIGNATURE,
                     "ts": entry["ts"], "text": TEXT}
    assert entry["ts"]


@WITH_AND_WITHOUT
def test_a_ruling_names_who_sent_it(tmp_path, principal):
    sup = _supervisor(tmp_path / "run", state="running")

    answer = _post(sup, "/rule", {"text": TEXT, "name": "scope"}, principal)

    assert answer == {"file": "001-scope.md"}
    _assert_ruling_file(sup, "001-scope.md", principal)


@pytest.mark.parametrize("kind", QUESTIONS)
@WITH_AND_WITHOUT
def test_the_note_of_an_answer_names_who_sent_it(tmp_path, kind, principal):
    question, body = QUESTIONS[kind]
    sup = _supervisor(tmp_path / "run", state="awaiting_input",
                      inputQuestion=question)

    record = _post(sup, "/answer", {**body, "note": TEXT, "name": "scope"},
                   principal)

    assert record["rulingFile"] == "001-scope.md"
    _assert_ruling_file(sup, "001-scope.md", principal)


def test_a_ruling_of_an_older_engine_loads_unchanged(tmp_path):
    """The fixture is a rulings directory written by the engine as it was
    before the header line existed."""
    root = tmp_path / "run"
    shutil.copytree(FIXTURE, root)

    assert state.ruling_entries(root) == [
        {"seq": 1, "file": "001-scope.md", "signature": SIGNATURE,
         "ts": "2026-12-24T05:53:05Z",
         "text": "The third criterion is met by the unit test.\n\n"
                 "Do not ask for an e2e run."},
        {"seq": 2, "file": "002-unscoped.md", "signature": None,
         "ts": "2026-12-24T05:53:05Z",
         "text": "principal: this line is text of the ruling."}]
