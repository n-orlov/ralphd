"""``python -m ralphd.testing.mockagent``: the agent entry point and a small scenario tool.

As an agent (the engine or a launcher runs it with the agent CLI's own argv)::

    MOCKAGENT_FRONTEND=pi|claude|codex  MOCKAGENT_SCENARIO=<name or path> \\
        python -m ralphd.testing.mockagent <agent argv...>

Without ``MOCKAGENT_FRONTEND`` the front-end is read off the argv (``exec`` is codex,
stream-json flags are claude, anything else is pi). ``MOCKAGENT_SCENARIO`` is a path or a bare
name from the shared scenario directory; unset, every hat gives its contract's happy answer.
A scenario with a ``legacy`` key (written by the stub shims) is served by the ``legacy`` front-end.

Subcommands (only as the first argument)::

    list                 the scenario names in the shared directory
    path                 the shared scenario directory
    launchers DIR        write executable ``pi``, ``claude`` and ``codex`` launchers into DIR
                         (a test puts DIR first on PATH, or points RALPHD_CLAUDE_CLI_PATH and
                         RALPHD_CODEX_CLI_PATH at the files)
"""
from __future__ import annotations

import os
import stat
import sys

from . import dsl
from .frontends import FRONTENDS, detect

LAUNCHER = """#!/bin/sh
# mockagent launcher: answers as the {name} front-end
MOCKAGENT_FRONTEND={name} exec "{python}" -m ralphd.testing.mockagent "$@"
"""


def write_launchers(directory: str) -> list[str]:
    os.makedirs(directory, exist_ok=True)
    paths = []
    for name in FRONTENDS:
        # the CLIs are called pi, claude and codex
        path = os.path.join(directory, name)
        with open(path, "w") as fh:
            fh.write(LAUNCHER.format(name=name, python=sys.executable))
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        paths.append(path)
    return paths


def main(argv: list[str]) -> int:
    if argv and argv[0] == "list":
        print("\n".join(dsl.list_scenarios()))
        return 0
    if argv and argv[0] == "path":
        print(dsl.SCENARIO_DIR)
        return 0
    if argv and argv[0] == "launchers" and len(argv) == 2:
        print("\n".join(write_launchers(argv[1])))
        return 0
    frontend = os.environ.get("MOCKAGENT_FRONTEND") or detect(argv)
    try:
        scenario, path = dsl.load_from_env()
        if scenario.legacy:      # a shim's translated STUB_* environment
            from .frontends import legacy
            return legacy.main(argv, scenario, path)
    except dsl.ScenarioError as e:
        print(f"mockagent: {e}", file=sys.stderr)
        return 2
    if frontend not in FRONTENDS:
        print(f"mockagent: unknown front-end {frontend!r} (one of {', '.join(FRONTENDS)})",
              file=sys.stderr)
        return 2
    try:
        if frontend == "claude":
            from .frontends import claude as fe
        elif frontend == "codex":
            from .frontends import codex as fe
        else:
            from .frontends import pi as fe
        return fe.main(argv)
    except dsl.ScenarioError as e:
        print(f"mockagent: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
