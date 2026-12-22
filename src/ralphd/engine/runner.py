"""Spawn one agent iteration and capture its transcript.

`AgentRunner` is the protocol the loop dispatches an iteration through.
`_ChildProcessRunner` is the one child-process path every runner shares:
spawn in its own session as the agent uid, prompt on stdin, the pump that
scans, scrubs and appends each line, the startup watchdog, and the
timeout -> SIGINT -> `SHUTDOWN_GRACE_S` -> SIGKILL ladder. `PiRunner` is the
first implementation: it builds pi's argv and env and hands them to that path.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import os
import pwd
import shutil
import signal
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable

from .. import (
    render_index,
)
from ..harness.codex import header_env as codex_header_env
from ..harness.codex_normalise import CODEX_RAW_ENVELOPE_TYPE, CODEX_STDERR_ENVELOPE_TYPE
from ..harness.codex_normalise import is_traffic as codex_is_traffic
from ..harness import codex as codex_harness
from ..harness.normalise import RAW_ENVELOPE_TYPE, RAW_TRAFFIC_KINDS
from . import spend_caps, state
from .config import CONTROL_PLANE_ENV_VARS
from .pricing import OPERATOR_TABLE, PricingSource
from .privsep import agent_child_kwargs
from .providers import (
    ENDPOINT_NOT_CONFIGURED, anthropic_endpoint_model, anthropic_token_names,
    declared_env_names, declared_token_names, effort_map_for, mapped_effort,
    other_token_names, provider_of, read_anthropic_compatible, read_declarations,
    read_model_settings,
)
from .redact import MIN_SECRET_LEN, scrub_text
from .skills import ambient_home, link_skills, skill_description, verify_placement_and_report

COMPLETE = "<promise>COMPLETE</promise>"
VERIFIED = "<promise>VERIFIED</promise>"

log = logging.getLogger("ralphd.runner")


def last_nonblank_line(text: str) -> str:
    """The final non-blank line of an agent message, stripped ('' if none).

    Task 046 (#55): this is the ONLY place the engine looks for a promise
    marker, and the reason is a live near-miss. A worker obeying the contract
    ended its reply with the sentence "36 tasks are still pending, so I will
    not emit `<promise>COMPLETE</promise>`" -- and the engine, which tested
    `COMPLETE in final_text`, read the agent's explanation of why it was NOT
    signalling as the signal, ended the worker loop with 36 tasks pending and
    went to review. Only the reviewer rejecting the approach contained it;
    `saw_verified` has the identical shape with nothing behind it.

    Last-line-and-equal is the match, deliberately NOT a `MULTILINE ^...$`
    "on its own line anywhere" match: an agent quoting the protocol in a
    fenced block, or echoing a notes.md section that documents it, puts the
    marker on a line of its own quite legitimately. Only the very end of the
    message is a place no quotation can reach, and it is exactly what both
    prompts already ask for ("end your reply with this exact line").
    """
    for line in reversed((text or "").splitlines()):
        if line.strip():
            return line.strip()
    return ""

# pi emits full message snapshots per NDJSON event — single lines routinely
# exceed asyncio's 64 KiB default readline limit
STREAM_LIMIT = 16 * 1024 * 1024

# Task 010 (#28): how long a timed-out iteration is given to shut down
# gracefully -- first for its output pump to drain whatever pi writes on the
# way out, then for the process itself to exit before it is SIGKILLed. A
# module constant so tests can compress it instead of sleeping for real.
SHUTDOWN_GRACE_S = 30

# Clock ticks per second, the unit /proc/<pid>/stat reports CPU time in.
_CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


def process_cpu_seconds(pid: int) -> float | None:
    """CPU seconds this pid has consumed (self + reaped children), or None.

    Task 006 of the v0.20 lane-green approach: the startup-window watchdog
    below used to read "no parseable pi event within `startup_timeout_s` of
    the spawn" as proof of a hang, but that window also contains something
    the agent has no control over -- OS process creation plus the child's
    own interpreter/runtime cold start, whose wall clock is set by how
    contended the HOST is, not by whether the agent is stuck. On the
    nightly self-hosted box (one 4-core runner, `max-parallel 2` across
    `gate`, `heavy` and `nightly`) a perfectly healthy invocation that had
    simply not been given a CPU slice yet was being killed and retried as
    an "infra fault", which is what turned
    `tests/flows/test_flow_crash_resume_refunds.py` and
    `tests/flows/test_flow_infra_ladder.py` red there.

    This is the discriminator that removes the host's scheduling delay from
    the verdict without widening any deadline: a process that is *starved*
    still accumulates CPU time whenever it is scheduled, while the hang the
    watchdog exists for (task 001a's live `getaddrinfo ENOTFOUND` incident,
    and every stub that models it with a sleep) is BLOCKED -- it consumes
    no CPU at all once it is stuck. `None` when the counter cannot be read
    (no `/proc`, process already reaped, unparseable line), which the
    watchdog treats exactly as this engine always behaved: the window
    expiring is the verdict.
    """
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            raw = fh.read()
    except OSError:
        return None
    try:
        # field 2 (`comm`) may itself contain spaces and parentheses, so the
        # fields are counted from the LAST ')': utime/stime/cutime/cstime are
        # fields 14-17, i.e. offsets 11-14 after `state` (field 3).
        fields = raw[raw.rindex(b")") + 2:].split()
        ticks = sum(int(fields[i]) for i in (11, 12, 13, 14))
    except (ValueError, IndexError):
        return None
    return ticks / _CLK_TCK


@dataclass
class IterationResult:
    exit_code: int | None = None
    interrupted: bool = False
    timed_out: bool = False
    final_text: str = ""
    error_message: str = ""
    usage: dict = field(default_factory=dict)
    # Wall-clock seconds the agent subprocess ran for, start to exit (task
    # 059: used to distinguish an instant startup/infra failure -- e.g. no
    # LLM credentials, the process errors out before doing any work at all
    # -- from a genuine attempted-but-failed work iteration). None only if
    # the subprocess was never actually spawned (engine-side failure before
    # create_subprocess_exec).
    duration_s: float | None = None
    # True when the engine's own startup-window watchdog (task 001a) killed
    # this iteration because it observed zero LLM traffic (no parseable pi
    # NDJSON event at all) within the configured startup window -- distinct
    # from `timed_out`, which is the *full* iteration_timeout_s firing.
    no_traffic_timeout: bool = False
    # Task 012 (#14): the model pi actually used, as observed in its own
    # message stream -- `model` is the pi-style `provider/model` ref, and
    # `model_raw` the provider-side id when the two differ (see
    # `state.model_ids`). Both stay None when no assistant message named a
    # model (an instant startup failure, an in-band error with no traffic),
    # so the engine can tell "nothing observed" from "observed nothing".
    model: str | None = None
    model_raw: str | None = None
    # Structured provider evidence. Only a runner that receives it in a
    # structured form fills these; pi reports errors as text alone, so a pi
    # result always carries the defaults. `rate_limit` is the last
    # rate-limit report the runner saw in this run, and `rate_limit_fresh`
    # is true when that report arrived during THIS iteration. `http_status`
    # and `error_type` are the provider's own status code and error type for
    # an in-band error.
    rate_limit: dict | None = None
    rate_limit_fresh: bool = False
    http_status: int | None = None
    error_type: str | None = None
    # The harness that ran the iteration: `pi`, `claude-code` or `codex`.
    harness: str = "pi"
    # True when the iteration's FINAL assistant message ended `stopReason:
    # "length"` (the provider cut the reply off at its output-token cap) and
    # carried no text content. The engine classifies it `output_truncated`.
    output_truncated: bool = False
    # v0.39 (#321, C): True when the runner ended this iteration itself
    # because its running cost reached a spend cap (`spend_caps.SpendWatch`).
    # It took the `iteration_timeout_s` kill path, so `timed_out` is set too.
    spend_interrupted: bool = False
    # E.7: the billing basis the hat's call is stamped with, told to the runner
    # before it accounts a message (`_accumulate_cost`), because the loop only
    # stamps it afterwards. None when the run carries no `billing`.
    billing_basis: str | None = None

    @property
    def last_line(self) -> str:
        """The final non-blank line of the agent's last message, stripped."""
        return last_nonblank_line(self.final_text)

    @property
    def saw_complete(self) -> bool:
        return self.last_line == COMPLETE

    @property
    def saw_verified(self) -> bool:
        return self.last_line == VERIFIED

    # Task 046 (#55): a marker the agent wrote SOMEWHERE but not as its last
    # line is absent -- and it is worth saying so out loud. Failing closed is
    # safe (the worker loop just keeps working, the review verdict just is not
    # rendered), but silently failing closed turns a formatting slip into an
    # unexplained non-conclusion; these two feed the operator-facing log line
    # "mentioned the completion line but did not end with it" (loop.py).
    @property
    def mentioned_complete_not_last(self) -> bool:
        return COMPLETE in (self.final_text or "") and not self.saw_complete

    @property
    def mentioned_verified_not_last(self) -> bool:
        return VERIFIED in (self.final_text or "") and not self.saw_verified


# PRD v0.43 A.2.1: told the process group of every agent child a runner
# spawns, while it is set (`note_child_spawned`). The engine sets it around a
# review runner start, so the lease it keeps on disk for that writer of the
# review findings files names the hat process that may outlive the engine
# (`start_new_session` puts it in a session of its own).
CHILD_SPAWNED: contextvars.ContextVar = contextvars.ContextVar(
    "ralphd_child_spawned", default=None)


def note_child_spawned(pgid: int) -> None:
    """Hand `pgid` -- the process group of an agent child just spawned -- to
    the hook `CHILD_SPAWNED` holds, if any. A failing hook is logged, never
    raised into the run."""
    hook = CHILD_SPAWNED.get()
    if hook is None:
        return
    try:
        hook(pgid)
    except Exception:  # noqa: BLE001 - bookkeeping must not fail the run
        log.warning("could not record a spawned agent child", exc_info=True)


def _kill_child(pid: int, sig: int) -> None:
    """Signal the agent child's process group, never the caller's own.

    `start_new_session=True` makes the child call `os.setsid()` before it
    execs, and that call is not ordered against any read the caller makes of
    the child's group. Before it has run, `os.getpgid(pid)` is the CALLER's
    own group (inherited from the fork), so `os.killpg` of it would signal the
    engine and every sibling in its group instead of the child. In that window
    the child is signalled by pid (it cannot yet have grandchildren, since
    `setsid` precedes the exec). Once it has a group of its own the whole
    group is signalled. Raises `ProcessLookupError` when the child is gone."""
    pgid = os.getpgid(pid)
    if pgid == os.getpgid(0):
        os.kill(pid, sig)
    else:
        os.killpg(pgid, sig)


def _killpg_not_own(pgid: int, sig: int) -> None:
    """`os.killpg(pgid, sig)` unless `pgid` is the caller's own group, which
    is refused (nothing is signalled). For a group id taken from a child's
    pid after the child was reaped: it must never turn into a signal to the
    caller's own group."""
    if pgid == os.getpgid(0):
        return
    os.killpg(pgid, sig)


@runtime_checkable
class AgentRunner(Protocol):
    """What the loop needs from a harness's runner: one iteration per
    `run(...)` call, the transcript written to `transcript`, and a way to
    SIGINT the iteration in flight.

    `cwd` and `no_tools` (v0.40.2) are for a text-only side call (the brief
    hat): the child runs in `cwd` instead of the workspace, with no tools
    and no skills where the harness can switch them off (pi `--no-tools`;
    claude-code `tools=[]` and one turn; codex a read-only sandbox, since it
    has no switch for its shell)."""

    @property
    def running(self) -> bool: ...

    def interrupt(self) -> bool: ...

    async def run(self, prompt: str, transcript: Path, *,
                  model: str | None = None, thinking: str | None = None,
                  effort: str | None = None, timeout_s: int = 2700,
                  extra_env: dict | None = None,
                  startup_timeout_s: float | None = None,
                  extensions: list[str] | None = None,
                  hat_tools: list | None = None,
                  spend_watch: spend_caps.SpendWatch | None = None,
                  cwd: Path | None = None,
                  no_tools: bool = False,
                  billing_basis: str | None = None
                  ) -> IterationResult: ...


def scrubbed_env(extra_env: dict | None = None) -> dict:
    """A child's environment: this process's, plus `extra_env`, minus every
    control-plane coordinate."""
    # Task 003 (#62, requirement A): an iteration never inherits the
    # coordinates that locate or authenticate to the engine's own
    # control-plane API, however they got into this process's
    # environment -- the base `os.environ` (set by `docker run -e`,
    # fact 5's demonstrated path) AND any `extra_env` override, so a
    # future LLM-env rotation can't reintroduce them by accident either.
    # An `until.cmd` poll (#329) gets the same environment a worker does.
    env = {**os.environ, **(extra_env or {})}
    for _name in CONTROL_PLANE_ENV_VARS:
        env.pop(_name, None)
    return env


class _ChildProcessRunner:
    """The child-process path every `AgentRunner` implementation shares.

    A subclass builds its own argv and env and calls `_run_child`, which
    owns everything after that: the spawn (`start_new_session=True`,
    `agent_child_kwargs()`), the prompt on stdin, the pump, the startup
    watchdog, the timeout -> SIGINT -> `SHUTDOWN_GRACE_S` -> SIGKILL
    ladder, the reap and the `interrupted` verdict. The per-line work is one
    overridable hook, `_handle_line`, whose default treats every line as a
    pi NDJSON event: scan it, scrub it, append it, index it.
    """

    def __init__(self, workspace: Path, pricing: PricingSource | None = None):
        self.workspace = workspace
        # Task 052 (#10): optional host-side rate table, consulted ONLY when
        # the provider quotes no price of its own (see _accumulate_cost).
        self.pricing = pricing
        self._proc: asyncio.subprocess.Process | None = None
        # v0.39 (#321, C): the caps of the iteration in flight, None when the
        # hat carries none (every iteration of a run with no caps).
        self._spend_watch: spend_caps.SpendWatch | None = None
        # E.3: values this runner's child may have seen that the engine's own
        # map might not name (a declared token held in a variable whose name
        # the redactor's pattern does not match); scrubbed with the live map.
        self._extra_secrets: dict[str, str] = {}

    def _declarations(self) -> dict[str, dict]:
        """The provider declarations (E.3) of this run's persisted LLM wiring,
        `{}` when there are none or the runner has no config dir (a ping)."""
        cfg = self._config_dir() if callable(getattr(self, "_config_dir", None)) \
            else getattr(self, "_config_dir", None)
        # The module attribute, read at call time: a test (or an entry point)
        # that repoints `config.CONFIG_DIR` repoints this read too.
        from . import config as engine_config
        return read_declarations(Path(cfg or engine_config.CONFIG_DIR))

    def _anthropic_compatible(self) -> dict:
        """E.6: the profile's `anthropic_compatible` block from the run's
        persisted LLM wiring, `{}` without one (or without a config dir)."""
        cfg = self._config_dir() if callable(getattr(self, "_config_dir", None)) \
            else getattr(self, "_config_dir", None)
        from . import config as engine_config
        return read_anthropic_compatible(Path(cfg or engine_config.CONFIG_DIR))

    def _effort_map(self, model: str | None) -> dict[str, str]:
        """E.5: the `effort_map` the profile declares for `model`, the model
        this dispatch actually runs on (after tier, hat and job resolution),
        `{}` when it declares none or the runner has no config dir."""
        if not model:
            return {}
        cfg = self._config_dir() if callable(getattr(self, "_config_dir", None)) \
            else getattr(self, "_config_dir", None)
        from . import config as engine_config
        return effort_map_for(
            read_model_settings(Path(cfg or engine_config.CONFIG_DIR)), model)

    @staticmethod
    def _declared_secret_map(names, env: dict) -> dict[str, str]:
        """`value -> label` for each of the variables `names` that is set to a
        value long enough to be a secret in `env` (the child's environment
        before anything was removed from it)."""
        out = {}
        for name in sorted(names):
            value = env.get(name)
            if value and len(value) >= MIN_SECRET_LEN:
                out[value] = f"env:{name}"
        return out

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def interrupt(self) -> bool:
        """SIGINT the running agent process group. Returns False if none running.

        Task 001 (curing the gate red at `472d055`, duration_s=61.06,
        exit_code=-9, timed_out=True): `start_new_session=True` makes the
        child call `os.setsid()` before it execs `pi`, but that call and
        this method's read of `os.getpgid(self._proc.pid)` are two
        independent events with no ordering guarantee between them -- in
        the window before the child's `setsid()` has actually run, its
        process group is still OUR OWN (inherited from the fork), so
        `os.killpg(os.getpgid(pid), SIGINT)` would signal the engine's own
        group, not the child, and the SIGINT is lost: the child (still
        pre-exec or newly exec'd) never sees it, the pump never observes
        EOF, and whatever bound is watching (the startup watchdog here,
        the iteration timeout in production) is what eventually ends the
        call instead. Closed by checking the read against the engine's own
        pgid first: pre-session, a specific `os.kill(pid, SIGINT)` targets
        exactly the child (it cannot yet have grandchildren of its own to
        miss, since setsid precedes exec); post-session (the ordinary
        case), `killpg` is unchanged and still reaches the whole group.
        """
        if not self.running:
            return False
        try:
            _kill_child(self._proc.pid, signal.SIGINT)
            return True
        except ProcessLookupError:
            return False

    @staticmethod
    def _child_env(extra_env: dict | None) -> dict:
        """The child's environment: this process's, plus `extra_env`, minus
        every control-plane coordinate (`scrubbed_env`)."""
        return scrubbed_env(extra_env)

    async def _run_child(self, cmd: list[str], env: dict, prompt: str,
                         transcript: Path, result: IterationResult,
                         timeout_s: float, startup_timeout_s: float | None,
                         *, model: str | None = None,
                         spend_watch: spend_caps.SpendWatch | None = None,
                         cwd: Path | None = None
                         ) -> IterationResult:
        """Run `cmd` to completion under the shared ladder and fill `result`.

        `model` is the ref the engine requested; the default line hook
        prices against it (or, unpinned, against the model the agent
        reported).

        `spend_watch` (v0.39, #321 C) holds the iteration to its hat's spend
        caps: the moment the running cost after a folded message reaches
        one, the pump stops reading (no later message is folded) and the
        iteration ends through the `timed_out` kill path below.
        """
        _t0 = time.monotonic()
        self._spend_watch = spend_watch
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=str(cwd or self.workspace),
            env=env,
            limit=STREAM_LIMIT,
            start_new_session=True,  # own pgid so SIGINT hits the agent, not the engine
            # Task 020 (#48): under the uid boundary the iteration runs as the
            # `agent` uid while the engine keeps a real uid of 0, so nothing
            # this subprocess (or any tool it spawns) can signal the
            # supervisor -- not by pid, not by pgid, not by any `pkill`
            # pattern. Empty kwargs when the engine was not started as root,
            # so a test-suite or `--user 1000` engine spawns pi exactly as
            # before. The engine can still signal *it*: `interrupt()`'s
            # killpg is permitted downward (the engine's effective uid is the
            # child's real uid).
            **agent_child_kwargs(),
        )
        # `start_new_session=True`: the child leads its own group.
        note_child_spawned(self._proc.pid)
        try:
            try:
                self._proc.stdin.write(prompt.encode())
                self._proc.stdin.write_eof()
            except (BrokenPipeError, ConnectionResetError):
                pass

            first_traffic = asyncio.Event()

            async def pump() -> None:
                # Task 012 (PRD C.1, #271): the render index is extended
                # incrementally HERE -- the one place the transcript is
                # written while the iteration is still running -- never
                # only at the iteration-boundary rebuild in `loop.py`
                # (`render_index.write_index`, kept as a belt-and-braces
                # final rewrite). `live_index` is fed the exact SCRUBBED
                # bytes just written to disk, so the index never describes
                # content a reader of the same file could not also see.
                live_index = render_index.LiveRenderIndex()
                with open(transcript, "a") as out:
                    while True:
                        line = await self._proc.stdout.readline()
                        if not line:
                            break
                        saw_event = self._handle_line(line, out, result,
                                                      live_index, transcript,
                                                      model=model)
                        if saw_event and not first_traffic.is_set():
                            first_traffic.set()
                        if result.spend_interrupted:
                            break
                # The stream ended (clean EOF, a timeout/interrupt further
                # down, or the process just dying) -- flush whatever the
                # last partial batch left unwritten so a reader stopped
                # mid-iteration (task 012's own
                # `tests/test_render_index.py`) still finds an index that
                # covers everything `pump()` itself ever saw, not just
                # everything up to the last `LIVE_FLUSH_EVERY_LINES`
                # boundary.
                live_index.flush(transcript.parent, force=True)

            async def startup_watchdog() -> None:
                # Task 001a: fail fast on a hang with zero LLM traffic --
                # e.g. a DNS/gateway glitch the process blocks on
                # internally -- instead of waiting out the full iteration
                # timeout (the live incident this guards against: a
                # transient "getaddrinfo ENOTFOUND" hung the *entire*
                # 45-minute iteration timeout before finally dying).
                if not startup_timeout_s:
                    return
                # Task 006 (v0.20 lane-green): the window measures AGENT
                # SILENCE, not the host's scheduling delay. A window that
                # expires while the child provably advanced its own CPU
                # counter is not evidence of a hang -- it is evidence of a
                # contended box (see `process_cpu_seconds` above) -- so it
                # is re-armed instead of being read as an infra fault. A
                # child that has consumed CPU and then stops consuming it is
                # blocked, which is exactly the shape task 001a's watchdog
                # exists to kill, and it is still killed on the first such
                # window. The re-arm cannot run forever: the ordinary
                # `timeout_s`/`iteration_timeout_s` wait below still bounds
                # the iteration, so a silent child that merely SPINS is
                # ended by that timer rather than this one.
                cpu = process_cpu_seconds(self._proc.pid) or 0.0
                while True:
                    try:
                        # Task 011 (#28) audit of this wait_for: safe. The
                        # awaitable is a fresh `first_traffic.wait()`
                        # coroutine created right here, so the task wait_for
                        # cancels on timeout is private to this call and is
                        # never awaited again -- the shape that made the old
                        # pump_task idiom re-raise CancelledError cannot
                        # arise. TimeoutError, not CancelledError, is what
                        # comes out. (A CancelledError DOES come out when the
                        # caller's `finally` cancels watchdog_task, which is
                        # exactly what that cancel means; the caller
                        # suppresses it there.)
                        await asyncio.wait_for(first_traffic.wait(),
                                               timeout=startup_timeout_s)
                        return
                    except TimeoutError:
                        # Task 017 (F.2) records, without fixing, a known
                        # tick-granularity limit of this exact `now > cpu`
                        # discriminator: `process_cpu_seconds` reads whole
                        # clock ticks off /proc/<pid>/stat (`_CLK_TCK`
                        # above -- 100 Hz on this host, i.e. one tick is
                        # 10ms), and this comparison only re-arms when the
                        # counter has advanced by at least one whole tick
                        # since the window last checked it. A child that is
                        # starved-but-genuinely-advancing needs to accrue
                        # one full 10ms tick inside each 200ms
                        # `STARTUP_WINDOW_S`-sized window
                        # (`tests/test_startup_watchdog_cpu_progress.py`'s
                        # own constant) to be re-armed rather than killed as
                        # a no-traffic infra hang on the very first window
                        # -- a bare 10ms / 200ms = 5% of a core, and in
                        # practice this breaks below roughly HALF that,
                        # ~2.5% of a core: a share that thin can land its
                        # whole window's worth of scheduled CPU time either
                        # side of a tick boundary the kernel has already
                        # rounded down, so the SAME genuinely-advancing
                        # child can read one tick of progress in one window
                        # and zero in the next purely from where the window
                        # happened to fall relative to the last tick
                        # boundary -- and a single zero-progress window is
                        # enough to be read as the hang this watchdog exists
                        # to kill. No fix lands here: nothing below this
                        # engine's own scheduling of the window (a wider
                        # window, or averaging across more than one) would
                        # change that without changing the fail-fast bound
                        # task 001a exists to guarantee.
                        now = process_cpu_seconds(self._proc.pid)
                        if now is not None and now > cpu:
                            cpu = now          # starved, not stuck: re-arm
                            continue
                        result.no_traffic_timeout = True
                        self.interrupt()
                        # Task 004 (B.1, #215): escalate exactly like the
                        # timeout path below instead of just returning. A
                        # bare return left this verdict's ONLY remaining
                        # bound as the outer `asyncio.wait({pump_task},
                        # timeout=timeout_s)` a few lines down -- fine
                        # whenever pi honours the SIGINT and the pump
                        # observes EOF promptly, but up to
                        # `min(iteration_timeout_s, max(60, deadline -
                        # now))` (7200s in this run's own configuration)
                        # whenever the child ignores it, degenerating the
                        # fail-fast guard into no guard at all. So: wait
                        # SHUTDOWN_GRACE_S for the process to exit (observed
                        # via the pump hitting EOF on its stdout), and
                        # cancel the pump ourselves if it hasn't -- the
                        # outer `finally`'s `killpg(..., SIGKILL)` reaps the
                        # group regardless of whether the process is still
                        # alive when we get there. Honest scope (restated
                        # in the commit): this has never fired in
                        # production -- all 166 iteration records of the
                        # v0.22 run carry `noTrafficTimeout: false` -- the
                        # defect is structural (only a SIGINT-ignoring
                        # child ever reaches it) and this claims no
                        # production saving.
                        done, _ = await asyncio.wait({pump_task},
                                                     timeout=SHUTDOWN_GRACE_S)
                        if not done:
                            pump_task.cancel()
                        return

            pump_task = asyncio.ensure_future(pump())
            watchdog_task = asyncio.ensure_future(startup_watchdog())
            try:
                # Task 010 (#28): asyncio.wait(), NOT asyncio.wait_for(), on
                # the timeout path. wait_for cancels the future it timed out
                # on and awaits that cancellation, so the old idiom's second
                # `await asyncio.wait_for(pump_task, timeout=30)` re-awaited
                # an already-cancelled task -- which re-raises
                # CancelledError. CancelledError is a BaseException, so it
                # slipped past every `except Exception` between here and the
                # loop's per-iteration guard: an iteration that merely blew
                # its timeout took the whole engine down instead of being
                # recorded as one failed iteration. asyncio.wait() leaves the
                # task alone, so the pump survives the timeout and we can
                # SIGINT pi and still drain what it writes on the way out.
                done, _ = await asyncio.wait({pump_task}, timeout=timeout_s)
                if result.no_traffic_timeout:
                    # Task 004 (B.1): the watchdog's verdict branch above
                    # already interrupted, waited SHUTDOWN_GRACE_S and
                    # cancelled the pump itself if the process hadn't
                    # exited by then -- pump_task is therefore already
                    # resolved (finished or cancelled) by the time this
                    # `asyncio.wait` returns, which is why it returns near-
                    # instantly here rather than actually spending anywhere
                    # near `timeout_s`. Re-awaiting a task this method
                    # itself cancelled re-raises CancelledError (the same
                    # BaseException hazard task 010's comment above
                    # describes for the sibling timeout path), so it must
                    # be suppressed rather than surfaced -- the no-traffic
                    # verdict already stands, and the outer `finally`'s
                    # SIGKILL still reaps the group if the process never
                    # exited.
                    with contextlib.suppress(BaseException):
                        await pump_task
                elif done:
                    # Surface an engine-side pump failure (stream/OS error)
                    # exactly as the old wait_for did: the caller turns it
                    # into one failed iteration.
                    await pump_task
                    if result.spend_interrupted:
                        # v0.39 (#321, C): the pump stopped on a message that
                        # reached a spend cap while the child is still alive.
                        # The same kill as the timeout branch below (SIGINT
                        # the group; `_proc.wait` and the `finally`'s SIGKILL
                        # follow), the same verdict, and the completion claim
                        # the child streamed is discarded with it.
                        result.timed_out = True
                        result.final_text = ""
                        self.interrupt()
                else:
                    result.timed_out = True
                    self.interrupt()
                    done, _ = await asyncio.wait({pump_task},
                                                 timeout=SHUTDOWN_GRACE_S)
                    if not done:
                        # pi ignored the SIGINT (or is wedged in a read):
                        # stop pumping. The outer `finally` SIGKILLs the
                        # process group, and this iteration is already
                        # recorded as timed out.
                        pump_task.cancel()
                    # Either way the timeout verdict stands, so a late pump
                    # error must not replace it with an exception.
                    with contextlib.suppress(BaseException):
                        await pump_task
            finally:
                watchdog_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watchdog_task
            try:
                # Task 011 (#28) audit of this wait_for: safe, for the same
                # reason as the watchdog's -- `self._proc.wait()` is a fresh
                # coroutine, and the retry below builds ANOTHER one instead
                # of re-awaiting the task this call cancelled.
                await asyncio.wait_for(self._proc.wait(),
                                       timeout=SHUTDOWN_GRACE_S)
            except TimeoutError:
                # ...one real race though: the process may exit between the
                # timeout and the kill, and asyncio's Process.kill() raises
                # ProcessLookupError once returncode is set. Reaping it is
                # all that is left to do, so don't let it become a spurious
                # "engine iteration failure".
                with contextlib.suppress(ProcessLookupError):
                    self._proc.kill()
                await self._proc.wait()
            result.exit_code = self._proc.returncode
        finally:
            self._spend_watch = None
            # whatever went wrong above, never leave an orphaned agent running
            if self._proc is not None and self._proc.returncode is None:
                try:
                    _kill_child(self._proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await self._proc.wait()
            pid = self._proc.pid
            self._proc = None
        result.duration_s = time.monotonic() - _t0
        if result.exit_code and result.exit_code < 0:
            result.interrupted = True
        if result.exit_code == -signal.SIGINT or result.exit_code == 130:
            result.interrupted = True
        self._after_child(pid, result)
        return result

    def _after_child(self, pgid: int, result: IterationResult) -> None:
        """Called once the child is reaped, with its process group id. The
        default does nothing."""

    def _handle_line(self, raw: bytes, out, result: IterationResult,
                     live_index: render_index.LiveRenderIndex,
                     transcript: Path, *, model: str | None = None) -> bool:
        """Handle one line of the child's merged stdout/stderr.

        Returns True iff the line is agent traffic, which is what the
        startup watchdog waits for. The default scans the raw bytes as a pi
        event, then scrubs the line and appends it to the transcript.
        """
        saw_event = _scan_pi_line(
            raw, lambda msg: self._scan_message_end(msg, result, self.pricing,
                                                    model))
        # Mechanical secret redaction (task 060): scrub any
        # known secret value before it ever touches disk --
        # scanning above uses the raw bytes so sentinel/usage
        # extraction is unaffected either way.
        scrubbed = scrub_text(raw.decode(errors="replace"), self._extra_secrets)
        # Writes, flushes, feeds and provenance-stamps the
        # line, checking first that nothing but this very
        # writer has touched the transcript since its own
        # last write (task cure-01-01-4).
        live_index.append(out, scrubbed, transcript)
        live_index.flush(transcript.parent)
        return saw_event

    def _scan_message_end(self, msg: dict, result: IterationResult,
                          pricing: PricingSource | None,
                          model: str | None) -> None:
        """Fold one assistant `message_end` into `result`; the cost step is
        `_account_cost`."""
        _scan_assistant_message(msg, result, pricing=pricing, model=model,
                                account_cost=self._account_cost)
        self._watch_spend(result, pricing, model)

    def _watch_spend(self, result: IterationResult,
                     pricing: PricingSource | None,
                     model: str | None) -> None:
        """v0.39 (#321, C): after a message's cost is folded, hold the running
        cost against the hat's caps. The first message that reaches one marks
        `result.spend_interrupted`; `_run_child` stops reading and kills the
        iteration. A run whose hat carries no cap has no watch, so nothing
        here runs."""
        watch = self._spend_watch
        if watch is None or result.spend_interrupted:
            return
        running = spend_caps.running_spend(result.usage, model or result.model,
                                           pricing)
        if watch.observe(running) is not None:
            result.spend_interrupted = True

    def _account_cost(self, usage: dict, result: IterationResult,
                      pricing: PricingSource | None = None,
                      model: str | None = None) -> None:
        """Fold one message's usage into `result`'s cost fields."""
        _accumulate_cost(usage, result, pricing=pricing, model=model)

    @staticmethod
    def _scan_line(line: bytes, result: IterationResult,
                   pricing: PricingSource | None = None,
                   model: str | None = None) -> bool:
        """Extract final assistant text + usage from pi's NDJSON events.

        Returns True iff `line` parsed as JSON at all -- i.e. this is the
        first observable sign of LLM/agent traffic (task 001a's startup-
        window watchdog uses this to distinguish a hang that produces
        nothing at all from an agent that's genuinely streaming).
        """
        return _scan_pi_line(
            line, lambda msg: _scan_assistant_message(
                msg, result, pricing=pricing, model=model))


class PiRunner(_ChildProcessRunner):
    """Runs `pi -p --mode json` as a subprocess, one call per iteration."""

    def __init__(self, workspace: Path, pi_bin: str = "pi",
                 pricing: PricingSource | None = None):
        super().__init__(workspace, pricing=pricing)
        self.pi_bin = pi_bin

    async def run(
        self,
        prompt: str,
        transcript: Path,
        model: str | None = None,
        thinking: str | None = None,
        effort: str | None = None,
        timeout_s: int = 2700,
        extra_env: dict | None = None,
        startup_timeout_s: float | None = None,
        extensions: list[str] | None = None,
        hat_tools: list | None = None,
        spend_watch: spend_caps.SpendWatch | None = None,
        cwd: Path | None = None,
        no_tools: bool = False,
        billing_basis: str | None = None,
    ) -> IterationResult:
        # `hat_tools` is the `AgentRunner` slot for a harness that wires
        # ralphd's hat tools itself; pi receives them as `extensions`
        # (`-e <path>`), so it ignores this argument.
        cmd = [self.pi_bin, "-p", "--mode", "json", "--no-session"]
        # Task 033 (#114): phase-scoped extensions -- `pi -e <path>` per
        # entry. The engine passes these for the steer hat's live tool
        # surface only (`LoopSupervisor._hat_extensions`); every other
        # phase's argv is unchanged, because an extension placed in the
        # agent's global `~/.pi/agent/extensions/` would register those
        # tools for EVERY hat and silently widen the authority boundary
        # the tool surface exists to be (PRD requirement H).
        for path in extensions or ():
            cmd += ["-e", str(path)]
        if model:
            cmd += ["--model", model]
        # Task 007 (PRD requirement C): `thinking`/`effort` are the two
        # provider-shaped halves of a hat's `config.HatBundle` -- pi's own
        # CLI exposes exactly one flag for either (`--thinking <level>`;
        # pi translates it into whatever the resolved model's own family
        # needs, reasoning_effort included), so both compose onto the same
        # flag. `thinking` wins when a bundle somehow carries both (never
        # true for a bundle `JobConfig.bundle_for` itself produces -- see
        # its docstring), so an `effort`-only bundle (an OpenAI-family hat)
        # is never silently overridden by a stray Anthropic-shaped level,
        # and is never left with NO flag either: its own value still reaches
        # pi, just composed from its own field.
        # E.5: the model's own `effort_map` wins over the level itself.
        mapped = mapped_effort(self._effort_map(model), thinking, effort)
        if mapped:
            cmd += ["--thinking", mapped]
        elif thinking:
            cmd += ["--thinking", thinking]
        elif effort:
            cmd += ["--thinking", effort]
        if no_tools:
            cmd += ["--no-tools"]
        env = self._child_env(extra_env)
        # E.3: a pi hat sees only the token its own model's provider declares;
        # every declared token's value is still scrubbed from what it writes.
        decls = self._declarations()
        # E.6: nor the token of an Anthropic-compatible endpoint, which only a
        # claude-code hat routed to it ever gets.
        # A variable the hat's own provider declares as its token stays.
        anthropic_tokens = anthropic_token_names(self._anthropic_compatible())
        self._extra_secrets = self._declared_secret_map(
            declared_token_names(decls) | anthropic_tokens, env)
        _, own_token = declared_env_names(decls, model)
        for name in (other_token_names(decls, model) | anthropic_tokens) - (
                {own_token} if own_token else set()):
            env.pop(name, None)
        return await self._run_child(cmd, env, prompt, transcript,
                                     IterationResult(billing_basis=billing_basis),
                                     timeout_s,
                                     startup_timeout_s, model=model,
                                     spend_watch=spend_watch, cwd=cwd)


# The wrapper module `ClaudeCodeRunner` spawns, and the in-band signature of
# its pre-spawn refusal to run the wrapper as root.
CLAUDE_CODE_WRAPPER_MODULE = "ralphd.harness.claude_code"
CLAUDE_CODE_ROOT_REFUSAL = "claude_code_runs_as_root"
_ANTHROPIC_PREFIX = "anthropic/"


class _SkillLinker:
    """Skill linking shared by the wrapper runners (`ClaudeCodeRunner`,
    `CodexRunner`): the effective skills are linked into a scratch directory
    and reported as `{name, description, path}` entries for the wrapper.
    Expects `harness`, `_run_dir`, `_config_dir` and `_home_fn` on `self`."""

    harness = ""

    def _skill_roots(self) -> tuple[Path | None, Path | None]:
        cfg = self._config_dir() if callable(self._config_dir) else self._config_dir
        home = self._home_fn() if self._home_fn is not None else None
        return cfg, home

    def _link_skills(self, target: Path) -> list[dict]:
        """Link the effective skills into `target` and report the check on
        both roots. Never raises: a failure here costs the skills, not the
        iteration."""
        config_dir, home = self._skill_roots()
        if config_dir is None or home is None:
            return []
        try:
            names = link_skills(Path(config_dir), home=Path(home), target=target)
        except Exception as exc:
            log.error("%s: linking skills into %s failed: %r", self.harness, target, exc)
            return []
        if self._run_dir is not None:
            verify_placement_and_report(self._run_dir, Path(config_dir), Path(home),
                                        extra_targets=[target])
        return [{"name": n, "description": skill_description(target / n),
                 "path": str(target / n / "SKILL.md")} for n in names]


class ClaudeCodeRunner(_SkillLinker, _ChildProcessRunner):
    """Runs one iteration on Claude Code: `python -m ralphd.harness.claude_code`
    as a child, through the same spawn path as pi.

    Per call it builds a scratch area beside the transcript
    (`<stem>.claude-scratch/`: `config/` becomes the wrapper's
    `CLAUDE_CONFIG_DIR`), links the effective skills into `config/skills`,
    writes `wrapper.json` and spawns the wrapper. `HOME` is NOT scratch: the
    wrapper and the CLI inherit the child env's `HOME` (the agent's real
    home, exactly what a pi child gets), so `~/.creds`, `~/.gitconfig`,
    `~/.ssh`, `--user` pip installs and the like persist across iterations. The
    wrapper's stdout carries pi events, handled exactly as pi's, and raw SDK
    envelopes, which `_handle_line` scrubs and appends, unwrapped, to
    `<stem>.claude.jsonl` beside the transcript. After the call `config/`
    is removed; `wrapper.json` and `stderr.log` stay.

    `run` (the run's `RunDir`) is the handle skill-placement events are
    emitted on and whose root is the hat-tool spool. `config_dir` (a path
    or a zero-argument callable returning one) and `home_fn` locate the
    skill sources exactly as `place_skills()` does.
    """

    harness = "claude-code"

    def __init__(self, workspace: Path, python_bin: str = sys.executable, *,
                 run=None, config_dir=None,
                 home_fn: Callable[[], Path] | None = None,
                 pricing: PricingSource | None = None,
                 endpoint_pricing: PricingSource | None = None):
        super().__init__(workspace, pricing=pricing)
        self.python_bin = python_bin
        # E.6: the rate source an opted-in endpoint call is metered and capped
        # by. The loop passes the run's own source here and never as `pricing`,
        # so a subscription call in a run is watched as it was without the
        # block (no rate table mid-stream).
        self._endpoint_pricing = endpoint_pricing
        self._run_dir = run
        self._config_dir = config_dir
        self._home_fn = home_fn
        # The last rate-limit report of this run (the CLI's own
        # `rate_limit_info`); carried into every later result until a newer
        # one arrives.
        self._last_rate_limit: dict | None = None
        # The SDK result's `total_cost_usd` for the call in flight.
        self.sdk_total_cost_usd: float | None = None
        # E.6: True while the call in flight is routed to the profile's
        # Anthropic-compatible endpoint (its model is a key of the block's
        # `models`): its cost is not the subscription's.
        self._endpoint_route = False
        self._raw_path: Path | None = None

    # -- pre-spawn ---------------------------------------------------------

    @staticmethod
    def _child_uid() -> int:
        """The uid the wrapper would run as: the spawn kwargs' `user`, else
        this process's effective uid."""
        user = agent_child_kwargs().get("user")
        if user is None:
            return os.geteuid()
        if isinstance(user, str):
            try:
                return pwd.getpwnam(user).pw_uid
            except KeyError:
                return -1
        return int(user)

    # -- run ---------------------------------------------------------------

    async def run(
        self,
        prompt: str,
        transcript: Path,
        model: str | None = None,
        thinking: str | None = None,
        effort: str | None = None,
        timeout_s: int = 2700,
        extra_env: dict | None = None,
        startup_timeout_s: float | None = None,
        extensions: list[str] | None = None,
        hat_tools: list | None = None,
        spend_watch: spend_caps.SpendWatch | None = None,
        cwd: Path | None = None,
        no_tools: bool = False,
        billing_basis: str | None = None,
    ) -> IterationResult:
        # `extensions` are pi's `-e` files; this harness wires hat tools
        # from `hat_tools` instead, so it ignores them.
        # E.6: an opted-in call (the resolved model is a key of the profile's
        # `anthropic_compatible` models) is not on the subscription, so it
        # neither carries nor reports the subscription's rate-limit window.
        endpoint = self._anthropic_compatible()
        self._endpoint_route = anthropic_endpoint_model(endpoint, model) is not None
        result = IterationResult(
            harness=self.harness, billing_basis=billing_basis,
            rate_limit=None if self._endpoint_route else self._last_rate_limit)
        if self._child_uid() == 0:
            result.error_message = (
                f"{CLAUDE_CODE_ROOT_REFUSAL}: the claude-code wrapper never runs "
                "as root, and the agent uid resolved to 0; run the engine with a "
                "non-root agent account (RALPHD_AGENT_USER)")
            return result
        self.sdk_total_cost_usd = None
        # Absolute: the wrapper runs with the workspace as its cwd.
        scratch = Path(os.path.abspath(
            transcript.with_name(transcript.stem + ".claude-scratch")))
        config_dir = scratch / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        try:
            skills = ([] if no_tools
                      else self._link_skills(config_dir / "skills"))
            tool_names = [getattr(t, "name", t) for t in (hat_tools or ())]
            root = getattr(self._run_dir, "root", None)
            run_root = str(root) if root is not None else None
            cli_model = model
            if cli_model and cli_model.startswith(_ANTHROPIC_PREFIX):
                cli_model = cli_model[len(_ANTHROPIC_PREFIX):]
            # E.6: a hat whose resolved model is a key of the profile's
            # `anthropic_compatible` models runs on that endpoint, under the
            # endpoint's own model name; every other hat is unchanged.
            endpoint_model = anthropic_endpoint_model(endpoint, model)
            if endpoint_model:
                cli_model = endpoint_model
            wrapper_cfg = {
                "model": cli_model,
                "thinking": thinking,
                "effort": effort,
                **({"effort_map": emap}
                   if (emap := self._effort_map(model)) else {}),
                "workspace": os.path.abspath(cwd or self.workspace),
                "no_tools": bool(no_tools),
                "config_dir": str(config_dir),
                "hat_tools": tool_names,
                "run_root": run_root,
                "skills": skills,
                "stderr_log": str(scratch / "stderr.log"),
                **({"anthropic_endpoint": True,
                    "provider": provider_of(model) or "anthropic"}
                   if endpoint_model else {}),
            }
            cfg_path = scratch / "wrapper.json"
            cfg_path.write_text(json.dumps(wrapper_cfg, indent=2) + "\n")
            cmd = [self.python_bin, "-m", CLAUDE_CODE_WRAPPER_MODULE,
                   "--config", str(cfg_path)]
            env = self._child_env(extra_env)
            # E.3: a claude-code hat never sees a token a provider declares
            # for another harness; each one's value is still scrubbed from
            # everything this runner writes.
            decls = self._declarations()
            declared = declared_token_names(decls)
            endpoint_vars = anthropic_token_names(endpoint)
            self._extra_secrets = self._declared_secret_map(
                declared | endpoint_vars, env)
            # E.6: the endpoint's declared values are read BEFORE anything is
            # stripped, so a declared name that is also another harness's
            # token (the codex default `AWS_BEARER_TOKEN_BEDROCK`, a
            # provider's `token_env`) still reaches the endpoint route.
            base_value = env.get(endpoint["baseUrlEnv"]) if endpoint_model else None
            token_value = env.get(endpoint["tokenEnv"]) if endpoint_model else None
            # ... nor the codex gateway's default token, which the wrapper
            # would strip before spawning the CLI anyway.
            for name in declared | {codex_harness.TOKEN_ENV}:
                env.pop(name, None)
            if endpoint_model:
                # E.6: the endpoint route. The declared variables become the
                # CLI's `ANTHROPIC_BASE_URL`/`ANTHROPIC_AUTH_TOKEN`, and the
                # subscription's OAuth token never reaches this child. A
                # missing one refuses the dispatch: no fallback to the
                # subscription.
                for name in (endpoint["baseUrlEnv"], endpoint["tokenEnv"]):
                    env.pop(name, None)
                env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
                env.pop("ANTHROPIC_BASE_URL", None)
                env.pop("ANTHROPIC_AUTH_TOKEN", None)
                absent = [n for n, v in ((endpoint["baseUrlEnv"], base_value),
                                         (endpoint["tokenEnv"], token_value)) if not v]
                if absent:
                    result.error_message = (
                        f"{ENDPOINT_NOT_CONFIGURED}: {', '.join(absent)} "
                        f"{'is' if len(absent) == 1 else 'are'} not set; the model "
                        f"{model!r} is routed to the profile's Anthropic-compatible "
                        f"endpoint and does not fall back to the subscription")
                    return result
                env["ANTHROPIC_BASE_URL"] = base_value
                env["ANTHROPIC_AUTH_TOKEN"] = token_value
            else:
                # An ordinary hat never sees the endpoint's token or URL.
                for name in endpoint_vars | (
                        {endpoint["baseUrlEnv"]} if endpoint else set()):
                    env.pop(name, None)
            if tool_names and run_root:
                env["RALPHD_HAT_TOOLS_RUN"] = run_root
            self._raw_path = transcript.with_name(transcript.stem + ".claude.jsonl")
            return await self._run_child(cmd, env, prompt, transcript, result,
                                         timeout_s, startup_timeout_s,
                                         model=model, spend_watch=spend_watch,
                                         cwd=cwd)
        finally:
            shutil.rmtree(config_dir, ignore_errors=True)

    def _after_child(self, pgid: int, result: IterationResult) -> None:
        """When the ladder or an interrupt ended the iteration, SIGKILL
        whatever is left of the wrapper's process group. The wrapper can
        exit on SIGINT before the Claude Code CLI it started does (a CLI
        that ignores SIGINT), and the shared path's SIGKILL covers only a
        wrapper that is still alive."""
        if not (result.timed_out or result.no_traffic_timeout or result.interrupted):
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            _killpg_not_own(pgid, signal.SIGKILL)

    # -- per line ----------------------------------------------------------

    def _handle_line(self, raw: bytes, out, result: IterationResult,
                     live_index: render_index.LiveRenderIndex,
                     transcript: Path, *, model: str | None = None) -> bool:
        """A raw SDK envelope is folded into `result`, scrubbed and appended,
        unwrapped, to `<stem>.claude.jsonl`; it is traffic unless its kind is
        a system message. Every other line is a pi event (the base hook)."""
        if RAW_ENVELOPE_TYPE.encode() in raw:
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                event = None
            if isinstance(event, dict) and event.get("type") == RAW_ENVELOPE_TYPE:
                payload = event.get("raw")
                if not isinstance(payload, dict):
                    payload = {}
                self._absorb_raw(payload, result)
                raw_path = self._raw_path or transcript.with_name(
                    transcript.stem + ".claude.jsonl")
                line = scrub_text(json.dumps(payload, ensure_ascii=False),
                                  self._extra_secrets)
                with open(raw_path, "a") as fh:
                    fh.write(line + "\n")
                return payload.get("kind") in RAW_TRAFFIC_KINDS
        return super()._handle_line(raw, out, result, live_index, transcript,
                                    model=model)

    @staticmethod
    def _mark_subscription(result: IterationResult) -> None:
        """A claude-code iteration bills against the subscription: exactly
        $0, declared free, basis `subscription`. Never `costZeroQuoted`,
        never derived from a rate table."""
        usage = result.usage
        usage.setdefault("costUSD", 0.0)
        usage["costFree"] = True
        usage["costBasis"] = state.COST_BASIS_SUBSCRIPTION

    def _account_cost(self, usage: dict, result: IterationResult,
                      pricing: PricingSource | None = None,
                      model: str | None = None) -> None:
        """Subscription cost: `costUSD` stays `0.0` whatever the message's own
        figures say, and `pricing` is never consulted.

        E.6: a call routed to the profile's Anthropic-compatible endpoint is
        metered instead: the operator's rate for the ralphd ref (`model`, never
        the endpoint's own model name) gives its cost once, and a ref without
        one is recorded as unknown. The SDK's `total_cost_usd` is a list price
        and counts nowhere."""
        if self._endpoint_route:
            _account_operator_rated(usage, result, pricing, model,
                                    derive_builtin=False)
            return
        self._mark_subscription(result)
        result.usage["costUSD"] = round(result.usage.get("costUSD", 0.0) + 0.0, 6)

    def _scan_message_end(self, msg: dict, result: IterationResult,
                          pricing: PricingSource | None,
                          model: str | None) -> None:
        """E.6: a call on the Anthropic-compatible endpoint is accounted and
        held to its caps through `endpoint_pricing` (the run's resolved source,
        which the loop hands only for that route); every other call goes
        through `pricing` exactly as before the opt-in existed."""
        if self._endpoint_route and self._endpoint_pricing is not None:
            pricing = self._endpoint_pricing
        super()._scan_message_end(msg, result, pricing, model)

    def _absorb_raw(self, payload: dict, result: IterationResult) -> None:
        kind = payload.get("kind")
        if kind == "RateLimitEvent":
            info = payload.get("rate_limit_info")
            # E.6: an endpoint call reports no subscription window.
            if isinstance(info, dict) and not self._endpoint_route:
                self._last_rate_limit = info
                result.rate_limit = info
                result.rate_limit_fresh = True
        elif kind == "ResultMessage":
            status = payload.get("api_error_status")
            if isinstance(status, int) and not isinstance(status, bool):
                result.http_status = status
            cost = payload.get("total_cost_usd")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                self.sdk_total_cost_usd = float(cost)
                if self._endpoint_route:
                    # E.6: a list price on an endpoint that bills something
                    # else; kept on the runner, counted in no bucket.
                    return
                # The SDK's list price for this call: shown apart, never
                # folded into `costUSD`.
                self._mark_subscription(result)
                result.usage["listEquivalentUSD"] = round(float(cost), 6)
        elif kind == "AssistantMessage":
            err = payload.get("error")
            if err:
                result.error_type = str(err)


def _scan_pi_line(line: bytes,
                  on_message_end: Callable[[dict], None]) -> bool:
    """Parse one pi NDJSON line and hand an assistant `message_end`'s
    message to `on_message_end`. True iff the line parsed as JSON at all."""
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return False
    if event.get("type") == "message_end":
        msg = event.get("message", {})
        if msg.get("role") == "assistant":
            on_message_end(msg)
    return True


def _scan_assistant_message(msg: dict, result: IterationResult,
                            pricing: PricingSource | None = None,
                            model: str | None = None,
                            account_cost: Callable[..., None] | None = None
                            ) -> None:
    """Fold one assistant message into `result`: error, final text, the
    model it reports, token counters, then the cost via `account_cost`
    (default `_accumulate_cost`)."""
    account_cost = account_cost or _accumulate_cost
    if msg.get("stopReason") == "error":
        result.error_message = msg.get("errorMessage", "unknown agent error")
    text = "".join(c.get("text", "") for c in msg.get("content", [])
                   if c.get("type") == "text")
    if text.strip():
        result.final_text = text
    # The LAST assistant message decides: a `length` message with no text is
    # a reply the provider cut off before it said anything usable; any later
    # message (or one that carries text) clears it again.
    result.output_truncated = (msg.get("stopReason") == "length"
                               and not text.strip())
    # Task 012 (#14): the model *pi resolved*, not the ref the
    # engine asked for -- which may be None (pi's own default),
    # exactly the case where run state used to say `model: null`
    # while every message on the wire named a concrete id.
    resolved, raw = state.model_ids(msg.get("provider"), msg.get("model"))
    if resolved:
        result.model, result.model_raw = resolved, raw
    usage = msg.get("usage") or {}
    for key in ("input", "output", "cacheRead", "cacheWrite", "totalTokens"):
        result.usage[key] = result.usage.get(key, 0) + (usage.get(key) or 0)
    # Task 050 (#14): price against the id pi *reported* when the
    # engine pinned no ref of its own. `model` is None for every
    # unpinned run (`cfg.model_for(phase)` returns None and pi
    # picks its own model) -- which is precisely the route
    # `price_strategy: aws` was written for, so keying the rate
    # lookup on the request alone meant it could never fire.
    # A pinned ref still wins: an operator naming a ref decides
    # which rate applies, even when it resolves to nothing (an
    # unknown pinned ref stays `unavailable` rather than quietly
    # borrowing the observed id's rate).
    account_cost(usage, result, pricing=pricing, model=model or result.model)


def _accumulate_cost(usage: dict, result: IterationResult,
                     pricing: PricingSource | None = None,
                     model: str | None = None) -> None:
    """Fold one message's `usage.cost.total` into `result.usage` (task 049, #10).

    A *missing* price is not a price of zero. Real gateways (and Bedrock via
    some gateways) bill plenty of tokens while reporting no `cost` block at
    all; coercing that to 0 silently understated whole runs as $0.0000 with
    no way to tell "free" from "unknown". So:

    * price reported -> add it to `costUSD`, and mark `costPriced` true
      (unless some other message in this iteration already came back
      unpriced -- see below);
    * no price but tokens were billed -> record `costPriced: false` and add
      NOTHING, so a fully-unpriced iteration has no `costUSD` key at all
      (unknown, not zero) and a mixed one keeps the priced subtotal flagged
      as partial;
    * no price and nothing billed (pi zero-fills `usage` on an in-band error,
      so a no-traffic iteration still reaches this line) -> $0 is the truth
      and the int-0 accumulation stays byte-for-byte what it always was.

    Task 052 (#10) adds one branch to the unpriced case: when a host-side
    `pricing` map knows a rate for this `model`, the cost is *derived* from
    the token counters. It accumulates into a SEPARATE `costDerivedUSD`
    field marked `costDerived: true` -- never folded into `costUSD`, so "the
    provider quoted this" and "we computed this from a local rate table" stay
    distinguishable in the stored contract and on every surface. `costPriced`
    stays `false` either way (the provider still quoted nothing), and
    `costDerived: false` means at least one unpriced message had no rate, so
    part of this iteration's cost remains genuinely unknown.
    Task 049 (v0.6, steering 001) adds the *implausible zero*: this same
    gateway was later observed quoting `cost.total: 0` for 505 628 billed
    tokens (pi zero-fills the block when the resolved model definition carries
    no rates -- `artifacts/reports/pricing-anomaly.md`), which the rules above
    recorded as `costPriced: true` and every surface rendered as `$0.00`. A
    zero money quote next to billed tokens is therefore treated exactly like
    an absent one (unpriced, derivable), plus a `costZeroQuoted: true` marker
    and a warning naming the anomaly. The single exception is declared, never
    inferred: `pricing.free` patterns (`PricingMap.is_free`) mark the usage
    `costFree: true` and keep the honest `$0.00`.

    `model` is what the CALLER decided this message should be priced as: the
    ref the engine requested if it pinned one, else the id pi reported having
    resolved (task 050 -- see `_scan_line`). This function does not choose
    between them; it only ever looks up the one id it was given.
    """
    cost = (usage.get("cost") or {}).get("total")
    billed = sum(int(usage.get(k) or 0) for k in state.COST_TOKEN_KEYS)
    declared_free = bool(pricing and pricing.is_free(model))
    # A quote of exactly 0 for billable tokens is only believed when the route
    # declares itself free; otherwise it is a missing price, not a price.
    zero_quote = (cost is not None and not cost and billed and not declared_free)
    if cost is not None and not zero_quote:
        result.usage["costUSD"] = round(result.usage.get("costUSD", 0) + cost, 6)
        result.usage.setdefault("costPriced", True)
        if billed and not cost:
            # record the declaration alongside the zero, so a later reader
            # (state.is_zero_quote, the status.json rollup) can tell this $0
            # from the anomaly without access to the config
            result.usage["costFree"] = True
        return
    if not billed:
        # no price and nothing billed: $0 is the truth, byte-for-byte as before
        result.usage["costUSD"] = round(result.usage.get("costUSD", 0) + 0, 6)
        return
    result.usage["costPriced"] = False
    if zero_quote:
        result.usage["costZeroQuoted"] = True
        # E.7: on a subscription route a $0 quote is the expected price, so
        # the anomaly notice is not given; every other basis warns as before.
        if result.billing_basis != state.COST_BASIS_SUBSCRIPTION:
            log.warning("cost: %s (model=%s, %d tokens)",
                        state.COST_ZERO_QUOTE_NOTICE, model or "unknown",
                        billed)
    derived = pricing.derive(usage, model) if pricing else None
    if derived is None:
        result.usage["costDerived"] = False
    else:
        result.usage["costDerivedUSD"] = round(
            result.usage.get("costDerivedUSD", 0.0) + derived, 6)
        result.usage.setdefault("costDerived", True)


def _account_operator_rated(usage: dict, result: IterationResult,
                            pricing: PricingSource | None, model: str | None,
                            *, derive_builtin: bool = True) -> None:
    """Metered cost of one message that quotes no price (codex; a claude-code
    call on an Anthropic-compatible endpoint, E.6): `costBasis` is `metered`;
    a rate in the operator's `pricing:` map for `model` gives `costUSD`
    (`costPriced`), a route the operator declared `free:` is a priced `$0`,
    and anything else is unpriced, never free: with `derive_builtin` a rate
    only a built-in table knows is derived (`costDerivedUSD`); without it
    the tokens are recorded as an unknown cost."""
    result.usage["costBasis"] = state.COST_BASIS_METERED
    billed = sum(int(usage.get(k) or 0) for k in state.COST_TOKEN_KEYS)
    if billed and pricing is not None:
        amount = None
        if pricing.is_free(model):
            amount = 0.0
            result.usage["costFree"] = True
        elif pricing.table_for(model) == OPERATOR_TABLE:
            amount = pricing.derive(usage, model)
        if amount is not None:
            result.usage["costUSD"] = round(
                result.usage.get("costUSD", 0) + amount, 6)
            result.usage.setdefault("costPriced", True)
            return
    _accumulate_cost(usage, result, pricing=pricing if derive_builtin else None,
                     model=model)


# The wrapper module `CodexRunner` spawns.
CODEX_WRAPPER_MODULE = "ralphd.harness.codex"


def _is_json_object(raw: bytes) -> bool:
    """True iff the line decodes as one JSON object."""
    stripped = raw.strip()
    if not stripped.startswith(b"{"):
        return False
    try:
        return isinstance(json.loads(stripped), dict)
    except ValueError:
        return False


class CodexRunner(_SkillLinker, _ChildProcessRunner):
    """Runs one iteration on the Codex CLI: `python -m ralphd.harness.codex`
    as a child, through the same spawn path as pi and claude-code.

    The runner is registered in `LoopSupervisor._runners` under `"codex"` and
    takes the hat's tool names as `hat_tools` (not pi `extensions`), exactly
    like `ClaudeCodeRunner`. It never imports the Claude Agent SDK.

    Per call it builds a scratch area beside the transcript
    (`<stem>.codex-scratch/`): `codex-home/` is the wrapper's `CODEX_HOME`
    (an existing, empty directory; the wrapper writes `config.toml` into it
    and nothing else), `skills/` holds the linked skills the wrapper lists in
    the prompt's skills index, and `wrapper.json` and `stderr.log` stay. The
    headers pi's `models.json` carries for the model's provider (a profile's
    and `--llm-header` ones) are credentials when they come from a `${env:}`
    reference, so their values travel in the wrapper's environment
    (`RALPHD_CODEX_HEADER_<n>`); `wrapper.json` and the config's
    `env_http_headers` hold only header name -> variable name.
    `codex-home/` and `skills/` are removed in a `finally`.
    The wrapper's stdout carries pi events, handled exactly as pi's, and raw
    Codex envelopes, which `_handle_line` scrubs and appends, unwrapped, to
    `<stem>.codex.jsonl` beside the transcript.
    """

    harness = "codex"

    def __init__(self, workspace: Path, python_bin: str = sys.executable, *,
                 run=None, config_dir=None,
                 home_fn: Callable[[], Path] | None = None,
                 pricing: PricingSource | None = None):
        super().__init__(workspace, pricing=pricing)
        self.python_bin = python_bin
        self._run_dir = run
        self._config_dir = config_dir
        self._home_fn = home_fn
        self._raw_path: Path | None = None
        self._stderr_log: Path | None = None
        self._header_secrets: dict[str, str] = {}

    def _provider_headers(self, model: str | None) -> dict[str, str]:
        """The headers pi's `models.json` carries for `model`'s provider."""
        if not model or "/" not in model:
            return {}
        home = self._home_fn() if self._home_fn is not None else ambient_home()
        try:
            doc = json.loads((Path(home) / ".pi" / "agent" / "models.json").read_text())
        except (OSError, ValueError):
            return {}
        providers = doc.get("providers") if isinstance(doc, dict) else None
        pcfg = providers.get(model.split("/", 1)[0]) if isinstance(providers, dict) else None
        headers = pcfg.get("headers") if isinstance(pcfg, dict) else None
        if not isinstance(headers, dict):
            return {}
        return {str(k): str(v) for k, v in headers.items()}

    async def run(
        self,
        prompt: str,
        transcript: Path,
        model: str | None = None,
        thinking: str | None = None,
        effort: str | None = None,
        timeout_s: int = 2700,
        extra_env: dict | None = None,
        startup_timeout_s: float | None = None,
        extensions: list[str] | None = None,
        hat_tools: list | None = None,
        spend_watch: spend_caps.SpendWatch | None = None,
        cwd: Path | None = None,
        no_tools: bool = False,
        billing_basis: str | None = None,
    ) -> IterationResult:
        # `extensions` are pi's `-e` files; this harness wires hat tools
        # from `hat_tools` instead, so it ignores them.
        result = IterationResult(harness=self.harness,
                                 billing_basis=billing_basis)
        # Absolute: the wrapper runs with the workspace as its cwd.
        scratch = Path(os.path.abspath(
            transcript.with_name(transcript.stem + ".codex-scratch")))
        codex_home = scratch / "codex-home"
        skills_dir = scratch / "skills"
        codex_home.mkdir(parents=True, exist_ok=True)
        try:
            skills = [] if no_tools else self._link_skills(skills_dir)
            tool_names = [getattr(t, "name", t) for t in (hat_tools or ())]
            root = getattr(self._run_dir, "root", None)
            run_root = str(root) if root is not None else None
            # A profile header's value may be a credential (a `${env:}` or
            # `${file:}` reference, already resolved in models.json). It goes
            # to the wrapper in the environment only; wrapper.json and
            # config.toml carry the variable's name (`env_http_headers`).
            header_names, header_values = codex_header_env(
                self._provider_headers(model))
            self._header_secrets = {
                header_values[var]: f"codex-header:{name}"
                for name, var in header_names.items()
                if len(header_values[var]) >= MIN_SECRET_LEN}
            # E.3: the variable names the model's provider declares for its
            # endpoint and token (None: the codex harness's defaults).
            decls = self._declarations()
            base_env, token_env = declared_env_names(decls, model)
            wrapper_cfg = {
                "model": model,
                "thinking": thinking,
                "effort": effort,
                **({"effort_map": emap}
                   if (emap := self._effort_map(model)) else {}),
                "workspace": os.path.abspath(cwd or self.workspace),
                "no_tools": bool(no_tools),
                "codex_home": str(codex_home),
                "headers": header_names,
                **({"base_url_env": base_env} if base_env else {}),
                **({"token_env": token_env} if token_env else {}),
                "hat_tools": tool_names,
                "run_root": run_root,
                "skills": skills,
            }
            cfg_path = scratch / "wrapper.json"
            cfg_path.write_text(json.dumps(wrapper_cfg, indent=2) + "\n")
            os.chmod(cfg_path, 0o600)
            cmd = [self.python_bin, "-m", CODEX_WRAPPER_MODULE,
                   "--config", str(cfg_path)]
            env = self._child_env(extra_env)
            # E.3: a token another provider declares stays out of this hat's
            # env; only the model's own declared token (and endpoint) reach it.
            if token_env:
                self._header_secrets.update(
                    self._declared_secret_map({token_env}, env))
            # E.6: nor the Anthropic-compatible endpoint's token -- unless it
            # is the very variable this hat's own route reads.
            hidden = (other_token_names(decls, model) | anthropic_token_names(
                self._anthropic_compatible())) - {token_env or codex_harness.TOKEN_ENV}
            self._header_secrets.update(self._declared_secret_map(hidden, env))
            for name in hidden:
                env.pop(name, None)
            # ... and what the wrapper strips before it spawns `codex` (the
            # Claude OAuth token, other routing variables, the gateway
            # defaults when the provider declares its own names) never reaches
            # the wrapper process either.
            codex_harness.strip_for_codex(env, base_env or codex_harness.BASE_URL_ENV,
                                          token_env or codex_harness.TOKEN_ENV)
            env.update(header_values)
            if tool_names and run_root:
                env["RALPHD_HAT_TOOLS_RUN"] = run_root
            self._raw_path = transcript.with_name(transcript.stem + ".codex.jsonl")
            self._stderr_log = scratch / "stderr.log"
            # The runner is the log's only writer (`_append_stderr`).
            self._stderr_log.touch(mode=0o600)
            return await self._run_child(cmd, env, prompt, transcript, result,
                                         timeout_s, startup_timeout_s,
                                         model=model, spend_watch=spend_watch,
                                         cwd=cwd)
        finally:
            shutil.rmtree(codex_home, ignore_errors=True)
            shutil.rmtree(skills_dir, ignore_errors=True)

    def _account_cost(self, usage: dict, result: IterationResult,
                      pricing: PricingSource | None = None,
                      model: str | None = None) -> None:
        """Metered cost. `codex` quotes no price, so a message's tokens are
        priced from the host-side source: a rate in the operator's `pricing:`
        map gives `costUSD` (`costPriced`); a rate only a built-in table knows
        is derived through `derive` (`costDerivedUSD`, `costDerived`) exactly
        as pi's unpriced calls are; a model with no rate stays unpriced
        (`costPriced: false`, no `costUSD`), never free; a route the operator
        declared `free:` is a priced `$0`. `costBasis` is `metered`; the payer
        is stamped by the loop from `billing_for("codex")`."""
        _account_operator_rated(usage, result, pricing, model)

    def _after_child(self, pgid: int, result: IterationResult) -> None:
        """When the ladder or an interrupt ended the iteration, SIGKILL
        whatever is left of the wrapper's process group (the wrapper can exit
        before the `codex` it started does).

        An `iteration_timeout_s` kill (`timed_out`) also discards the reply
        text: a completion claim the agent streamed before the cap (a
        `verdict` line or the whole-plan marker) belongs to an iteration that
        never finished, so the engine never reads it. Workspace edits stay.

        Any other reply text is masked through `scrub_text` with the live
        redaction map and the header secrets, the same call every file this
        runner writes goes through: the wrapper masks only the values it
        knows (the token and the header values), so a redaction-map secret
        the agent echoed is masked here before the engine reads `final_text`."""
        if result.timed_out:
            result.final_text = ""
        elif result.final_text:
            result.final_text = scrub_text(result.final_text, self._header_secrets)
        if not (result.timed_out or result.no_traffic_timeout or result.interrupted):
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            _killpg_not_own(pgid, signal.SIGKILL)

    def _append_stderr(self, text: str) -> None:
        """One stderr line (`codex`'s or the wrapper's own), through
        `scrub_text` with the live redaction map, onto the scratch
        `stderr.log`. Nothing else writes that file: the line is masked
        before it reaches disk, never after."""
        if self._stderr_log is None:
            return
        if text and not text.endswith("\n"):
            text += "\n"
        with open(self._stderr_log, "a") as fh:
            fh.write(scrub_text(text, self._header_secrets))

    def _handle_line(self, raw: bytes, out, result: IterationResult,
                     live_index: render_index.LiveRenderIndex,
                     transcript: Path, *, model: str | None = None) -> bool:
        """A raw Codex envelope is scrubbed and appended, unwrapped, to
        `<stem>.codex.jsonl`; it is traffic when `is_traffic` says so. A
        stderr envelope's line, and any line that is not a JSON object (what
        the wrapper's process wrote straight to fd 2, which the spawn merges
        into stdout), goes to `stderr.log` through `_append_stderr`. Every
        other line is a pi event (the base hook)."""
        if not _is_json_object(raw):
            self._append_stderr(raw.decode("utf-8", errors="replace"))
            return False
        if b'"ralphd.codex_' in raw:
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                event = None
            if isinstance(event, dict) and event.get("type") == CODEX_STDERR_ENVELOPE_TYPE:
                self._append_stderr(str(event.get("line") or ""))
                return False
            if isinstance(event, dict) and event.get("type") == CODEX_RAW_ENVELOPE_TYPE:
                payload = event.get("raw")
                raw_path = self._raw_path or transcript.with_name(
                    transcript.stem + ".codex.jsonl")
                line = scrub_text(json.dumps(payload, ensure_ascii=False),
                                  self._header_secrets)
                with open(raw_path, "a") as fh:
                    fh.write(line + "\n")
                return codex_is_traffic(payload)
        return super()._handle_line(raw, out, result, live_index, transcript,
                                    model=model)
