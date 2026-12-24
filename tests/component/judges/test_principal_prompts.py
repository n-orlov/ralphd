"""PRD v0.44 requirement D: the engine does not put a principal into a hat's
prompt. The record names its sender; what a worker or a review reads does not.
"""

from __future__ import annotations

import asyncio

import httpx

from ralphd.engine import state
from ralphd.engine.api import create_app
from tests.conftest import make_supervisor

PRINCIPAL = "principal-7f3a9c-unique"
MESSAGE = "size the remaining tasks smaller"


def _post(sup, path: str, body: dict) -> dict:
    async def send():
        transport = httpx.ASGITransport(app=create_app(sup.cfg, sup.run, sup))
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://engine") as client:
            return await client.post(
                path, json=body,
                headers={"X-Ralphd-Principal": PRINCIPAL})
    response = asyncio.run(send())
    assert response.is_success, response.text
    return response.json()


def test_no_worker_or_review_prompt_names_who_sent_a_steer(tmp_path):
    sup = make_supervisor(tmp_path / "run", prd=True,
                          status={"state": "running"}, tasks=[])
    settled = _post(sup, "/steering",
                    {"message": "stop pushing to main"})["file"]
    sup.run.consume_steering([sup.run.steering_dir / settled], 1)
    state.record_steering_settlement(sup.run.root, [settled], settled=True,
                                     notes="done")
    _post(sup, "/steering", {"message": MESSAGE, "name": "waiting"})
    assert {r.get("principal") for r in
            state.steering_ledger_records(sup.run.root).values()} == {PRINCIPAL}

    for phase in ("worker", "review"):
        prompt = sup.build_prompt(phase)
        assert MESSAGE in prompt and settled in prompt, phase
        assert PRINCIPAL not in prompt, phase


def test_no_worker_or_review_prompt_names_who_sent_a_ruling(tmp_path):
    sup = make_supervisor(tmp_path / "run", prd=True,
                          status={"state": "running"}, tasks=[])
    name = _post(sup, "/rule", {"text": MESSAGE})["file"]
    assert f"principal: {PRINCIPAL}\n" in (
        state.rulings_dir(sup.run.root) / name).read_text()

    for phase in ("worker", "review"):
        extra = sup._review_extra_context() if phase == "review" else ""
        prompt = sup.build_prompt(phase, extra)
        assert PRINCIPAL not in prompt, phase
        assert (MESSAGE in prompt) == (phase == "review"), phase
