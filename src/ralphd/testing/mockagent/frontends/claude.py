"""The Claude Code front-end: the stream-json control protocol that ``claude_agent_sdk.query()``
drives (the engine's claude-code harness runs the SDK unmodified against this, with
``RALPHD_CLAUDE_CLI_PATH`` pointing at a launcher for it).

Wire shape:

  * ``-v``/``--version`` prints ``2.1.330 (Claude Code)``
  * stdin: a control_request ``initialize`` (answered), then the first ``user`` message is the
    prompt. SDK MCP servers named in ``--mcp-config`` get the initialize / initialized /
    tools/list handshake over ``mcp_message`` control_requests (the tools are never called)
  * stdout: ``system/init``; one ``assistant`` frame per thinking / tool_use / text block, a
    ``user`` tool_result after each tool_use; one ``result`` frame
  * then stdin is drained to EOF (30 s bound); exit 1 iff the result ``is_error``
"""
from __future__ import annotations

import itertools
import json
import os
import queue
import sys
import threading
import time
import uuid

from .. import core, dsl, hats, observe, steps

VERSION = os.environ.get("MOCKAGENT_CLAUDE_VERSION", "2.1.330")


def argval(argv: list[str], flag: str) -> str | None:
    for i, x in enumerate(argv):
        if x == flag and i + 1 < len(argv):
            return argv[i + 1]
        if x.startswith(flag + "="):
            return x.split("=", 1)[1]
    return None


class Wire:
    """stdin reader (control protocol) and stdout writer."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.pending: dict[str, queue.Queue] = {}
        self.inbox: queue.Queue = queue.Queue()
        threading.Thread(target=self._reader, daemon=True).start()

    def emit(self, obj: dict) -> None:
        with self.lock:
            sys.stdout.write(json.dumps(obj) + "\n")
            sys.stdout.flush()

    def _reader(self) -> None:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                m = json.loads(line)
            except ValueError:
                continue
            t = m.get("type")
            if t == "control_response":
                q = self.pending.pop(m["response"].get("request_id"), None)
                if q:
                    q.put(m["response"])
            elif t == "control_request":
                body: dict = {}
                if m["request"].get("subtype") == "initialize":
                    body = {"commands": [], "agents": [], "output_style": "default",
                            "models": [], "pid": os.getpid()}
                self.emit({"type": "control_response", "response": {
                    "subtype": "success", "request_id": m["request_id"], "response": body}})
            elif t == "user":
                self.inbox.put(m)
        self.inbox.put(None)

    def mcp(self, server: str, message: dict) -> dict:
        rid = str(uuid.uuid4())
        q: queue.Queue = queue.Queue()
        self.pending[rid] = q
        self.emit({"type": "control_request", "request_id": rid, "request": {
            "subtype": "mcp_message", "server_name": server, "message": message}})
        r = q.get(timeout=30)
        if r.get("subtype") == "error":
            raise RuntimeError(r.get("error"))
        return r["response"]["mcp_response"]

    def drain(self, bound: float = 30.0) -> None:
        deadline = time.monotonic() + bound
        while time.monotonic() < deadline:
            try:
                if self.inbox.get(timeout=max(0.1, deadline - time.monotonic())) is None:
                    return
            except queue.Empty:
                return


class ClaudeEmitter:
    """The step emitter ``steps.execute`` drives, rendered as stream-json frames."""

    def __init__(self, wire: Wire, model: str, session: str):
        self.w, self.model, self.sid = wire, model, session
        self.usage = dict(steps.DEFAULT_USAGE)
        self.msg_ids = itertools.count(1)
        self.turns = 0
        self.last_text = ""
        self.is_error = False

    def _wire_usage(self) -> dict:
        u = self.usage
        return {"input_tokens": int(u["input_tokens"]), "output_tokens": int(u["output_tokens"]),
                "cache_read_input_tokens": int(u["cache_read_tokens"]),
                "cache_creation_input_tokens": int(u["cache_write_tokens"])}

    def _assistant(self, blocks: list[dict]) -> None:
        self.turns += 1
        self.w.emit({"type": "assistant", "message": {
            "model": self.model, "id": f"msg_{next(self.msg_ids)}", "type": "message",
            "role": "assistant", "content": blocks, "stop_reason": None,
            "usage": self._wire_usage()},
            "parent_tool_use_id": None, "session_id": self.sid, "uuid": str(uuid.uuid4())})

    def think(self, text: str) -> None:
        self._assistant([{"type": "thinking", "thinking": text, "signature": "mockagent"}])

    def tool(self, name: str, args: dict, result: str, is_error: bool = False) -> None:
        tid = "toolu_" + uuid.uuid4().hex[:20]
        cc_name = {"bash": "Bash", "write": "Write", "read": "Read", "edit": "Edit"}.get(
            name, name)
        self._assistant([{"type": "tool_use", "id": tid, "name": cc_name, "input": args}])
        self.w.emit({"type": "user", "message": {"role": "user", "content": [{
            "type": "tool_result", "tool_use_id": tid, "content": result,
            "is_error": is_error}]}, "parent_tool_use_id": None, "session_id": self.sid,
            "uuid": str(uuid.uuid4())})

    def final(self, text: str, payload: dict | None) -> None:
        """The assistant's text turn. The result frame follows when the steps end (so a ``hang``
        after its text sends traffic but never a result, and a ``fail`` gets one error
        result)."""
        if payload is not None:
            text = (text + "\n" if text else "") + json.dumps(payload)
        self._assistant([{"type": "text", "text": text}])
        self.last_text = text

    def finish(self, code: int) -> None:
        u = self._wire_usage()
        cost = float(self.usage["cost_usd"])
        self.w.emit({"type": "result", "subtype": "success", "is_error": bool(code),
                     "duration_ms": 1, "duration_api_ms": 1, "num_turns": self.turns,
                     "session_id": self.sid, "result": self.last_text,
                     "stop_reason": "end_turn", "total_cost_usd": cost, "usage": u,
                     "modelUsage": {self.model: {
                         "inputTokens": u["input_tokens"], "outputTokens": u["output_tokens"],
                         "cacheReadInputTokens": u["cache_read_input_tokens"],
                         "cacheCreationInputTokens": u["cache_creation_input_tokens"],
                         "webSearchRequests": 0, "costUSD": cost,
                         "contextWindow": 1000000, "maxOutputTokens": 128000,
                         "costBasis": "list"}},
                     "permission_denials": [], "api_error_status": None,
                     "terminal_reason": "completed", "uuid": str(uuid.uuid4())})
        self.is_error = bool(code)


def main(argv: list[str]) -> int:
    if "-v" in argv or "--version" in argv:
        print(f"{VERSION} (Claude Code)")
        return 0
    wire = Wire()
    servers: dict = {}
    cfg = argval(argv, "--mcp-config")
    if cfg:
        try:
            servers = json.loads(cfg).get("mcpServers", {})
        except ValueError:
            servers = {}
    sdk_tools: list[str] = []
    ids = itertools.count()
    for name, c in servers.items():
        if c.get("type") != "sdk":
            continue
        wire.mcp(name, {"jsonrpc": "2.0", "id": next(ids), "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "claude-code", "version": VERSION}}})
        wire.mcp(name, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        lst = wire.mcp(name, {"jsonrpc": "2.0", "id": next(ids), "method": "tools/list"})
        sdk_tools += [f"mcp__{name}__{t['name']}" for t in lst["result"]["tools"]]
    first = wire.inbox.get()
    if first is None:
        return 0
    content = first["message"]["content"]
    prompt = content if isinstance(content, str) else "\n".join(
        b.get("text", "") for b in content if isinstance(b, dict))

    ctx = core.Context(prompt, argv, "claude")
    scenario, path = dsl.load_from_env()
    observe.record(ctx, path)
    model = scenario.model or argval(argv, "--model") or "claude-sonnet-5-5"
    sid = str(uuid.uuid4())
    tools = [t for t in (argval(argv, "--tools") or "").split(",") if t]
    wire.emit({"type": "system", "subtype": "init", "cwd": os.getcwd(), "session_id": sid,
               "tools": tools + sdk_tools,
               "mcp_servers": [{"name": n, "status": "connected", "source": "sdk"}
                               for n in servers],
               "model": model,
               "permissionMode": argval(argv, "--permission-mode") or "default",
               "apiKeySource": "none", "claude_code_version": VERSION,
               "uuid": str(uuid.uuid4())})
    em = ClaudeEmitter(wire, model, sid)
    chosen = scenario.steps_for(ctx.hat, ctx.visit) or hats.default_steps(ctx.hat)
    rc = steps.execute(ctx, chosen, em)
    wire.drain()
    return rc if rc else (1 if em.is_error else 0)
