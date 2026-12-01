"""The observation log: one JSON line per invocation, appended to ``$MOCKAGENT_OBSERVE`` or,
unset, ``$RALPHD_RUN_DIR/.mockagent-observed.jsonl`` (cwd when neither is set).

Fields: ``argv``, ``env_names`` (names only: no value is recorded except ``MOCKAGENT_*``),
``cwd``, ``uid`` and ``stdin_sha256`` (the digest of the prompt the agent read, i.e. stdin for pi
and codex and the first user message for claude), plus ``frontend``, ``hat``, ``visit``,
``task_id``, ``scenario``, ``answered_by`` (always ``mockagent``: nothing is delegated to a stub
program) and ``stub_programs`` (the programs mockagent ran on a hat's behalf: always empty)."""
from __future__ import annotations

import hashlib
import json
import os
import time

OBSERVE_ENV = "MOCKAGENT_OBSERVE"


def log_path(run_dir: str) -> str:
    return os.environ.get(OBSERVE_ENV) or os.path.join(run_dir, ".mockagent-observed.jsonl")


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def record(ctx, scenario_path: str | None) -> dict:
    rec = {
        "ts": time.time(),
        "frontend": ctx.frontend,
        "argv": list(ctx.argv),
        "env_names": sorted(os.environ),
        "env": {k: v for k, v in os.environ.items() if k.startswith("MOCKAGENT_")},
        "cwd": os.getcwd(),
        "uid": os.getuid(),
        "stdin_sha256": digest(ctx.prompt),
        "stdin_bytes": len(ctx.prompt.encode()),
        "hat": ctx.hat,
        "visit": ctx.visit,
        "task_id": ctx.task_id,
        "scenario": scenario_path,
        "answered_by": "mockagent",
        "stub_programs": [],
    }
    try:
        with open(log_path(ctx.run_dir), "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError:
        pass
    return rec


def read(path: str) -> list[dict]:
    try:
        with open(path) as fh:
            return [json.loads(line) for line in fh if line.strip()]
    except OSError:
        return []
