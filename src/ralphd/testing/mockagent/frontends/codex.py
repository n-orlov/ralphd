"""The codex front-end: ``codex exec --json`` reads the prompt on stdin and writes the NDJSON
event stream (thread.started, turn.started, item.started/completed, turn.completed/failed).
Exit 0 after ``turn.completed``, 1 after ``turn.failed``."""
from __future__ import annotations

import json
import os
import sys

from .. import core, dsl, hats, observe, steps

VERSION = os.environ.get("MOCKAGENT_CODEX_VERSION", "0.156.1")


class CodexEmitter:
    def __init__(self) -> None:
        self.usage = dict(steps.DEFAULT_USAGE)
        self.ids = iter(range(1, 100000))
        self.started = False

    def out(self, obj: dict) -> None:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()

    def _start(self) -> None:
        if not self.started:
            self.started = True
            self.out({"type": "thread.started", "thread_id": "mockagent-thread"})
            self.out({"type": "turn.started"})

    def _id(self) -> str:
        return f"item_{next(self.ids)}"

    def think(self, text: str) -> None:
        self._start()
        self.out({"type": "item.completed",
                  "item": {"id": self._id(), "type": "reasoning", "text": text}})

    def tool(self, name: str, args: dict, result: str, is_error: bool = False) -> None:
        self._start()
        iid = self._id()
        if name == "bash":
            item = {"id": iid, "type": "command_execution",
                    "command": str(args.get("command", "")), "aggregated_output": "",
                    "exit_code": None, "status": "in_progress"}
            done = {**item, "aggregated_output": result, "exit_code": 1 if is_error else 0,
                    "status": "failed" if is_error else "completed"}
        elif name == "write":
            item = None
            done = {"id": iid, "type": "file_change", "status": "completed",
                    "changes": [{"path": str(args.get("path", "")), "kind": "update"}]}
        else:
            item = {"id": iid, "type": "mcp_tool_call", "server": "mockagent", "tool": name,
                    "arguments": args, "result": None, "error": None,
                    "status": "in_progress"}
            done = {**item, "status": "failed" if is_error else "completed",
                    "result": {"content": [{"type": "text", "text": result}],
                               "structured_content": None}}
        if item is not None:
            self.out({"type": "item.started", "item": item})
        self.out({"type": "item.completed", "item": done})

    def final(self, text: str, payload: dict | None) -> None:
        self._start()
        if payload is not None:
            text = (text + "\n" if text else "") + json.dumps(payload)
        self.out({"type": "item.completed",
                  "item": {"id": self._id(), "type": "agent_message", "text": text}})

    def finish(self, code: int) -> None:
        self._start()
        if code:
            self.out({"type": "turn.failed", "error": {"message": "mockagent: deliberate failure"}})
            return
        u = self.usage
        self.out({"type": "turn.completed", "usage": {
            "input_tokens": int(u["input_tokens"]),
            "cached_input_tokens": int(u["cache_read_tokens"]),
            "cache_write_input_tokens": int(u["cache_write_tokens"]),
            "output_tokens": int(u["output_tokens"]), "reasoning_output_tokens": 0}})


def main(argv: list[str]) -> int:
    if "--version" in argv or "-V" in argv:
        print(f"codex-cli {VERSION}")
        return 0
    prompt = sys.stdin.read()
    ctx = core.Context(prompt, argv, "codex")
    scenario, path = dsl.load_from_env()
    observe.record(ctx, path)
    chosen = scenario.steps_for(ctx.hat, ctx.visit) or hats.default_steps(ctx.hat)
    return steps.execute(ctx, chosen, CodexEmitter())
