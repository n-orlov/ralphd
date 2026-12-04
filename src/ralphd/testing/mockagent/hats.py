"""The ten hats, answered natively: which hat a prompt addresses, the default steps for it,
and the contract payload its ``claim`` step produces. Nothing here delegates to a stub program.

The role markers are the lines the engine writes into each hat's prompt; the router's two
questions carry no role line and are told apart by their opening sentence, and so is the brief
hat's summariser request (checked first: the PRD it carries may quote any role line)."""
from __future__ import annotations

import ast
import json
import os
import re

from .dsl import Step

ROLE_MARKERS = (
    ("Role: Planner", "planning"),
    ("Role: Peer plan review", "plan_review"),
    ("Role: Worker", "worker"),
    ("Role: Steer", "steer"),
    ("Role: Reviewer", "review"),
    ("Role: Peer verdict gate (BLIND)", "verdict_gate"),
    ("Role: Verifier", "verify"),
    ("Role: Reflector", "reflect"),
)
ROUTER_EDGE_MARKER = "has more than one legal next step"
ROUTER_TASK_MARKER = "has more than one runnable candidate"
BRIEF_MARKER = "You compress a software requirements document"
# The brief hat's canned answer: the five sections the summariser prompt asks for, well over
# the engine's 100-word floor, and no role line of any hat.
BRIEF_TEXT = """### Goal
The mockagent PRD asks for a small plan of two tasks to be implemented and verified, so the
engine can walk every hat it reaches on the default path. This brief is canned by mockagent.
### Scope and non-goals
- In: the tasks the planner proposes, each worked once and checked once.
- Out: anything the PRD does not name; no network, no real model.
### Requirement map
- R1: the first task, "task 1", meets "criteria 1".
- R2: the second task, "task 2", meets "criteria 2".
### Cross-cutting rules and invariants
- Every task is done the way its requirement means it, not only its literal criterion.
- The full PRD wins over this brief wherever the two disagree.
- Operator steering outranks both the PRD and this brief.
### How the pieces fit
- R2 builds on R1: a narrow fix to the first task must not break the second one.
- Review reads the whole PRD, so a task that passes alone can still be rejected there.
"""

DEFAULT_TASKS = [
    {"id": "001", "title": "task 1", "successCriteria": "criteria 1"},
    {"id": "002", "title": "task 2", "successCriteria": "criteria 2"},
]


def detect_hat(prompt: str) -> str | None:
    if BRIEF_MARKER in prompt:
        return "brief"
    for marker, hat in ROLE_MARKERS:
        if marker in prompt:
            return hat
    if ROUTER_EDGE_MARKER in prompt or ROUTER_TASK_MARKER in prompt:
        return "router"
    return None


def assigned_task_id(prompt: str) -> str | None:
    """The `- **id**: X` line of the engine's task section (worker and verify prompts)."""
    for line in prompt.splitlines():
        line = line.strip()
        if line.startswith("- **id**:"):
            return line.split(":", 1)[1].strip()
    return None


def default_steps(hat: str | None) -> list[Step]:
    """What a hat does when the scenario names no steps for it: the contract's happy answer."""
    return [Step("claim", None)] if hat else []


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as fh:
        fh.write(text)


def _findings(ctx, stem: str, arg: dict) -> dict:
    """A rejection's findings files: the markdown the payload points at and a JSON sidecar."""
    findings = arg.pop("findings", None) or [arg.get("reason") or "rejected"]
    _write(os.path.join(ctx.run_dir, f"{stem}-findings.md"),
           "".join(f"- {f}\n" for f in findings))
    _write(os.path.join(ctx.run_dir, f"{stem}-findings.json"), json.dumps([{
        "severity": "blocking", "curable": False,
        "clause": "mockagent scenario clause", "evidence": str(f)} for f in findings]))
    arg.setdefault("reason", str(findings[0]))
    arg["findings_path"] = f"{stem}-findings.md"
    return arg


def _router(ctx, arg) -> tuple[str, dict]:
    if ROUTER_TASK_MARKER in ctx.prompt:
        m = re.search(r"deterministic pick \(.*?\) is ('[^']*'|\"[^\"]*\")", ctx.prompt)
        pick = ast.literal_eval(m.group(1)) if m else ""
        payload = {"candidate_id": pick, "reason": "mockagent: the deterministic pick"}
    else:
        m = re.search(r"Legal options: (\[.*?\])", ctx.prompt)
        options = ast.literal_eval(m.group(1)) if m else []
        payload = {"next_step": options[0] if options else ""}
    if isinstance(arg, dict):
        payload.update(arg)
    return "", payload     # the router is asked for one JSON object and nothing else


def claim(ctx, arg) -> tuple[str, dict | None]:
    """(final text, contract JSON or None) for this hat's ``claim`` step. ``arg`` is a mapping
    merged over the hat's default payload (a string is the hat's ``verdict``)."""
    arg = ctx.fmt(arg)
    if isinstance(arg, str):
        arg = {"verdict": arg}
    arg = dict(arg) if isinstance(arg, dict) else {}
    hat = ctx.hat
    if hat == "planning":
        tasks = arg.pop("tasks", None) or DEFAULT_TASKS
        goal = arg.pop("goal", "mockagent goal")
        _write(os.path.join(ctx.run_dir, "plan-proposal.json"),
               json.dumps({"version": 1, "goal": goal, "tasks": tasks}))
        return "planning done", {"proposal_path": "plan-proposal.json",
                                 "summary": "planning done", **arg}
    if hat == "plan_review":
        payload = {"verdict": "approved", **arg}
        return ("the plan looks sound" if payload["verdict"] == "approved"
                else "the plan needs another pass"), payload
    if hat == "worker":
        if ctx.task_id is None:
            done = ("completed", "validated", "skipped")
            if all(t.get("status") in done for t in ctx.tasks()):
                return "everything finished", {"verdict": "plan_complete"}
            return "nothing assigned and something is blocked", None
        payload = {"verdict": "complete", **arg, "task_id": ctx.task_id}
        return f"{payload['verdict']} {ctx.task_id}", payload
    if hat == "steer":
        return "steering settled", {"settled": True, **arg}
    if hat == "review":
        payload = {"verdict": "verified", **arg}
        if payload["verdict"] == "rejected":
            payload = _findings(ctx, "review", payload)
        return ("all requirements hold" if payload["verdict"] == "verified"
                else "requirements unmet"), payload
    if hat == "verdict_gate":
        payload = {"verdict": "verified", **arg}
        if payload["verdict"] == "rejected":
            payload = _findings(ctx, "verdict-gate", payload)
        return ("the second opinion agrees" if payload["verdict"] == "verified"
                else "the second opinion disagrees"), payload
    if hat == "verify":
        payload = {"task_id": ctx.task_id or "", "verdict": "verified", **arg}
        if payload["verdict"] == "rejected":
            payload.setdefault("reason", "mockagent: deliberate rejection")
        return f"task {payload['task_id']}: {payload['verdict']}", payload
    if hat == "reflect":
        base = os.path.join(ctx.run_dir, "artifacts", "reflection")
        _write(os.path.join(base, "report.md"), "# Reflection report\n\nWritten by mockagent.\n")
        _write(os.path.join(base, "suggestions.diff"),
               "--- a/src/ralphd/prompts/worker.md\n+++ b/src/ralphd/prompts/worker.md\n"
               "@@ -1,1 +1,1 @@\n-# Role: Worker\n+# Role: Worker (mockagent tweak)\n")
        return "reflection complete", {"report_written": True, "suggestions_written": True,
                                       **arg}
    if hat == "router":
        return _router(ctx, arg)
    if hat == "brief":
        # plain Markdown, no contract payload; a string arg replaces the canned brief
        return (arg.get("verdict") or BRIEF_TEXT), None
    return "done", None     # a prompt that names no hat (a contract re-ask): no payload
