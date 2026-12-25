"""PRD v0.44 requirement D, answers and live budget changes: a request that
names a principal has it on `input.answered`, on `inputAnswer` where that is
written, on the waiver the answer writes and on the `budget_changed` events.
Without one every record is what it was before.

The requests go through the real app over httpx's ASGI transport.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import httpx
import pytest

from ralphd.engine import state
from ralphd.engine.api import create_app
from tests.conftest import make_supervisor

PRINCIPAL_HEADER = "X-Ralphd-Principal"
PRINCIPAL = "Ada Operator <ada@example.invalid>"
TS = "<ts>"
FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "principal_038"

WITH_AND_WITHOUT = pytest.mark.parametrize(
    "principal", [PRINCIPAL, None], ids=["principal", "unattributed"])

FINDINGS = {"kind": "findings", "approach": 1, "judge": "review",
            "findings": [{"id": "F1", "blocking": True, "curable": True,
                          "clause": "requirement A", "text": "A is not there"}]}

#: One question for each method `LoopSupervisor.answer` writes its record from:
#: the question, the answer's body and the whole record it wrote before the
#: field existed.
PARKS = {
    "findings": (FINDINGS, {}, {
        "outcome": "cure", "judge": "review", "approach": 1, "waived": [],
        "accepted": ["F1"], "cureRounds": 1, "approachesGranted": 0,
        "waiverFiles": [], "rulingFile": None}),
    "petition_hold": (
        {"kind": state.PETITION_HOLD_KIND, "approach": 1,
         "heldTasks": [{"taskId": "003"}]}, {},
        {"outcome": "petition_hold_released",
         "kind": state.PETITION_HOLD_KIND, "approach": 1,
         "heldTaskIds": ["003"]}),
    "dead_end": (
        {"kind": state.DEAD_END_KIND, "approach": 1, "deadEndKind": "blocked",
         "tasks": ["004"]}, {},
        {"outcome": "dead_end_released", "kind": state.DEAD_END_KIND,
         "deadEndKind": "blocked", "approach": 1, "tasks": ["004"]}),
    "verified_unchanged": (
        {"kind": state.VERIFIED_UNCHANGED_KIND, "approach": 1}, {},
        {"outcome": "verified_unchanged_released",
         "kind": state.VERIFIED_UNCHANGED_KIND, "approach": 1}),
    "secret": (
        {"kind": "secret", "approach": 1}, {"secretHandled": True},
        {"outcome": "secret_handled", "kind": "secret", "approach": 1,
         "baseSha": None}),
}


def _request(sup, method: str, path: str, body: dict, principal) -> dict:
    async def send():
        transport = httpx.ASGITransport(app=create_app(sup.cfg, sup.run, sup))
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://engine") as client:
            headers = {} if principal is None else {
                PRINCIPAL_HEADER: principal}
            return await client.request(method, path, headers=headers,
                                        json=body)
    response = asyncio.run(send())
    assert response.is_success, response.text
    return response.json()


def _parked(root: Path, question: dict):
    return make_supervisor(
        root, approach=1, tasks=[],
        status={"approach": 1, "state": "awaiting_input",
                "inputQuestion": question})


def _attributed(principal) -> dict:
    return {} if principal is None else {"principal": principal}


def _events(sup, type_: str) -> list[dict]:
    """Every event of `type_`, without its id and time."""
    out = []
    for line in (sup.run.root / "events.jsonl").read_text().splitlines():
        event = json.loads(line)
        if event["type"] == type_:
            assert event.pop("id") and event.pop("ts")
            del event["type"]
            out.append(event)
    return out


@pytest.mark.parametrize("park", PARKS)
@WITH_AND_WITHOUT
def test_an_answer_names_who_sent_it(tmp_path, park, principal):
    question, body, today = PARKS[park]
    sup = _parked(tmp_path / "run", question)

    answer = _request(sup, "POST", "/answer", body, principal)

    expected = {**today, **_attributed(principal)}
    assert answer == expected
    assert _events(sup, "input.answered") == [expected]
    # `inputAnswer` is the findings park's alone.
    assert sup.run.read_status().get("inputAnswer") == (
        expected if park == "findings" else None)


@WITH_AND_WITHOUT
def test_the_waiver_of_an_answer_names_who_sent_it(tmp_path, principal):
    sup = _parked(tmp_path / "run", FINDINGS)

    answer = _request(sup, "POST", "/answer", {"waive": ["F1"]}, principal)

    assert answer["waiverFiles"] == ["001.json"]
    record = json.loads(
        (state.waivers_dir(sup.run.root) / "001.json").read_text())
    assert record.pop("ts")
    assert record == {"clause": "requirement A", "finding": "A is not there",
                      "judge": "review", "note": "",
                      **_attributed(principal)}
    (entry,) = sup.run.waiver_entries()
    assert entry == {"seq": 1, "file": "001.json", "ts": entry["ts"],
                     "clause": "requirement A", "finding": "A is not there",
                     "judge": "review", "note": ""}


@WITH_AND_WITHOUT
def test_a_live_budget_change_names_who_sent_it(tmp_path, principal):
    """Every knob of `PATCH /config/budget` at once, so every `budget_changed`
    of the request is seen."""
    sup = _parked(tmp_path / "run", FINDINGS)
    deadline = sup.deadline_epoch

    _request(sup, "PATCH", "/config/budget", {
        "iterations": 90, "maxApproaches": 7, "iterationTimeoutS": 901,
        "jobDeadlineEpochS": "+60", "curePassCeiling": 4,
        "rateLimitMaxWaitS": 902, "inputTimeoutMin": 33,
        "spendCaps": {"overall": ["total=5"]}}, principal)

    events = _events(sup, "budget_changed")
    fields = [event["field"] for event in events]
    assert fields == [
        "iterations", "maxApproaches", "iterationTimeoutS",
        "jobDeadlineEpochS", "curePassCeiling", "rateLimitMaxWaitS",
        "inputTimeoutMin", "spendCaps"]
    for event, field in zip(events, fields):
        keys = {"field", "previous", field, "source",
                *_attributed(principal)}
        if field != "spendCaps":
            keys.add("delta")
        if field == "iterations":
            keys.add("iterationsUsed")
        assert set(event) == keys, event
        assert event["source"] == "api"
        assert event.get("principal") == principal
    assert events[0]["iterations"] == 90
    assert events[3]["jobDeadlineEpochS"] == deadline + 60


def test_a_waiver_of_an_older_engine_loads_unchanged(tmp_path):
    """The fixture is a waivers directory written by the engine as it was
    before the key existed."""
    root = tmp_path / "run"
    shutil.copytree(FIXTURE, root)

    assert state.waiver_entries(root) == [
        {"seq": 1, "file": "001.json", "clause": "requirement A (#1)",
         "finding": "A is not there\non the second line", "judge": "review",
         "ts": "2026-12-24T06:02:19Z", "note": "accepted as is"},
        {"seq": 2, "file": "002.json", "clause": "requirement B",
         "finding": "B is slow", "judge": "verdict_gate",
         "ts": "2026-12-24T06:02:19Z", "note": ""}]
