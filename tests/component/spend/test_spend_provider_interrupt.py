"""v0.40 (#325, C): a live iteration whose running cost reaches the cap of its
model's provider is interrupted, in the claude-code and codex runners.

The runners are driven through their real `run` path, in process, against the
fake child of `test_spend_interrupt` (`fake_spawn`), which streams `message_end`
events with injected usage and writes a file in the workspace; the engine is
driven with a scripted hat that behaves the same way under the watch the engine
itself builds. No OS process, no real model, no real dollar.
"""

from __future__ import annotations

import asyncio
import json
import signal
from pathlib import Path

import pytest

from ralphd.engine import spend_caps
from ralphd.engine.pricing import PricingMap
from ralphd.engine.runner import COMPLETE, IterationResult
from ralphd.engine.state import RunDir, atomic_write_json
from tests.component.spend import test_spend_interrupt as base
from tests.conftest import ScriptedRunner, scripted_supervisor

_AIGW = "aigw-openai"
_MODEL = f"{_AIGW}/gpt-5"
HARNESSES = ("claude-code", "codex")
PRICING = PricingMap.from_config({"models": {
    _MODEL: {"input": 1.0, "output": 4.0},
    "anthropic/claude-opus-5": {"input": 1.0, "output": 4.0}}})


@pytest.fixture
def fake_spawn(tmp_path, monkeypatch):
    return base.install_fake_spawn(tmp_path, monkeypatch)


def _caps(**levels) -> dict:
    return {level: {key: {"usd": usd, "source": "flag"}
                    for key, usd in entries.items()}
            for level, entries in levels.items()}


def _runner(harness: str, tmp_path: Path, wrapper: Path):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    cls = base.ClaudeCodeRunner if harness == "claude-code" else base.CodexRunner
    return cls(ws, python_bin=str(wrapper), pricing=PRICING)


def _run(runner, tmp_path: Path, watch=None):
    itdir = tmp_path / "it"
    itdir.mkdir(exist_ok=True)
    kw = {"spend_watch": watch} if watch is not None else {}
    return asyncio.run(asyncio.wait_for(runner.run(
        "the prompt", itdir / "output.jsonl", model=_MODEL,
        timeout_s=base.ITERATION_TIMEOUT_S, **kw), base.OUTER_BOUND_S))


def _watch(events: list, caps: dict, *, hat: str = "worker",
           provider: str | None = _AIGW, prior: dict | None = None):
    return spend_caps.SpendWatch(
        caps=caps, hat=hat, provider=provider, prior=prior or {},
        emit=lambda event, **fields: events.append({"type": event, **fields}))


# -- (1) a stream that crosses the provider cap on its third message -----------

@pytest.mark.parametrize("harness", HARNESSES)
def test_a_stream_crossing_the_provider_cap_on_its_third_message_is_interrupted_after_it(
        fake_spawn, tmp_path, harness):
    stream = base._stream(harness, 4, claim_last=False)
    stream[2] = base._message(f"all done\n{COMPLETE}", quoted=False)
    runner = _runner(harness, tmp_path,
                     fake_spawn.wrapper(stream, linger=True))
    events: list[dict] = []
    # $0.40 a message: $0.80 after two (under $1.00), $1.20 after three. The
    # cap sits on the provider alone: no hat cap and no total cap.
    result = _run(runner, tmp_path,
                  _watch(events, _caps(overall={_AIGW: 1.0})))
    # the child never exits by itself and the iteration timeout cannot fire
    # in time (base.ITERATION_TIMEOUT_S): returning at all means the spend
    # kill stopped the child, and that kill is the one SIGINT it received
    (child,) = fake_spawn.children
    assert child.signals == [signal.SIGINT]
    assert result.usage["output"] == 300_000          # the fourth was never folded
    assert result.spend_interrupted is True
    assert result.timed_out is True and result.interrupted is True
    assert not result.saw_complete and result.final_text == ""
    assert (tmp_path / "ws" / "worker-file.txt").read_text() == "edited before the cap\n"
    assert runner.running is False
    # the wrapper's group is then SIGKILLed for whatever it left behind
    assert fake_spawn.group_kills == [(child.pid, signal.SIGKILL)]


@pytest.mark.parametrize("harness", HARNESSES)
def test_the_interrupt_event_carries_the_provider_key_level_cap_spend_and_overshoot(
        fake_spawn, tmp_path, harness):
    stream = base._stream(harness, 4, claim_last=False)
    runner = _runner(harness, tmp_path,
                     fake_spawn.wrapper(stream, linger=True))
    events: list[dict] = []
    # $0.10 of the provider's cap is already spent: $0.10 + 3 x $0.40 = $1.30
    _run(runner, tmp_path,
         _watch(events, _caps(overall={_AIGW: 1.0}),
                prior={"overall": {_AIGW: 0.1}}))
    (event,) = events
    assert event["type"] == "spend.interrupted"
    assert event["hat"] == _AIGW and event["level"] == "overall"
    assert event["cap"] == 1.0
    assert event["spend"] == pytest.approx(1.3)
    assert event["overshoot"] == pytest.approx(0.3)


@pytest.mark.parametrize("harness", HARNESSES)
def test_a_per_approach_provider_cap_interrupts_with_its_own_level(
        fake_spawn, tmp_path, harness):
    stream = base._stream(harness, 4, claim_last=False)
    runner = _runner(harness, tmp_path,
                     fake_spawn.wrapper(stream, linger=True))
    events: list[dict] = []
    _run(runner, tmp_path,
         _watch(events, _caps(per_approach={_AIGW: 1.0}),
                prior={"per_approach": {_AIGW: 0.5}}))
    (event,) = events
    assert (event["hat"], event["level"], event["cap"]) == (
        _AIGW, "per_approach", 1.0)
    assert event["spend"] == pytest.approx(1.3)


# -- (2) a stream that stays under the provider cap ----------------------------

@pytest.mark.parametrize("harness", HARNESSES)
def test_a_stream_under_the_provider_cap_runs_to_its_end_with_no_interrupt(
        fake_spawn, tmp_path, harness):
    stream = base._stream(harness, 2, claim_last=True)
    wrapper = fake_spawn.wrapper(stream, linger=False)
    bare = _run(_runner(harness, tmp_path, wrapper), tmp_path)
    events: list[dict] = []
    watched = _run(_runner(harness, tmp_path, wrapper), tmp_path,
                   _watch(events, _caps(overall={_AIGW: 1.0},
                                        per_approach={_AIGW: 1.0})))
    assert events == []
    assert watched.spend_interrupted is False and watched.timed_out is False
    assert watched.exit_code == 0 and watched.saw_complete
    assert watched.final_text == bare.final_text
    assert watched.usage == bare.usage and watched.usage["output"] == 200_000


@pytest.mark.parametrize("harness", HARNESSES)
def test_a_cap_on_another_provider_never_interrupts_the_stream(fake_spawn, tmp_path, harness):
    stream = base._stream(harness, 4, claim_last=True)
    runner = _runner(harness, tmp_path,
                     fake_spawn.wrapper(stream, linger=False))
    events: list[dict] = []
    result = _run(runner, tmp_path,
                  _watch(events, _caps(overall={"anthropic": 0.1})))
    assert events == [] and result.spend_interrupted is False
    assert result.usage["output"] == 400_000


# -- the engine builds the watch -------------------------------------------------

_supervisor = scripted_supervisor(
    run_id="spend-prov-interrupt", iterations=60, vigilant=False,
    on_complete="exit", infra_outage_budget_s=1000.0)
_MODELS = {"planning": "anthropic/claude-opus-5", "worker": _MODEL,
           "review": "anthropic/claude-opus-5"}


def _plan(sup, prompt=""):
    atomic_write_json(sup.run.root / "plan-proposal.json", {
        "version": 1, "tasks": [{"id": "001", "title": "task 001",
                                 "successCriteria": "task 001 works"}]})
    r = IterationResult(exit_code=0)
    r.final_text = "planned\n" + json.dumps(
        {"proposal_path": "plan-proposal.json", "summary": "planned"})
    r.duration_s = 5.0
    r.usage = {"input": 1, "output": 1, "totalTokens": 2, "costUSD": 0.0}
    return r


class _EditingRunner(ScriptedRunner):
    """The worker edits a file in the workspace, then streams $0.40 messages
    through the watch the engine passed, and is cut off once it says a cap is
    reached, exactly as a real runner does."""

    def __init__(self, handlers, messages: int = 3):
        super().__init__(handlers)
        self.messages = messages
        self.watches: list = []

    async def run(self, prompt, transcript, **kw):
        phase = self.sup.run.read_status().get("phase")
        if phase != "worker":
            return await super().run(prompt, transcript, **kw)
        self.calls["worker"] = self.calls.get("worker", 0) + 1
        watch = kw.get("spend_watch")
        self.watches.append(watch)
        (Path(self.sup.workspace) / "worker-file.txt").write_text(
            "edited before the cap\n")
        result = IterationResult(exit_code=0)
        result.duration_s = 5.0
        result.final_text = f"working\n{COMPLETE}"
        result.usage = {"input": 1, "output": 1, "totalTokens": 2, "costUSD": 0.0}
        for _ in range(self.messages):
            result.usage["costUSD"] = round(result.usage["costUSD"] + 0.4, 6)
            if watch is not None and watch.observe(result.usage["costUSD"]):
                result.spend_interrupted = True
                result.timed_out, result.interrupted = True, True
                result.exit_code, result.final_text = -9, ""
                break
        return result


def _drive(tmp_path, **cfg):
    root = tmp_path / "run"
    sup = _supervisor(root, {"planning": [_plan]}, models=dict(_MODELS), **cfg)
    sup.runner = _EditingRunner({"planning": [_plan]})
    sup.runner.sup = sup
    RunDir(root=root).update_status(state="starting")
    final = asyncio.run(asyncio.wait_for(sup._run_job_core(), 120))
    rows = [json.loads(x) for x in (root / "events.jsonl").read_text().splitlines()
            if x.strip()]
    return sup, final, json.loads((root / "status.json").read_text()), rows


def test_after_a_provider_interrupt_the_claim_is_discarded_the_edit_survives_and_the_run_ends_exhausted(
        tmp_path):
    sup, final, status, rows = _drive(
        tmp_path, spend_caps=_caps(overall={_AIGW: 1.0}), max_approaches=3)
    # B.2: the provider's overall cap ends the run at the next dispatch
    assert final == "exhausted", status
    assert status["exhaustedBudget"] == f"spend:{_AIGW}"
    assert sup.runner.calls["worker"] == 1
    # the engine built a watch for the iteration's provider only
    (watch,) = sup.runner.watches
    assert watch.provider == _AIGW and watch.hat == "worker"
    (interrupted,) = [e for e in rows if e["type"] == "spend.interrupted"]
    assert (interrupted["hat"], interrupted["level"], interrupted["cap"]) == (
        _AIGW, "overall", 1.0)
    assert interrupted["spend"] == pytest.approx(1.2)
    assert interrupted["overshoot"] == pytest.approx(0.2)
    (refused,) = [e for e in rows if e["type"] == "spend.exhausted"]
    assert refused["hat"] == _AIGW and refused["action"] == "exhausted"
    assert rows.index(interrupted) < rows.index(refused)
    # the claim was discarded: the task is not complete
    tasks = json.loads((sup.run.root / "tasks.json").read_text())["tasks"]
    assert [t["status"] for t in tasks] == ["in-progress"]
    # the edit made before the interrupt is still in the workspace
    assert (Path(sup.workspace) / "worker-file.txt").read_text() == (
        "edited before the cap\n")
    assert status["spend"]["providers"]["overall"][_AIGW] == pytest.approx(1.2)


def test_after_a_provider_interrupt_a_per_approach_cap_replans_and_keeps_the_edit(
        tmp_path):
    sup, final, status, rows = _drive(
        tmp_path, spend_caps=_caps(per_approach={_AIGW: 1.0}), max_approaches=2)
    interrupted = [e for e in rows if e["type"] == "spend.interrupted"]
    assert interrupted and interrupted[0]["hat"] == _AIGW
    assert interrupted[0]["level"] == "per_approach"
    first = next(e for e in rows if e["type"] == "spend.exhausted")
    assert (first["hat"], first["level"], first["action"]) == (
        _AIGW, "per_approach", "replan")
    assert final == "exhausted", status
    assert status["exhaustedBudget"] == f"spend:{_AIGW}:approach"
    assert (Path(sup.workspace) / "worker-file.txt").exists()


def test_the_engine_passes_no_watch_to_a_hat_on_a_provider_that_has_no_cap(tmp_path):
    sup, final, status, rows = _drive(
        tmp_path, spend_caps=_caps(overall={"anthropic": 50.0}), max_approaches=1,
        iterations=3)
    assert sup.runner.watches and all(
        w is None for w in sup.runner.watches)
    assert [e for e in rows if e["type"] == "spend.interrupted"] == []


def test_a_hat_with_no_cap_on_a_stream_is_still_held_only_by_its_own_provider():
    watch = spend_caps.SpendWatch(caps=_caps(overall={_AIGW: 1.0}),
                                  hat="review", provider="anthropic", prior={})
    assert watch.observe(50.0) is None and watch.crossed is None


_ROOT = Path(__file__).resolve().parent.parent.parent.parent


@pytest.mark.parametrize("doc", ["SPEC.md", "docs/solution-tech-spec.md"])
def test_the_spec_describes_the_provider_interrupt(doc):
    text = " ".join((_ROOT / doc).read_text().split())
    assert "provider interrupt" in text
    assert "`spend.interrupted`" in text
