"""#329 (PRD E.2-E.6): run one `until.cmd` poll of a deferred task.

A poll is a bounded exec, not a hat iteration: `/bin/sh -c <cmd>` as the
worker uid (`privsep.agent_child_kwargs`), in the workspace, with the
worker's scrubbed environment, in its own session so the WHOLE process group
can be killed when the poll runs past its bound. Exit 0 means the condition
holds; anything else, including a kill, means it does not.

The loop talks to this module through one seam, `PollRunner` (an async
callable); the default is `run_poll`. Tests script that seam, and drive
`run_poll` itself against a fake spawn.
"""

from __future__ import annotations

import asyncio
import re
import signal
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from . import redact
from .privsep import agent_child_kwargs
from .runner import _killpg_not_own, scrubbed_env

# A poll never runs longer than this, whatever `pollEvery` says.
POLL_BOUND_CAP_S = 60.0
# The most output an event or record carries from a poll.
OUTPUT_TAIL_MAX_BYTES = 2048
# What a poll reads before it trims: enough to scrub a secret that straddles
# the tail's edge, never the whole output of a chatty command.
_READ_KEEP_BYTES = 16 * 1024


@dataclass
class PollResult:
    """One poll's outcome. `exit_code` is None when the poll was killed for
    running past its bound or could not be started."""
    exit_code: int | None
    timed_out: bool = False
    output: str = ""


PollRunner = Callable[..., Awaitable[PollResult]]


def poll_bound_s(poll_every_s: float) -> float:
    """The time one poll may take: `min(pollEvery, 60s)`."""
    return min(float(poll_every_s), POLL_BOUND_CAP_S)


def output_tail(text: str) -> str:
    """The last 2 KB of `text`, with every known secret value redacted
    first (so a value cut by the boundary cannot leak a prefix).

    The cap is on UTF-8 bytes of the result: a multi-byte character the cut
    splits is dropped whole (decoding its stray continuation bytes with
    `replace` would add a 3-byte U+FFFD and push the tail past the cap)."""
    scrubbed = redact.scrub_text(text or "")
    raw = scrubbed.encode("utf-8", errors="replace")
    return raw[-OUTPUT_TAIL_MAX_BYTES:].decode("utf-8", errors="ignore")


async def run_poll(cmd: str, *, cwd: Path, bound_s: float,
                   extra_env: dict | None = None) -> PollResult:
    """Run `cmd` once. Never raises for the command's own failure."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "/bin/sh", "-c", cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=str(cwd),
            env=scrubbed_env(extra_env),
            start_new_session=True,
            **agent_child_kwargs())
    except OSError as exc:
        return PollResult(None, False, f"poll could not start: {exc}")
    kept = bytearray()

    async def drain() -> None:
        while True:
            chunk = await proc.stdout.read(4096)
            if not chunk:
                break
            kept.extend(chunk)
            if len(kept) > _READ_KEEP_BYTES:
                del kept[:len(kept) - _READ_KEEP_BYTES]
        await proc.wait()

    try:
        await asyncio.wait_for(drain(), timeout=bound_s)
    except asyncio.CancelledError:
        # Abandoned (the run is ending): the command must not outlive it.
        try:
            _killpg_not_own(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        raise
    except asyncio.TimeoutError:
        # The whole group (`start_new_session` made the child its leader,
        # so its group id is its pid): the shell's own children included.
        try:
            _killpg_not_own(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            pass
        return PollResult(None, True,
                          bytes(kept).decode("utf-8", errors="replace"))
    return PollResult(proc.returncode, False,
                      bytes(kept).decode("utf-8", errors="replace"))


# v0.45 D.1: the directories only an operator writes into. The match is on
# these three spellings, as text in a condition command: a relative name or a
# longer path that ends the same way does not count, because conditions run in
# the workspace.
_OPERATOR_PATH = re.compile(
    r"""(?:\A|(?<=[\s'"=;|&(]))"""
    r"(?:/run/ralphd/steering|/run/ralphd/rulings|/config/amendments)"
    r"""(?=\Z|[/\s'";|&)])""")


def names_operator_files(cmd: object) -> bool:
    """True when the condition command `cmd` names one of the directories an
    operator writes into."""
    return isinstance(cmd, str) and _OPERATOR_PATH.search(cmd) is not None

