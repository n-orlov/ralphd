"""Drive the engine's own model clients against a mockmodel endpoint.

The engine reaches a model through the harness wrappers it spawns. These helpers run them the
way ``engine/runner.py`` does (``python -m ralphd.harness.<name> --config <wrapper.json>``, the
prompt on stdin, NDJSON on stdout) and return the events:

- ``run_claude`` runs ``ralphd.harness.claude_code`` over the Claude CLI that ships in the
  ``claude-agent-sdk`` wheel. The wrapper scrubs the routing variables from its own
  environment, so the CLI path it is given (``RALPHD_CLAUDE_CLI_PATH``) is a launcher that
  sets them for the CLI alone: the Anthropic messages shape, or the Bedrock invoke shape.
- ``run_codex`` runs ``ralphd.harness.codex`` over the codex CLI (the responses shape).

Placeholders stand in for the credential variables the clients insist on; mockmodel never
looks at them.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PLACEHOLDER_TOKEN = "placeholder-token-0000"
VERIFY_PROMPT = "Role: Verifier\n\n## Task assigned this iteration\n\n- **id**: 001\n"
WORKER_PROMPT = "Role: Worker\n\n## Task assigned this iteration\n\n- **id**: 001\n"
CLAUDE_SHAPES = ("anthropic", "bedrock")


REQUIRE_CODEX_ENV = "RALPHD_REQUIRE_CODEX"

# The lane's own declaration, read when this module is first imported. The root conftest imports
# it at start-up, before any test runs, because the hermetic fixture (tests/conftest.py) drops
# every RALPHD_* name from os.environ before each test body: a live read inside the node would
# never see the value the lane set, and the proof would turn into a skip. A reload keeps the
# first value, since by then the name may already be hidden.
try:
    LANE_REQUIRES_CODEX  # noqa: B018  (defined: this is a reload)
except NameError:
    LANE_REQUIRES_CODEX = os.environ.get(REQUIRE_CODEX_ENV)


def codex_cli() -> str | None:
    return shutil.which("codex")


def codex_required() -> bool:
    """True in a lane that carries the codex CLI by design (``RALPHD_REQUIRE_CODEX`` set).

    There a missing executable is a failed proof, never a skipped one: an image that lost the
    client must turn the lane red, not turn the engine-client node into a silent skip. A value a
    test sets itself wins, otherwise the value the process started with (``LANE_REQUIRES_CODEX``).
    """
    value = os.environ.get(REQUIRE_CODEX_ENV)
    if value is None:
        value = LANE_REQUIRES_CODEX
    return (value or "").strip().lower() not in ("", "0", "false", "no")


def missing_codex_outcome() -> str:
    """What a node that needs the codex CLI does when ``codex_cli()`` is None: fail or skip."""
    return "fail" if codex_required() else "skip"


def _base_env(home: Path) -> dict:
    home.mkdir(parents=True, exist_ok=True)
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home),
            "PYTHONPATH": str(REPO / "src")}


def claude_launcher(directory: Path, url: str, shape: str) -> Path:
    """An executable that runs the bundled Claude CLI routed at ``url`` in ``shape``."""
    from ralphd.harness import claude_code
    if shape == "anthropic":
        route = f"ANTHROPIC_BASE_URL={url} ANTHROPIC_API_KEY={PLACEHOLDER_TOKEN}"
    elif shape == "bedrock":
        route = (f"CLAUDE_CODE_USE_BEDROCK=1 ANTHROPIC_BEDROCK_BASE_URL={url} "
                 f"AWS_BEARER_TOKEN_BEDROCK={PLACEHOLDER_TOKEN} AWS_REGION=us-east-1")
    else:
        raise ValueError(f"the Claude CLI speaks {CLAUDE_SHAPES}, not {shape!r}")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"claude-{shape}"
    path.write_text(f'#!/bin/sh\n{route} exec "{claude_code.bundled_cli_path()}" "$@"\n')
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _events(proc: subprocess.CompletedProcess) -> list[dict]:
    out = []
    for line in proc.stdout.splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def run_claude(tmp: Path, url: str, shape: str, prompt: str = VERIFY_PROMPT, *,
               timeout: float = 90) -> tuple[list[dict], subprocess.CompletedProcess]:
    """One iteration of the claude-code harness wrapper against ``url``."""
    for sub in ("ws", "claude-config", "run"):
        (tmp / sub).mkdir(exist_ok=True)
    cfg = {"model": "claude-mock-1", "workspace": str(tmp / "ws"),
           "config_dir": str(tmp / "claude-config"), "run_root": str(tmp / "run"),
           "stderr_log": str(tmp / "claude-stderr.log")}
    (tmp / "wrapper.json").write_text(json.dumps(cfg))
    env = _base_env(tmp / "home")
    env["RALPHD_CLAUDE_CLI_PATH"] = str(claude_launcher(tmp / "bin", url, shape))
    proc = subprocess.run([sys.executable, "-m", "ralphd.harness.claude_code", "--config",
                           str(tmp / "wrapper.json")], input=prompt, capture_output=True,
                          text=True, env=env, timeout=timeout, cwd=tmp / "ws")
    return _events(proc), proc


def run_codex(tmp: Path, url: str, prompt: str = WORKER_PROMPT, *,
              timeout: float = 90) -> tuple[list[dict], subprocess.CompletedProcess]:
    """One iteration of the codex harness wrapper against ``url`` (the responses shape)."""
    for sub in ("ws", "codex-home"):
        (tmp / sub).mkdir(exist_ok=True)
    cfg = {"model": "aigw-openai/mock-model", "codex_home": str(tmp / "codex-home"),
           "workspace": str(tmp / "ws")}
    (tmp / "wrapper.json").write_text(json.dumps(cfg))
    env = _base_env(tmp / "home")
    env.update(AIGW_OPENAI_BASE_URL=f"{url}/v1", AWS_BEARER_TOKEN_BEDROCK=PLACEHOLDER_TOKEN)
    proc = subprocess.run([sys.executable, "-m", "ralphd.harness.codex", "--config",
                           str(tmp / "wrapper.json")], input=prompt, capture_output=True,
                          text=True, env=env, timeout=timeout, cwd=tmp / "ws")
    return _events(proc), proc


def reply_text(events: list[dict]) -> str:
    """The assistant text the harness normalised out of the stream (last ``message_end``)."""
    for ev in reversed(events):
        if ev.get("type") == "message_end":
            return "".join(b.get("text", "") for b in ev["message"].get("content", [])
                           if b.get("type") == "text")
    return ""


def end_error(events: list[dict]) -> str:
    """The in-band error the harness ended the stream with, else ''."""
    for ev in reversed(events):
        if ev.get("type") == "message_end":
            msg = ev["message"]
            return str(msg.get("errorMessage") or "") if msg.get("stopReason") == "error" \
                else ""
    return ""
