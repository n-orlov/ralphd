"""Run a scenario's steps through an emitter. The emitter renders them in one front-end's wire
protocol; this module knows no wire format.

Emitter interface: ``think(text)``, ``tool(name, args, result, is_error)``,
``final(text, payload)``, ``usage`` (a dict of neutral keys, see ``DEFAULT_USAGE``) and
``finish(code)`` (called once, after the last step, with the exit code)."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import time

from . import hats, observe

# The neutral usage keys `emit_usage` merges into; each front-end maps them onto its own shape.
DEFAULT_USAGE = {"input_tokens": 100, "output_tokens": 10, "cache_read_tokens": 0,
                 "cache_write_tokens": 0, "cost_usd": 0.01}
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


def run_shell(ctx, command: str, timeout: float = 60) -> tuple[str, bool]:
    proc = subprocess.run(command, shell=True, cwd=ctx.workspace, capture_output=True,
                          text=True, timeout=timeout)
    return (proc.stdout + proc.stderr)[-4000:], proc.returncode != 0


def apply_file_edit(ctx, arg: dict) -> tuple[str, dict]:
    arg = ctx.fmt(arg)
    path = os.path.join(ctx.workspace, arg["path"])
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a" if arg.get("append") else "w") as fh:
        fh.write(arg.get("content", ""))
    result = f"wrote {arg['path']}"
    if arg.get("commit"):
        out, err = run_shell(ctx, f"git add -A && git commit -q -m {json.dumps(arg['commit'])}")
        result += f"; commit {'failed: ' + out if err else 'ok'}"
    if arg.get("push"):
        out, err = run_shell(ctx, "git push -q origin HEAD")
        result += f"; push {'failed: ' + out if err else 'ok'}"
    return result, {"path": arg["path"]}


def hang(ignore: bool) -> None:
    """Sleep forever. SIGINT, SIGTERM and SIGHUP end it (exit 130) unless ``ignore_signal`` ran
    before: the dispositions are set here, not inherited (a runner starts its children with
    SIGINT ignored)."""
    for sig in SIGNALS:
        signal.signal(sig, signal.SIG_IGN if ignore else (lambda *_: os._exit(130)))
    while True:
        time.sleep(3600)


def execute(ctx, steps, em) -> int:
    """Run ``steps``; return the exit code. A ``fail`` step ends the run non-zero, a ``hang``
    never returns."""
    ignore = False
    claimed = False
    for st in steps:
        a = ctx.fmt(st.arg)
        if st.kind == "think":
            em.think(str(a))
        elif st.kind == "tool_call":
            a = dict(a or {})
            name, args = a.get("name", "bash"), a.get("args", {})
            if a.get("run"):
                command = args.get("command", "") if a["run"] is True else a["run"]
                result, err = run_shell(ctx, command)
            else:
                result, err = str(a.get("result", "ok")), False
            if a.get("sleep"):
                time.sleep(float(a["sleep"]))
            em.tool(name, args, result, err)
        elif st.kind == "file_edit":
            result, args = apply_file_edit(ctx, st.arg)
            em.tool("write", args, result)
        elif st.kind == "emit_usage":
            em.usage.update(a or {})
        elif st.kind == "ignore_signal":
            ignore = bool(a) if a is not None else True
        elif st.kind == "claim":
            text, payload = hats.claim(ctx, st.arg)
            em.final(text, payload)
            observe.answered(ctx, "claim")
            claimed = True
        elif st.kind == "fail":
            a = a if isinstance(a, dict) else {"exit": int(a) if a is not None else 1}
            em.final(str(a.get("text", "mockagent: deliberate work failure")), None)
            observe.answered(ctx, "fail")
            code = int(a.get("exit", 1)) or 1
            em.finish(code)
            return code
        elif st.kind == "hang":
            if not (isinstance(a, dict) and a.get("after_text") is False):
                em.final("working on it", None)   # traffic first: only the full timeout ends it
            hang(ignore)
    if not claimed:
        em.final("done", None)
        observe.answered(ctx, "final")
    em.finish(0)
    return 0
