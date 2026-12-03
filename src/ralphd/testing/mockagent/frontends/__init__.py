"""The three wire front-ends. Each has ``main(argv) -> int`` and speaks one agent CLI's protocol:
``pi`` (``pi -p --mode json``), ``claude`` (Claude Code's stream-json control protocol, the one
``claude_agent_sdk`` drives) and ``codex`` (``codex exec --json``)."""
FRONTENDS = ("pi", "claude", "codex")


def detect(argv: list[str]) -> str:
    """The front-end an agent argv addresses: ``codex exec ...``, Claude Code's stream-json
    flags, else pi."""
    if (argv and argv[0] == "exec") or ("--json" in argv and "--mode" not in argv):
        return "codex"
    if any(a in ("--input-format", "--output-format", "--permission-mode") or
           a.startswith(("--input-format=", "--output-format=")) for a in argv):
        return "claude"
    return "pi"
