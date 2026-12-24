"""PRD v0.44 requirement D, steers: a request that names a principal has it on
the `steering.received` event and on the steer's ledger record, where settling
and redelivery keep it and `GET /steering` reads it. Without one every record is
what it was before.

The requests go through the real app over httpx's ASGI transport; the steer is
settled and redelivered by the loop's own steer pass.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import httpx
import pytest

from ralphd.engine import state, transitions
from ralphd.engine.api import create_app
from ralphd.engine.state import RunDir, atomic_write_json

from tests.component.engine.test_steer import _ok, _supervisor

PRINCIPAL_HEADER = "X-Ralphd-Principal"
PRINCIPAL = "Ada Operator <ada@example.invalid>"
MESSAGE = "stop pushing to main"
NAME = "001-op.md"
TS = "<ts>"
STEER_EDGES = transitions.successors("steer", vigilant=False)
FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "principal_036"

WITH_AND_WITHOUT = pytest.mark.parametrize(
    "principal", [PRINCIPAL, None], ids=["principal", "unattributed"])


def _seed(root: Path, settlements=()):
    """A running supervisor whose steer hat claims each of `settlements` in
    turn."""
    root.mkdir(parents=True)
    run = RunDir(root=root)
    run.update_status(state="running")
    atomic_write_json(run.tasks_file, {"version": 1, "tasks": []})
    handlers = [
        lambda sup, prompt="", settled=settled: _ok(
            json.dumps({"settled": settled, "notes": "seen"}))
        for settled in settlements]
    return _supervisor(root, {"steer": handlers})


def _request(sup, method: str, path: str, principal=None, body=None):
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


def _steer(sup, route: str, principal):
    _request(sup, "POST", route, principal,
             {"message": MESSAGE, "name": "op"})


def _attributed(principal) -> dict:
    return {} if principal is None else {"principal": principal}


def _without_times(record: dict, *keys: str) -> dict:
    assert all(record.get(key) for key in keys if key in record), record
    return {k: TS if k in keys else v for k, v in record.items()}


def _ledger(sup) -> dict:
    return {name: _without_times(record, "consumedAt", "settledAt")
            for name, record in
            state.steering_ledger_records(sup.run.root).items()}


def _listed(sup) -> dict:
    (entry,) = _request(sup, "GET", "/steering")
    return _without_times(entry, "ts")


def _expected_entry(principal, *, entry_state: str, consumed: bool,
                    notes) -> dict:
    return {"file": NAME, "seq": 1, "name": "op", "ts": TS,
            "state": entry_state, "consumed": consumed,
            "bytes": len(MESSAGE) + 1, "hasBody": True, "notes": notes,
            "body": MESSAGE + "\n", **_attributed(principal)}


@pytest.mark.parametrize("route", ["/steering", "/interrupt"])
@WITH_AND_WITHOUT
def test_each_route_records_who_sent_the_steer(tmp_path, route, principal):
    sup = _seed(tmp_path / "run")

    _steer(sup, route, principal)

    (event,) = [e for e in state.read_events(sup.run.root)
                if e["type"] == "steering.received"]
    assert {k: v for k, v in event.items() if k not in ("id", "ts")} == {
        "type": "steering.received", "file": NAME, **_attributed(principal)}
    if principal is None:
        assert not state.steering_ledger_path(sup.run.root).exists()
    else:
        assert _ledger(sup) == {NAME: {"principal": principal}}
    assert (sup.run.steering_dir / NAME).read_text() == MESSAGE + "\n"
    assert _listed(sup) == _expected_entry(
        principal, entry_state=state.STEERING_PENDING, consumed=False,
        notes=None)


@WITH_AND_WITHOUT
def test_settling_a_steer_keeps_who_sent_it(tmp_path, principal):
    sup = _seed(tmp_path / "run", [True])
    _steer(sup, "/steering", principal)

    asyncio.run(sup._step_generic_hat("steer", STEER_EDGES))

    assert _ledger(sup) == {NAME: {
        "consumedAt": TS, "consumedIteration": 1, "settled": True,
        "application": state.STEER_APPLICATION_APPLIED, "settledAt": TS,
        "notes": "seen", **_attributed(principal)}}
    assert _listed(sup) == _expected_entry(
        principal, entry_state=state.STEERING_APPLIED, consumed=True,
        notes="seen")


@WITH_AND_WITHOUT
def test_redelivering_a_steer_keeps_who_sent_it(tmp_path, principal):
    sup = _seed(tmp_path / "run", [False, True])
    _steer(sup, "/steering", principal)
    asyncio.run(sup._step_generic_hat("steer", STEER_EDGES))

    sup._flush_deferred_steering_redelivery()

    assert [p.name for p in sup.run.pending_steering()] == [NAME]
    assert _ledger(sup) == {NAME: {
        "settled": False, "application": state.STEER_APPLICATION_PARTIAL,
        "settledAt": TS, "notes": "seen", **_attributed(principal)}}
    assert _listed(sup) == _expected_entry(
        principal, entry_state=state.STEERING_OUTSTANDING, consumed=False,
        notes="seen")

    asyncio.run(sup._step_generic_hat("steer", STEER_EDGES))

    assert _listed(sup) == _expected_entry(
        principal, entry_state=state.STEERING_APPLIED, consumed=True,
        notes="seen")


def test_a_ledger_of_an_older_engine_loads_unchanged(tmp_path):
    """The fixture is a steering directory written by the engine as it was
    before the field existed."""
    root = tmp_path / "run"
    shutil.copytree(FIXTURE, root)
    saved = json.loads((root / "steering" / ".ledger.json").read_text())

    assert state.steering_ledger_records(root) == saved
    entries = state.steering_entries(root)
    assert [(e["file"], e["state"], e["notes"]) for e in entries] == [
        ("001-settled.md", state.STEERING_APPLIED, "done"),
        ("002-redelivered.md", state.STEERING_OUTSTANDING, "half"),
        ("003-exhausted.md", state.STEERING_APPLIED, "half"),
        ("004-waiting.md", state.STEERING_PENDING, None)]
    assert not any("principal" in e for e in entries)
    assert [e["application"] for e in state.steering_ledger(root)] == [
        "applied", "partially-applied", "applied", "pending"]

    RunDir(root=root).add_steering("one more", "new", principal=PRINCIPAL)

    assert state.steering_ledger_records(root) == {
        **saved, "005-new.md": {"principal": PRINCIPAL}}


def test_a_record_that_holds_only_a_principal_is_a_pending_steer(tmp_path):
    run = RunDir(root=tmp_path / "run")
    name = run.add_steering(MESSAGE, "op")
    atomic_write_json(state.steering_ledger_path(run.root),
                      {name: {"principal": PRINCIPAL}})

    (entry,) = run.steering_entries()
    (joined,) = run.steering_ledger()

    assert (entry["state"], entry["consumed"]) == (state.STEERING_PENDING,
                                                   False)
    assert (joined["state"], joined["application"], joined["settled"],
            joined["consumed"]) == (state.STEERING_PENDING,
                                    state.STEER_APPLICATION_PENDING,
                                    False, None)
    assert [p.name for p in run.pending_steering()] == [name]
