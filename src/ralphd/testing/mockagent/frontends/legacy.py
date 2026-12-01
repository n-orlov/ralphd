"""The ``legacy`` front-end: a scenario carrying ``legacy: {frontend, env}`` (what the
pi, Claude Code and Codex stub shims under ``tests/`` write for their ``STUB_*``
environment) is served by the scripted behaviour in ``mockagent/legacy/``.

The ``STUB_*`` variables of this process are dropped and the scenario's ``env`` mapping is put
in their place, so the scenario is the only source of the knobs: a shim that did not translate
a variable does not get it honoured. The script then runs in this process, with the prompt
already read from stdin handed back to it, so the process id, the signals, the pipes and the
exit code are the ones the caller started. The observation log records the invocation, the
programs started below it, and one ``answer`` line (kind ``stub``) when the script ends."""
from __future__ import annotations

import io
import os
import runpy
import sys

from .. import core, observe

LEGACY_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "legacy")
SCRIPTS = {"pi": "pi.py", "claude": "claude.py", "codex": "codex.py"}
# Reads no stdin up front: a version probe must not block, and the Claude Code stub drives its
# own stdin (the stream-json control protocol) after the prompt arrives.
_NO_STDIN_ARGV = ("-v", "--version", "-V")


def apply_env(env: dict) -> None:
    for name in [n for n in os.environ if n.startswith("STUB_")]:
        del os.environ[name]
    os.environ.update(env)


def main(argv: list[str], scenario, path: str | None) -> int:
    frontend = scenario.legacy["frontend"]
    apply_env(scenario.legacy["env"])
    prompt = ""
    if frontend == "pi" or (frontend == "codex" and not set(argv) & set(_NO_STDIN_ARGV)):
        prompt = sys.stdin.read()
        sys.stdin = io.StringIO(prompt)
    ctx = core.Context(prompt, argv, frontend, run_dir=os.environ.get("STUB_RUN_DIR"),
                       count_visit=False)
    engine_env = dict(os.environ)
    observe.record(ctx, path)
    code = 0
    try:
        runpy.run_path(os.path.join(LEGACY_DIR, SCRIPTS[frontend]), init_globals={"_STUB_ENGINE_ENV": engine_env},
                       run_name="__main__")
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
    finally:
        sys.stdout.flush()
        observe.answered(ctx, "stub")
    return code
