"""v0.40.2 (SPEC §4.8): the PRD brief through a real `LoopSupervisor`.

A scripted agent answers both the brief hat's side call (told apart by its
transcript's parent directory, `artifacts/brief/`) and the hats' own
iterations, recording every prompt. Worker, task-verify and steer prompts
carry `## The big picture: PRD brief` just before `## Job context`; planning
and review prompts never do, and neither asks the brief hat. The side call is
accounted under the `brief` phase, never charges an iteration slot, is bounded
by `brief_timeout_s`, and a spend-cap refusal from it propagates.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from ralphd.engine import prd_brief
from ralphd.engine.loop import _SpendCapSpent
from ralphd.engine.runner import IterationResult
from tests.conftest import make_supervisor
from tests.covers import covers

# tests/unit/test_prd_brief.py owns the clause; this module checks it end to
# end through a supervisor
pytestmark = covers("SPEC §4.8", reference=True)

BRIEF = ("### Goal\nShip R1 and R2.\n### Requirement map\n- R1: one.\n- R2: two.\n"
         + "orientation " * 120)
SECTION = "## The big picture: PRD brief"


class _Agent:
    def __init__(self, brief_answer=BRIEF):
        self.brief_answer = brief_answer
        self.brief_calls: list[dict] = []
        self.prompts: list[str] = []
        self.running = False

    def interrupt(self) -> bool:
        return False

    async def run(self, prompt, transcript, **kw):
        r = IterationResult(exit_code=0, duration_s=1.0,
                            usage={"input": 10, "output": 5, "totalTokens": 15})
        if transcript.parent.name == "brief":
            self.brief_calls.append({"prompt": prompt, "transcript": transcript, **kw})
            if isinstance(self.brief_answer, BaseException):
                raise self.brief_answer
            r.final_text = self.brief_answer
            return r
        self.prompts.append(prompt)
        r.final_text = "done"
        return r


def _sup(tmp_path, agent, **cfg):
    sup = make_supervisor(tmp_path, agent, prd=True, prd_brief=True,
                          brief_timeout_s=42.0, **cfg)
    return sup


@pytest.mark.parametrize("phase,prompt_name,instructions", [
    ("worker", None, prd_brief.WORKER_INSTRUCTIONS),
    ("verify", "task-verify", prd_brief.VERIFY_INSTRUCTIONS),
    ("steer", "steer", prd_brief.STEER_INSTRUCTIONS),
])
def test_worker_verify_and_steer_prompts_carry_the_brief(tmp_path, phase, prompt_name,
                                                         instructions):
    agent = _Agent()
    sup = _sup(tmp_path, agent)
    used = sup.iterations_used
    asyncio.run(sup.run_iteration(phase, prompt_name=prompt_name))
    assert len(agent.brief_calls) == 1
    call = agent.brief_calls[0]
    assert call["timeout_s"] == 42.0
    assert call["transcript"] == sup.run.artifacts_dir / "brief" / "0001.jsonl"
    assert call["prompt"].startswith("You compress a software requirements document")
    assert call["prompt"].endswith(sup.run.prd_file.read_text())
    prompt = agent.prompts[-1]
    assert SECTION in prompt and instructions in prompt
    assert prompt.index(SECTION) < prompt.index("\n## Job context\n")
    assert "\n#### Requirement map\n" in prompt and "\n### Requirement map\n" not in prompt
    # one hat iteration charged, none for the brief; its usage is its own phase
    assert sup.iterations_used == used + 1
    by_phase = sup.run.read_status()["usage"]["byPhase"]
    assert by_phase["brief"]["totalTokens"] == 15
    kinds = [e["type"] for e in map(json.loads,
             (sup.run.root / "events.jsonl").read_text().splitlines())]
    assert kinds.count("prd_brief.generated") == 1
    # a second dispatch reads the cache
    asyncio.run(sup.run_iteration(phase, prompt_name=prompt_name))
    assert len(agent.brief_calls) == 1 and SECTION in agent.prompts[-1]


@pytest.mark.parametrize("phase", ["planning", "review", "plan_review",
                                   "verdict_gate", "reflect", "router"])
def test_other_phases_neither_ask_for_nor_carry_the_brief(tmp_path, phase):
    agent = _Agent()
    sup = _sup(tmp_path, agent)
    asyncio.run(sup._ensure_prd_brief(phase))
    assert agent.brief_calls == []
    # even with a brief already cached, these prompts stay without it
    asyncio.run(sup._ensure_prd_brief("worker"))
    assert len(agent.brief_calls) == 1
    if phase != "router":
        assert SECTION not in sup.build_prompt(phase)
    for name in ("planning", "review"):
        asyncio.run(sup.run_iteration(name))
        assert SECTION not in agent.prompts[-1]
    assert len(agent.brief_calls) == 1


def test_the_opt_out_makes_no_call_and_adds_no_section(tmp_path):
    agent = _Agent()
    sup = make_supervisor(tmp_path, agent, prd=True, prd_brief=False)
    asyncio.run(sup.run_iteration("worker"))
    assert agent.brief_calls == [] and SECTION not in agent.prompts[-1]
    assert not (sup.run.root / prd_brief.META_FILE).exists()


def test_a_failed_brief_fails_open_once_per_process(tmp_path):
    agent = _Agent(brief_answer=RuntimeError("provider down"))
    sup = _sup(tmp_path, agent)
    asyncio.run(sup.run_iteration("worker"))
    asyncio.run(sup.run_iteration("verify", prompt_name="task-verify"))
    assert len(agent.brief_calls) == 1
    assert all(SECTION not in p for p in agent.prompts) and len(agent.prompts) == 2
    meta = json.loads((sup.run.root / prd_brief.META_FILE).read_text())
    assert meta["status"] == "failed" and "provider down" in meta["reason"]


def test_a_replan_composite_prd_gets_a_fresh_brief(tmp_path):
    agent = _Agent()
    sup = _sup(tmp_path, agent)
    asyncio.run(sup.run_iteration("worker"))
    (sup.run.root / "composite-prd.md").write_text(
        sup.run.prd_file.read_text() + "\n\n---\n\n# Previous attempt history\nA1.\n")
    asyncio.run(sup.run_iteration("worker"))
    assert len(agent.brief_calls) == 2
    assert "Previous attempt history" in agent.brief_calls[1]["prompt"]
    assert agent.brief_calls[1]["transcript"].name == "0002.jsonl"


def test_a_spend_cap_refusal_from_the_brief_call_propagates(tmp_path):
    agent = _Agent()
    sup = _sup(tmp_path, agent)

    def refuse(phase, *a, **kw):
        if phase == "brief":
            raise _SpendCapSpent(SimpleNamespace(reason="spend:brief"),
                                 "exhausted", phase)

    sup._enforce_spend_caps = refuse
    with pytest.raises(_SpendCapSpent):
        asyncio.run(sup.run_iteration("worker"))
    assert agent.brief_calls == [] and agent.prompts == []
    assert not (sup.run.root / prd_brief.META_FILE).exists()
