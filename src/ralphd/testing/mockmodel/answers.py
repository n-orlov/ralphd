"""What the model says: a scenario's steps for the hat the prompt addresses, reduced to the
parts a model reply can carry (reasoning, final text, usage, a deliberate failure).

Steps that are an agent's own side effects (``tool_call``, ``file_edit``, ``hang``,
``ignore_signal``) are not a model's business and are skipped."""
from __future__ import annotations

import json
import tempfile
import threading
from dataclasses import dataclass, field

from ..mockagent import dsl, hats
from ..mockagent.steps import DEFAULT_USAGE


@dataclass
class Answer:
    hat: str | None = None
    thinking: list[str] = field(default_factory=list)
    text: str = ""
    usage: dict = field(default_factory=lambda: dict(DEFAULT_USAGE))
    fail: dict | None = None     # {"status": int, "text": str} when the scenario fails the call


class _Ctx:
    """The slice of ``mockagent.core.Context`` that ``hats.claim`` reads."""

    def __init__(self, prompt: str, hat: str | None, visit: int, scratch: str, run_id: str):
        self.prompt = prompt
        self.hat = hat
        self.visit = visit
        self.task_id = hats.assigned_task_id(prompt)
        self.run_dir = scratch       # claim side files (plan-proposal.json) land here
        self.workspace = scratch
        self.run_id = run_id

    def fmt(self, value):
        from ..mockagent.core import Context
        return Context.fmt(self, value)  # type: ignore[arg-type]

    def tasks(self) -> list[dict]:
        return []


class Answerer:
    def __init__(self, scenario: dsl.Scenario | None = None, scratch: str | None = None):
        self.scenario = scenario or dsl.Scenario(name="default")
        self.scratch = scratch or tempfile.mkdtemp(prefix="mockmodel-")
        self.visits: dict[str, int] = {}
        self._lock = threading.Lock()

    def answer(self, prompt: str) -> Answer:
        hat = hats.detect_hat(prompt)
        with self._lock:
            key = str(hat)
            self.visits[key] = self.visits.get(key, 0) + 1
            visit = self.visits[key]
        ctx = _Ctx(prompt, hat, visit, self.scratch, self.scenario.name)
        chosen = self.scenario.steps_for(hat, visit)
        if chosen is None:
            chosen = hats.default_steps(hat)
        out = Answer(hat=hat)
        if self.scenario.model is not None:
            out.usage["model"] = self.scenario.model
        for st in chosen:
            a = ctx.fmt(st.arg)
            if st.kind == "think":
                out.thinking.append(str(a))
            elif st.kind == "emit_usage":
                out.usage.update(a or {})
            elif st.kind == "claim":
                text, payload = hats.claim(ctx, st.arg)
                out.text = (text + "\n" if text and payload is not None else text)
                if payload is not None:
                    out.text += json.dumps(payload)
            elif st.kind == "fail":
                a = a if isinstance(a, dict) else {}
                out.fail = {"status": 500,
                            "text": str(a.get("text", "mockmodel: deliberate failure"))}
                return out
        if not out.text:
            out.text = "done"
        return out
