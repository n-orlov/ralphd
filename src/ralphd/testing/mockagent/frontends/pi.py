"""The pi front-end: ``pi -p --mode json ...`` reads the prompt on stdin and writes pi's NDJSON
event stream (message_update, tool_execution_start/end, message_end) on stdout."""
from __future__ import annotations

import json
import sys

from .. import core, dsl, hats, observe, steps


class PiEmitter:
    def __init__(self, model: str | None):
        self.content: list[dict] = []
        self.usage = dict(steps.DEFAULT_USAGE)
        self.provider, self.model = "mock", model or "mockagent-1"
        self.calls = 0

    def out(self, obj: dict) -> None:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()

    def upd(self, ev: dict) -> None:
        self.out({"type": "message_update", "assistantMessageEvent": ev})

    def think(self, text: str) -> None:
        i = len(self.content)
        self.upd({"type": "thinking_start", "contentIndex": i})
        self.upd({"type": "thinking_delta", "contentIndex": i, "delta": text})
        self.upd({"type": "thinking_end", "contentIndex": i, "content": text})
        self.content.append({"type": "thinking", "thinking": text})

    def tool(self, name: str, args: dict, result: str, is_error: bool = False) -> None:
        self.calls += 1
        cid = f"call_{self.calls:04d}"
        i = len(self.content)
        call = {"type": "toolCall", "id": cid, "name": name, "arguments": args}
        self.upd({"type": "toolcall_start", "contentIndex": i})
        self.upd({"type": "toolcall_delta", "contentIndex": i, "delta": json.dumps(args)})
        self.upd({"type": "toolcall_end", "contentIndex": i, "toolCall": call})
        self.out({"type": "tool_execution_start", "toolCallId": cid, "toolName": name,
                  "args": args})
        self.out({"type": "tool_execution_end", "toolCallId": cid, "toolName": name,
                  "result": result, "isError": is_error})
        self.content.append(call)

    def final(self, text: str, payload: dict | None) -> None:
        if payload is not None:
            text = (text + "\n" if text else "") + json.dumps(payload)
        u = self.usage
        usage = {"input": int(u["input_tokens"]), "output": int(u["output_tokens"]),
                 "cacheRead": int(u["cache_read_tokens"]),
                 "cacheWrite": int(u["cache_write_tokens"]),
                 "totalTokens": int(u["input_tokens"]) + int(u["output_tokens"]),
                 "cost": {"total": float(u["cost_usd"])}}
        msg = {"role": "assistant", "content": [*self.content, {"type": "text", "text": text}],
               "usage": usage, "provider": self.provider, "model": self.model}
        self.out({"type": "message_end", "message": msg})

    def finish(self, code: int) -> None:
        pass


def model_from_argv(argv: list[str]) -> str | None:
    for i, a in enumerate(argv):
        if a == "--model" and i + 1 < len(argv):
            return argv[i + 1].split("/", 1)[-1]
        if a.startswith("--model="):
            return a.split("=", 1)[1].split("/", 1)[-1]
    return None


def main(argv: list[str]) -> int:
    prompt = sys.stdin.read()
    ctx = core.Context(prompt, argv, "pi")
    scenario, path = dsl.load_from_env()
    observe.record(ctx, path)
    chosen = scenario.steps_for(ctx.hat, ctx.visit) or hats.default_steps(ctx.hat)
    return steps.execute(ctx, chosen, PiEmitter(scenario.model or model_from_argv(argv)))
