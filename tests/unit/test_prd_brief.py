"""v0.40.2: the PRD brief (`engine/prd_brief.py`) and the `brief` hat's
resolution (`JobConfig.model_for`/`harness_for`/`bundle_for`).

`ensure_brief` is driven with a fake `ask` coroutine and a list for the event
sink, so every outcome is observable without an engine: a cache hit asks
nothing, a changed PRD asks again, an exception / empty / short answer fails
open (meta `status: failed`, a `prd_brief.failed` event, no brief) and is never
asked twice for the same hash, a retryable `BriefCallFailed` is asked again up
to `MAX_RETRYABLE_ATTEMPTS` times, and a re-raised exception type propagates.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from ralphd.engine import prd_brief
from ralphd.engine.config import MODEL_HATS, JobConfig
from tests.covers import covers

pytestmark = covers("SPEC §4.8")

GOOD = ("### Goal\nBuild the thing.\n### Requirement map\n- R1: it works.\n"
        + "word " * 120)
NOW = "2026-01-01T00:00:00Z"


class _Asker:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.prompts: list[str] = []

    async def __call__(self, prompt):
        self.prompts.append(prompt)
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer, {}


def _ensure(root, prd, ask, events, attempted, **kw):
    return asyncio.run(prd_brief.ensure_brief(
        root, prd, template="TEMPLATE\n---\n", ask=ask, model="m/brief",
        emit=lambda t, **d: events.append((t, d)), attempts=attempted,
        now=lambda: NOW, **kw))


@pytest.fixture
def run(tmp_path):
    prd = tmp_path / "prd.md"
    prd.write_text("# PRD\nR1: it works.\n")
    return tmp_path, prd


def test_a_good_answer_is_cached_and_a_second_call_asks_nothing(run):
    root, prd = run
    ask, events, attempted = _Asker(GOOD), [], {}
    assert _ensure(root, prd, ask, events, attempted) == GOOD.strip()
    assert ask.prompts == ["TEMPLATE\n---\n# PRD\nR1: it works.\n"]
    meta = json.loads((root / prd_brief.META_FILE).read_text())
    assert meta["status"] == "ok" and meta["model"] == "m/brief"
    assert meta["sha256"] == prd_brief.file_sha256(prd) and meta["ts"] == NOW
    assert (root / prd_brief.BRIEF_FILE).read_text() == GOOD.strip() + "\n"
    assert [t for t, _ in events] == ["prd_brief.generated"]
    assert events[0][1]["words"] == prd_brief.word_count(GOOD)
    # a cache hit -- even in a fresh process (no attempts spent) -- asks nothing
    assert _ensure(root, prd, ask, events, {}) == GOOD.strip()
    assert len(ask.prompts) == 1 and len(events) == 1


def test_a_changed_prd_regenerates(run):
    root, prd = run
    ask, events, attempted = _Asker(GOOD, GOOD + " more"), [], {}
    _ensure(root, prd, ask, events, attempted)
    prd.write_text("# PRD\nR1: it works.\n\n# Previous attempt history\nA1 failed.\n")
    assert _ensure(root, prd, ask, events, attempted) == (GOOD + " more").strip()
    assert len(ask.prompts) == 2 and "Previous attempt history" in ask.prompts[1]
    assert json.loads((root / prd_brief.META_FILE).read_text())["sha256"] == \
        prd_brief.file_sha256(prd)


@pytest.mark.parametrize("answer,reason", [
    (RuntimeError("boom"), "RuntimeError: boom"),
    ("", "empty answer"),
    ("   \n", "empty answer"),
    ("### Goal\ntoo short", "answer too short (4 words"),
], ids=["exception", "empty", "blank", "short"])
def test_a_failed_generation_fails_open_and_is_not_retried(run, answer, reason):
    root, prd = run
    ask, events, attempted = _Asker(answer), [], {}
    assert _ensure(root, prd, ask, events, attempted) is None
    meta = json.loads((root / prd_brief.META_FILE).read_text())
    assert meta["status"] == "failed" and meta["reason"].startswith(reason)
    assert not (root / prd_brief.BRIEF_FILE).exists()
    assert [t for t, _ in events] == ["prd_brief.failed"]
    # the same hash in the same process is never asked again
    assert _ensure(root, prd, ask, events, attempted) is None
    assert len(ask.prompts) == 1 and len(events) == 1
    # a failed record is not a cache hit: a new process tries once more
    ask.answers.append(GOOD)
    assert _ensure(root, prd, ask, events, {}) == GOOD.strip()


def test_a_non_retryable_call_failure_is_one_attempt(run):
    root, prd = run
    ask, events, attempts = _Asker(
        prd_brief.BriefCallFailed("timed out", retryable=False)), [], {}
    assert _ensure(root, prd, ask, events, attempts) is None
    meta = json.loads((root / prd_brief.META_FILE).read_text())
    assert meta["reason"] == "timed out" and meta["retryable"] is False
    assert events[0][1]["retryable"] is False
    assert _ensure(root, prd, ask, events, attempts) is None
    assert len(ask.prompts) == 1


def test_a_retryable_call_failure_is_asked_again_up_to_the_cap(run):
    root, prd = run
    fault = prd_brief.BriefCallFailed("no model traffic", retryable=True)
    cap = prd_brief.MAX_RETRYABLE_ATTEMPTS
    ask, events, attempts = _Asker(*([fault] * cap)), [], {}
    for _ in range(cap + 2):
        assert _ensure(root, prd, ask, events, attempts) is None
    assert len(ask.prompts) == cap
    # every failure but the last says this process will ask again
    assert [d["retryable"] for _, d in events] == [True] * (cap - 1) + [False]
    assert json.loads((root / prd_brief.META_FILE).read_text())["retryable"] is False


def test_a_retry_after_a_transient_fault_can_succeed(run):
    root, prd = run
    ask, events, attempts = _Asker(
        prd_brief.BriefCallFailed("connection refused", retryable=True),
        GOOD), [], {}
    assert _ensure(root, prd, ask, events, attempts) is None
    assert _ensure(root, prd, ask, events, attempts) == GOOD.strip()
    assert [t for t, _ in events] == ["prd_brief.failed", "prd_brief.generated"]


def test_a_reraised_exception_type_propagates_and_writes_nothing(run):
    root, prd = run

    class _Cap(BaseException):
        pass

    with pytest.raises(_Cap):
        _ensure(root, prd, _Asker(_Cap()), [], {}, reraise=(_Cap,))
    assert not (root / prd_brief.META_FILE).exists()


def test_no_prd_means_no_call(tmp_path):
    ask, events = _Asker(), []
    assert _ensure(tmp_path, None, ask, events, {}) is None
    assert _ensure(tmp_path, tmp_path / "absent.md", ask, events, {}) is None
    assert ask.prompts == [] and events == []


def test_a_fenced_answer_is_unwrapped():
    assert prd_brief.clean_answer("```markdown\n### Goal\nx\n```") == "### Goal\nx"
    assert prd_brief.clean_answer(None) == ""


def test_the_section_demotes_headings_and_differs_per_hat():
    brief = "### Goal\nx\n```\n### kept\n```\n#### deeper"
    worker = prd_brief.render_section("worker", brief)
    assert worker.startswith("\n\n## The big picture: PRD brief\n\n")
    assert prd_brief.WORKER_INSTRUCTIONS in worker
    assert "\n### PRD brief\n\n#### Goal\nx\n```\n### kept\n```\n#### deeper\n" in worker
    assert prd_brief.VERIFY_INSTRUCTIONS in prd_brief.render_section("verify", brief)
    assert prd_brief.STEER_INSTRUCTIONS in prd_brief.render_section("steer", brief)
    for phase in ("planning", "review", "plan_review", "verdict_gate", "reflect",
                  "router"):
        assert prd_brief.render_section(phase, brief) == ""
    assert prd_brief.render_section("worker", None) == ""
    assert prd_brief.BRIEF_PHASES == frozenset(prd_brief.INSTRUCTIONS)


# -------------------------------------------------- the brief hat's resolution

def test_brief_is_a_model_hat():
    assert "brief" in MODEL_HATS
    assert JobConfig().prd_brief is True
    assert JobConfig().brief_timeout_s == 300.0


@pytest.mark.parametrize("kw,expected", [
    (dict(brief_model="b-model", model_overrides={"brief": "b-table",
          "router": "r-table"}, router_model="r-model"), "b-model"),
    (dict(model_overrides={"brief": "b-table", "router": "r-table"},
          router_model="r-model"), "b-table"),
    (dict(model_overrides={"router": "r-table"}, router_model="r-model"), "r-model"),
    (dict(model_overrides={"router": "r-table"}), "r-table"),
    (dict(model_tiers={"worker": {"trivial": "w-trivial"}}), "w-trivial"),
    ({}, "bare"),
])
def test_the_brief_model_falls_back_to_the_routers_resolution(kw, expected):
    assert JobConfig(model="bare", **kw).model_for("brief") == expected


def test_the_brief_harness_and_thinking_fall_back_to_the_routers():
    cfg = JobConfig(harnesses={"router": "codex"},
                    thinking_overrides={"router": "low"})
    assert cfg.harness_for("brief") == "codex"
    assert cfg.bundle_for("brief") == cfg.bundle_for("router")
    cfg = JobConfig(harnesses={"router": "codex", "brief": "claude-code"},
                    thinking_overrides={"router": "low", "brief": "high"})
    assert cfg.harness_for("brief") == "claude-code"
    assert cfg.bundle_for("brief").thinking == "high"
    assert JobConfig().harness_for("brief") == JobConfig().harness_for("router")


def test_the_env_overrides_the_brief_knobs(tmp_path, monkeypatch):
    (tmp_path / "job.yaml").write_text("run_id: x\nprd_brief: false\n")
    monkeypatch.setenv("RALPHD_BRIEF_MODEL", "env/brief")
    monkeypatch.setenv("RALPHD_BRIEF_TIMEOUT_S", "12.5")
    cfg = JobConfig.load(tmp_path / "job.yaml")
    assert (cfg.brief_model, cfg.brief_timeout_s, cfg.prd_brief) == \
        ("env/brief", 12.5, False)
    eff = cfg.effective()
    assert eff["model"]["briefModel"] == "env/brief"
    assert eff["budgets"]["briefTimeoutS"] == 12.5
    assert eff["flags"]["prdBrief"] is False


def test_the_route_check_covers_the_brief_hat(tmp_path):
    from ralphd.engine.llm import UnroutableHatModel, check_hat_routes
    agent = tmp_path / ".pi" / "agent"
    agent.mkdir(parents=True)
    (agent / "models.json").write_text(json.dumps({"providers": {"good": {}}}))
    check_hat_routes(JobConfig(model="good/m", brief_model="good/b"), home=tmp_path)
    with pytest.raises(UnroutableHatModel, match="hat 'brief'"):
        check_hat_routes(JobConfig(model="good/m", brief_model="typo/b"), home=tmp_path)
    # with no entry of its own it checks the router's ref
    with pytest.raises(UnroutableHatModel, match="hat 'router'"):
        check_hat_routes(JobConfig(model="good/m", router_model="typo/r"), home=tmp_path)
