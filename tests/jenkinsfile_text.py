"""The Jenkinsfile as the structure guards read it.

The Docker Hub login (withDockerAuth, authNode) is a transparent wrapper around the pipeline's nodes and
stage steps; authNode also removes the node's job workspace when its block ends. Both are checked on their
own (test_docker_hub_login_* in tests/unit/test_jenkinsfile_guard.py, the workspace cleanup in
tests/component/docs/test_jenkinsfile_gate_guard.py); every other structure guard reads the pipeline without
them, so its stage bodies keep their shape.
"""
from __future__ import annotations

import re

AUTH_HELPERS = ("dockerAuthId", "withDockerAuth", "authNode")


def _close_of(text: str, open_at: int) -> int:
    """The index of the `}` closing the `{` at `open_at`."""
    depth = 0
    for i in range(open_at, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return i
    return len(text) - 1


def _without_docker_auth(code: str) -> str:
    """The pipeline as the structure checks read it: the Docker Hub login (withDockerAuth, authNode)
    is a transparent wrapper, checked on its own (test_docker_hub_login_*), so the helpers' definitions
    go, `script { withDockerAuth { body } }` is `body`, `authNode(<label>, {})` is `node(<label>)` and any
    other `authNode(` is `node(`, its placed hook kept as the call's second argument."""
    for name in AUTH_HELPERS:
        m = re.search(r"\ndef " + name + r"\([^)]*\) \{", code)
        if m:
            code = code[:m.start()] + code[_close_of(code, m.end() - 1) + 1:]
    while True:
        m = re.search(r"[ \t]*script \{\n[ \t]*withDockerAuth \{\n", code)
        if not m:
            break
        inner_close = _close_of(code, m.end() - 2)
        outer_close = _close_of(code, m.start() + code[m.start():].index("{"))
        body = "\n".join(l[4:] if l.startswith("    ") else l for l in code[m.end():inner_close].rstrip(" \t").split("\n"))
        code = code[:m.start()] + body + code[outer_close + 1:].removeprefix("\n")
    # A node block with no placed hook (`authNode(<label>, {}) {`) reads as `node(<label>) {`; onAgent's hook,
    # which notes the node before the login, stays in the call (`node(asks[i], { ... }) {`), so the order is read.
    code = re.sub(r"\bauthNode\(([^\n]*?), \{\}\) \{", r"node(\1) {", code)
    return code.replace("authNode(", "node(")


def outside_nodes(code: str) -> str:
    """What `code` runs holding no executor: the text without every block that takes a node (`node(…) {`,
    `authNode(…) {`, `twoTries(…) {`, `onImageAgent {`, `onNode(…) {`). A step here that waits on another
    build or a node of its own waits without keeping one this build already holds."""
    while True:
        m = re.search(r"\b(?:node|authNode|onNode|twoTries)\((?:[^()]|\([^()]*\))*\)\s*\{|\bonImageAgent\s*\{", code)
        if not m:
            return code
        code = code[:m.start()] + code[_close_of(code, m.end() - 1) + 1:]
