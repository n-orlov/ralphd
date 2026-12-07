"""v0.40.2 (SPEC §4.8): the PRD brief through a real `LoopSupervisor`.

A scripted agent answers both the brief hat's side call (told apart by its
transcript's parent directory, `artifacts/brief/`) and the hats' own
iterations, recording every prompt. Worker, task-verify and steer prompts
carry `## The big picture: PRD brief` just before `## Job context`; planning
and review prompts never do, and neither asks the brief hat. The side call is
accounted under the `brief` phase, never charges an iteration slot, is bounded
by `brief_timeout_s` and the startup window, runs text-only in an empty
scratch directory, and a spend-cap refusal from it propagates.

The brief is made by the step handlers before their boundary checks
(`_dispatch` below stands in for that order): an abort that lands during it
dispatches no worker, and a call that did not end cleanly is a failed brief
whatever text it left, retried at a later dispatch only for a call fault.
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
            cwd = kw.get("cwd")
            self.brief_calls.append({
                "prompt": prompt, "transcript": transcript, **kw,
                "cwd_was_empty": cwd is not None and cwd.is_dir()
                and not any(cwd.iterdir())})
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


def _dispatch(sup, phase, prompt_name=None):
    """A step handler's order: the brief, then the hat's own dispatch."""
    async def go():
        await sup._ensure_prd_brief(phase)
        return await sup.run_iteration(phase, prompt_name=prompt_name)
    return asyncio.run(go())


def _events(sup):
    return [json.loads(line) for line in
            (sup.run.root / "events.jsonl").read_text().splitlines()]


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
    _dispatch(sup, phase, prompt_name)
    assert len(agent.brief_calls) == 1
    call = agent.brief_calls[0]
    assert call["timeout_s"] == 42.0
    assert call["startup_timeout_s"] == min(sup.cfg.infra_startup_timeout_s, 42.0)
    assert call["transcript"] == sup.run.artifacts_dir / "brief" / "0001.jsonl"
    # text-only, in an empty scratch directory (removed afterwards), never
    # the workspace
    assert call["no_tools"] is True
    assert call["cwd"] == sup.run.artifacts_dir / "brief" / "0001.cwd"
    assert call["cwd_was_empty"] and not call["cwd"].exists()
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
    _dispatch(sup, phase, prompt_name)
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
    _dispatch(sup, "worker")
    assert agent.brief_calls == [] and SECTION not in agent.prompts[-1]
    assert not (sup.run.root / prd_brief.META_FILE).exists()


def test_a_failed_brief_fails_open_once_per_process(tmp_path):
    agent = _Agent(brief_answer=RuntimeError("provider down"))
    sup = _sup(tmp_path, agent)
    _dispatch(sup, "worker")
    _dispatch(sup, "verify", "task-verify")
    assert len(agent.brief_calls) == 1
    assert all(SECTION not in p for p in agent.prompts) and len(agent.prompts) == 2
    meta = json.loads((sup.run.root / prd_brief.META_FILE).read_text())
    assert meta["status"] == "failed" and "provider down" in meta["reason"]


def test_a_replan_composite_prd_gets_a_fresh_brief(tmp_path):
    agent = _Agent()
    sup = _sup(tmp_path, agent)
    _dispatch(sup, "worker")
    (sup.run.root / "composite-prd.md").write_text(
        sup.run.prd_file.read_text() + "\n\n---\n\n# Previous attempt history\nA1.\n")
    _dispatch(sup, "worker")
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
        _dispatch(sup, "worker")
    assert agent.brief_calls == [] and agent.prompts == []
    assert not (sup.run.root / prd_brief.META_FILE).exists()


def test_run_iteration_alone_never_asks_for_the_brief(tmp_path):
    """The brief belongs to the step handlers, before their gates; a bare
    dispatch only reads the cache."""
    agent = _Agent()
    sup = _sup(tmp_path, agent)
    asyncio.run(sup.run_iteration("worker"))
    assert agent.brief_calls == [] and SECTION not in agent.prompts[-1]


class _ScriptedBrief(_Agent):
    """Answers the brief call with `script(sup)`'s IterationResult."""

    def __init__(self, script):
        super().__init__()
        self.script = script
        self.sup = None

    async def run(self, prompt, transcript, **kw):
        if transcript.parent.name == "brief":
            self.brief_calls.append({"prompt": prompt, **kw})
            return self.script(self.sup)
        return await super().run(prompt, transcript, **kw)


def _worker_sup(tmp_path, script, **cfg):
    agent = _ScriptedBrief(script)
    sup = _sup(tmp_path, agent, tasks=[
        {"id": "001", "title": "do it", "status": "pending",
         "successCriteria": "it is done"}], approach=1, **cfg)
    agent.sup = sup
    return sup, agent


def test_an_abort_during_the_brief_dispatches_no_worker(tmp_path):
    def abort_mid_brief(sup):
        sup.abort("operator stop")
        return IterationResult(exit_code=None, interrupted=True, duration_s=1.0,
                               final_text="I will start by reading " + "x " * 120)

    sup, agent = _worker_sup(tmp_path, abort_mid_brief)
    used = sup.iterations_used
    outcome = asyncio.run(sup._step_worker())
    assert len(agent.brief_calls) == 1
    assert agent.prompts == [], "a worker was dispatched after the abort"
    assert sup.iterations_used == used
    assert outcome == ("tail",)
    assert sup.run.read_tasks()["tasks"][0]["status"] == "pending"
    failed = [e for e in _events(sup) if e["type"] == "prd_brief.failed"]
    assert failed and failed[0]["reason"] == "interrupted"
    assert not (sup.run.root / prd_brief.BRIEF_FILE).exists()



def test_steering_that_lands_during_the_worker_brief_goes_to_the_steer_hat(tmp_path):
    """A `steer --now` interrupts the brief itself; the pass then routes to
    the steer hat, gives the claim back and dispatches no worker."""
    def steer_mid_brief(sup):
        sup.run.add_steering("change course", name="now")
        return IterationResult(exit_code=None, interrupted=True, duration_s=1.0,
                               final_text="")

    sup, agent = _worker_sup(tmp_path, steer_mid_brief)
    used = sup.iterations_used
    outcome = asyncio.run(sup._step_worker())
    assert outcome == ("advance", "steer", "steering_pending")
    assert agent.prompts == []
    assert sup.iterations_used == used
    assert sup.run.read_tasks()["tasks"][0]["status"] == "pending"
    failed = [e for e in _events(sup) if e["type"] == "prd_brief.failed"]
    assert failed and failed[0]["retryable"] is True


def test_one_brief_serves_every_worker_pass_of_the_step(tmp_path):
    """The brief is made at the first dispatching pass only; later passes
    read the cache and dispatch straight away (a pass that archives or
    replans without dispatching is covered by the forced-split tests, which
    run with the brief on by default and assert no call at all)."""
    # `pause`: the stagnation that ends this step is the 0.40 one; the
    # resolver's own prompt is not a worker pass and carries no brief
    # (covering node for `resolve`:
    # tests/component/engine/test_dead_end_triggers.py)
    sup, agent = _worker_sup(tmp_path, lambda sup: IterationResult(
        exit_code=0, duration_s=1.0, final_text=BRIEF), dead_end="pause")
    tasks = sup.run.read_tasks()
    tasks["tasks"][0]["status"] = "validated"
    sup.run.write_tasks(tasks)
    asyncio.run(sup._step_worker())
    assert len(agent.brief_calls) == 1
    assert len(agent.prompts) > 1
    assert all(SECTION in p for p in agent.prompts)

def test_a_timed_out_brief_is_a_failure_whatever_text_it_left(tmp_path):
    def timed_out(sup):
        return IterationResult(
            exit_code=None, timed_out=True, duration_s=42.0,
            usage={"input": 10, "output": 5, "totalTokens": 15},
            final_text="I will first look around the repository. " + "x " * 120)

    agent = _ScriptedBrief(timed_out)
    sup = _sup(tmp_path, agent)
    agent.sup = sup
    _dispatch(sup, "worker")
    meta = json.loads((sup.run.root / prd_brief.META_FILE).read_text())
    assert meta["status"] == "failed" and meta["reason"] == "timed out"
    assert not (sup.run.root / prd_brief.BRIEF_FILE).exists()
    assert SECTION not in agent.prompts[-1]
    # a call that ran and timed out is not retried in this process
    _dispatch(sup, "worker")
    assert len(agent.brief_calls) == 1


@pytest.mark.parametrize("result", [
    IterationResult(exit_code=1, duration_s=1.0, final_text=BRIEF),
    IterationResult(exit_code=None, duration_s=1.0, final_text=BRIEF),
    IterationResult(exit_code=0, duration_s=1.0, final_text=BRIEF,
                    error_message="stream ended"),
], ids=["nonzero-exit", "no-exit-code", "in-band-error"])
def test_an_unclean_exit_is_a_failed_brief(tmp_path, result):
    agent = _ScriptedBrief(lambda sup: result)
    sup = _sup(tmp_path, agent)
    _dispatch(sup, "worker")
    meta = json.loads((sup.run.root / prd_brief.META_FILE).read_text())
    assert meta["status"] == "failed"
    assert not (sup.run.root / prd_brief.BRIEF_FILE).exists()


def test_an_infra_fault_is_retried_at_the_next_dispatch_up_to_the_cap(tmp_path):
    def hang(sup):
        return IterationResult(exit_code=None, no_traffic_timeout=True,
                               duration_s=1.0)

    agent = _ScriptedBrief(hang)
    sup = _sup(tmp_path, agent)
    for _ in range(prd_brief.MAX_RETRYABLE_ATTEMPTS + 2):
        _dispatch(sup, "worker")
    assert len(agent.brief_calls) == prd_brief.MAX_RETRYABLE_ATTEMPTS
    failed = [e for e in _events(sup) if e["type"] == "prd_brief.failed"]
    assert [e["retryable"] for e in failed] == \
        [True] * (prd_brief.MAX_RETRYABLE_ATTEMPTS - 1) + [False]
    # then a good answer at the next dispatch of a NEW process is used
    agent.script = lambda sup: IterationResult(exit_code=0, duration_s=1.0,
                                               final_text=BRIEF)
    sup2 = _sup(tmp_path, agent)
    _dispatch(sup2, "worker")
    assert SECTION in agent.prompts[-1]


def test_steering_that_arrives_during_the_steer_brief_is_delivered(tmp_path):
    """`_step_generic_hat` makes the brief before it captures the pass's
    delivered steering, so a message that lands during the brief is in it."""
    def brief_then_steer(sup):
        sup.run.add_steering("late message", name="late")
        return IterationResult(exit_code=0, duration_s=1.0, final_text=BRIEF)

    agent = _ScriptedBrief(brief_then_steer)
    sup = _sup(tmp_path, agent)
    agent.sup = sup
    sup.run.add_steering("first message", name="first")
    seen = {}

    async def capture(state, hat):
        seen["pending"] = [p.name for p in sup.run.pending_steering()]
        raise RuntimeError("stop after the capture")

    sup._run_hat_iteration = capture
    with pytest.raises(RuntimeError):
        asyncio.run(sup._step_generic_hat("steer", ()))
    assert len(agent.brief_calls) == 1
    assert any("late" in n for n in seen["pending"])
    assert any("first" in n for n in seen["pending"])
