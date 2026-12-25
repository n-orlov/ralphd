"""Engine entrypoint: run the loop + API server in one process (PID 1)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import socket
import sys
from pathlib import Path

import uvicorn

from .. import __version__
from . import docker_access, privsep
from .api import create_app
from .config import CONFIG_DIR, RUN_DIR, WORKSPACE_DIR, JobConfig
from .creds import place_creds
from .llm import UnroutableHatModel, check_hat_routes, read_builtin_providers
from .llm import current_env as current_llm_env
from .loop import LoopSupervisor
from .privsep import agent_child_kwargs, separate_engine_identity
from .redact import refresh_redaction_map
from .skills import ambient_home, place_skills, verify_placement_and_report
from .state import (CURRENT_SCHEMA_VERSION, EXHAUSTED_STATE, RunDir, RunDirLocked,
                    SchemaVersionTooNew, utcnow)

log = logging.getLogger("ralphd")

# One log configuration for the whole process, called both from main() -- so
# the uid-boundary line privsep logs before anything else happens is formatted
# and levelled like every other engine line -- and from amain(), which is
# still where an in-process caller (tests, an embedder) enters. basicConfig is
# a no-op once handlers exist, so the second call changes nothing.
LOG_FORMAT = "%(asctime)s %(name)s %(levelname)s %(message)s"


def _configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)

# Distinct, documented exit code for "another live engine already holds this
# run dir's lock" (PRD req 29b). Kept apart from the job-outcome codes used
# by amain()'s normal return (0 succeeded, 1 not-succeeded, 2 missing PRD).
EXIT_RUN_DIR_LOCKED = 3

# Distinct, documented exit code for "this run dir's recorded schemaVersion
# is newer than this engine build knows how to run against" (PRD req 18).
EXIT_SCHEMA_TOO_NEW = 4

# Distinct, documented exit code for "a configured hat's model has no route
# in this profile" (task 009, PRD requirement D, #60 pillar 4) -- fails at
# start, before iteration 1, never at dispatch.
EXIT_UNROUTABLE_HAT_MODEL = 5

# PRD A.3: the docker proxy could not start. The engine ends before the first
# iteration and never falls back to the raw docker socket.
EXIT_DOCKER_PROXY = 6


def _version() -> str:
    """The version of the code that is running, not of the metadata beside it.

    This used to read `importlib.metadata.version("ralphd")`, which is the
    version recorded when the distribution was *installed*: in an editable
    checkout whose version literal has moved on (or a run from a source tree
    with no dist-info at all) it disagreed with the very same number
    `GET /version` reports from `ralphd.__version__`, and could answer
    "unknown". One source of truth -- the package literal -- so
    `ralphd-engine --version`, `ralphctl --version` and `GET /version`
    cannot tell three stories (tests/test_packaging_metadata.py).
    """
    return __version__


def build_arg_parser() -> argparse.ArgumentParser:
    """Real argument parsing so --help/--version are self-contained and safe.

    ralphd-engine takes no positional arguments in normal operation (it is
    entirely configured via RALPHD_* environment variables and the mounted
    /config directory), but --help/--version must work with zero side
    effects: no directories created, no server started, no port bound.
    """
    parser = argparse.ArgumentParser(
        prog="ralphd-engine",
        description=(
            "ralphd engine: runs one job's iteration loop and HTTP API "
            "inside the container. Configured entirely via RALPHD_* "
            "environment variables and the mounted /config directory."
        ),
    )
    parser.add_argument(
        "--version", action="version", version=f"ralphd-engine {_version()}"
    )
    # `ralphctl llm test` runs `ralphd-engine --llm-ping --harness H --model
    # M [--timeout S]` in a throwaway container: one ping through the runner,
    # one JSON verdict line, no loop, no API, no run dir (engine/llm_ping.py).
    parser.add_argument(
        "--llm-ping", nargs=argparse.REMAINDER, metavar="ARG", default=None,
        help="send one ping through the runner and print the verdict as one "
             "JSON line; the remaining arguments are --harness, --model and "
             "--timeout (see engine/llm_ping.py)",
    )
    return parser


def _seed_iteration_budget(cfg: JobConfig, run: RunDir) -> None:
    """Task 010 (#51): the effective iteration budget at startup is
    max(status.json's recorded `iterationsBudget`, job.yaml's `iterations`),
    never job.yaml's alone.

    Without this, an operator top-up (`PATCH /config/budget` /
    `ralphctl budget`) is silently undone the moment the container restarts:
    the engine re-reads the read-only-mounted job.yaml from scratch and
    forgets the live change status.json already recorded. A status.json
    figure below job.yaml's (the ordinary case: no top-up ever happened, or
    an operator raised job.yaml itself for a resume) must NOT win -- job.yaml
    is allowed to raise the floor, just never to lower a ceiling the run
    already earned.

    Called once, before the loop starts, so `cfg.iterations` (and thus
    `budget_left()`, `GET /config`, `GET /status`) sees the winner from the
    very first iteration -- and exactly once, so the log/event pair below
    cannot fire twice for one process.
    """
    status_budget = run.read_status().get("iterationsBudget")
    job_budget = cfg.iterations
    if isinstance(status_budget, int) and status_budget > job_budget:
        cfg.iterations = status_budget
        source = "status.json"
    else:
        source = "job.yaml"
    log.info("iteration budget seeded from %s: status.json=%s job.yaml=%s "
             "-> effective=%s", source, status_budget, job_budget, cfg.iterations)
    run.emit("budget_seeded", statusJsonIterations=status_budget,
             jobYamlIterations=job_budget, effectiveIterations=cfg.iterations,
             source=source)


def _seed_rate_limit_max_wait(cfg: JobConfig, run: RunDir) -> None:
    """v0.30 F.3: the effective rate-limit wait ceiling at startup is
    max(status.json's recorded `rateLimitMaxWaitS`, job.yaml's
    `rate_limit_max_wait_s`) -- `_seed_iteration_budget`'s winner rule, for
    the same reason: an in-flight raise (`PATCH /config/budget`
    `rateLimitMaxWaitS` / `ralphctl budget <run> --rate-limit-wait +N`)
    survives a container restart, and job.yaml may raise the floor but never
    lower a ceiling the run already earned. Called once, before the loop
    starts."""
    status_ceiling = run.read_status().get("rateLimitMaxWaitS")
    job_ceiling = cfg.rate_limit_max_wait_s
    if (isinstance(status_ceiling, int) and not isinstance(status_ceiling, bool)
            and status_ceiling > job_ceiling):
        cfg.rate_limit_max_wait_s = status_ceiling
        source = "status.json"
    else:
        source = "job.yaml"
    log.info("rate-limit wait ceiling seeded from %s: status.json=%s "
             "job.yaml=%s -> effective=%s", source, status_ceiling, job_ceiling,
             cfg.rate_limit_max_wait_s)


async def _run_on_complete_cmd(cfg: JobConfig, run: RunDir, final_state: str) -> None:
    """Run the operator-supplied `on_complete_cmd` shell hook exactly once,
    after the job has reached a terminal state (PRD req 26). Receives
    RALPHD_RUN_ID / RALPHD_STATE / RALPHD_VERDICT env vars alongside the
    process's own environment. Never raises: any failure (nonzero exit,
    command not found, etc.) is logged as an event and otherwise ignored --
    it must never affect the job's verdict or this engine's own exit code."""
    if not cfg.on_complete_cmd:
        return
    verdict = run.read_status().get("verdict")
    env = dict(os.environ)
    env["RALPHD_RUN_ID"] = cfg.run_id
    env["RALPHD_STATE"] = final_state
    env["RALPHD_VERDICT"] = "" if verdict is None else str(verdict)
    try:
        proc = await asyncio.create_subprocess_shell(
            cfg.on_complete_cmd, env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            # Task 020 (#48): the hook is agent-supplied shell, so it runs
            # under the same uid boundary as an iteration -- inheriting the
            # engine's root real uid would hand it back the ability to
            # signal the engine (and to become root).
            **agent_child_kwargs())
        stdout, stderr = await proc.communicate()
        if proc.returncode == 0:
            log.info("on_complete_cmd finished (rc=0)")
            run.emit("log", message="on_complete_cmd finished (rc=0)")
        else:
            tail = (stderr or stdout or b"").decode(errors="replace")[-500:]
            log.error("on_complete_cmd exited %d: %s", proc.returncode, tail)
            run.emit("log", level="error",
                     message=f"on_complete_cmd exited {proc.returncode}: {tail}")
    except Exception as exc:  # e.g. shell/exec failure -- never propagate
        log.error("on_complete_cmd failed to run: %r", exc)
        run.emit("log", level="error",
                 message=f"on_complete_cmd failed to run: {exc!r}")


def _end_startup_on_record_write_fault(cfg: JobConfig, run: RunDir,
                                       fault: privsep.RecordWriteFault) -> None:
    """H.3 (task 020): end a start whose record migration was blocked with
    the same resumable `record_write` fault a failed record write ends a
    running job with (`LoopSupervisor._end_on_record_write_fault`): state
    `aborted`, `faultClass: "record_write"`, one `run.fault` event. The
    approach and every counter in status.json stay as they were, so
    `ralphctl resume` continues the same approach once the record directory
    can be repaired. Nothing here reads or writes the task record, and the
    directory holding it keeps its owner and mode: only an unseeded record
    mount is handed back (`privsep.release_unseeded_record_mount`)."""
    reason = (f"infra fault: record_write -- {fault}. The authoritative task "
              f"record was left where it is and nothing was planned; "
              f"`ralphctl resume` migrates it once its directory can be "
              f"repaired.")
    log.error("%s", reason)
    print(f"ralphd-engine: {reason}", file=sys.stderr)
    run.emit("run.fault", faultClass=privsep.RecordWriteFault.FAULT_CLASS,
             reason=reason, path=str(fault.path))
    run.emit("log", level="error", message=reason)
    run.emit("state", state="aborted")
    run.update_status(runId=cfg.run_id, state="aborted", verdict="unverified",
                      phase=None, currentIteration=None,
                      pendingTerminalState=None, endedAt=utcnow(),
                      reason=reason,
                      faultClass=privsep.RecordWriteFault.FAULT_CLASS)
    # The shutdown funnel's release (`amain()`'s last steps) narrowed to what
    # a blocked start may touch: an EMPTY mount the migration re-protected is
    # handed back so a host-side `ralphctl rm` can still remove it. Without a
    # mount the record's own directory is the run-dir location, and it stays
    # exactly as the start found it (never chowned to the agent, never
    # widened), as does a mount that still holds a record.
    privsep.release_unseeded_record_mount(run)


def _end_startup_without_docker_proxy(
        run: RunDir, lock_fh, fault: docker_access.ProxyStartError) -> int:
    """End a start whose docker proxy could not come up: the reason on stderr
    and in a `log` event, and no status write, so there is no `createdAt` and
    no ending that never happened."""
    reason = f"the docker proxy could not start: {fault}"
    print(f"ralphd-engine: {reason}", file=sys.stderr)
    log.error("%s", reason)
    run.emit("log", level="error", message=reason)
    # As at any other end: hand the protected mounts back to the host user.
    privsep.release_protected_tasks_dir(run)
    privsep.release_run_secrets_dir()
    lock_fh.close()
    return EXIT_DOCKER_PROXY


async def amain() -> int:
    started: list[docker_access.DockerProxy] = []
    try:
        return await _amain(started)
    finally:
        # The proxy serves through the reap, the completion command and
        # idling, and stops with the engine, also on a way out that never
        # reached the shutdown funnel.
        for proxy in started:
            proxy.stop()


async def _amain(started: list) -> int:
    _configure_logging()
    cfg = JobConfig.load()
    run = RunDir(Path(os.environ.get("RALPHD_RUN_DIR", str(RUN_DIR))))
    try:
        lock_fh = run.acquire_lock()
    except RunDirLocked as exc:
        print(f"ralphd-engine: {exc}", file=sys.stderr)
        log.error("%s", exc)
        return EXIT_RUN_DIR_LOCKED
    try:
        run.check_schema_version()
    except SchemaVersionTooNew as exc:
        print(f"ralphd-engine: {exc}", file=sys.stderr)
        log.error("%s", exc)
        lock_fh.close()
        return EXIT_SCHEMA_TOO_NEW

    _seed_iteration_budget(cfg, run)
    # v0.39 (#321): a run dir with iteration records and no spend counters
    # (0.38) gets them rebuilt from those records before anything reads them.
    run.seed_spend()
    _seed_rate_limit_max_wait(cfg, run)
    # Task 004 (requirement B, #202): lift an existing run's authoritative
    # task record into the ancestor-protected, bind-mounted record
    # directory (`privsep.task_record_dir()`) before ANY other code reads
    # or writes tasks.json -- and, being here, before the API is listening
    # and long before an iteration exists to plant anything. A no-op for a
    # fresh run (no record yet) and for a container with no record mount
    # (the documented degrade). This is what lets the read path trust the
    # protected copy alone, with no fallback onto an agent-writable
    # location.
    try:
        privsep.migrate_task_record(run)
    except privsep.RecordWriteFault as fault:
        # H.3 (task 020): the authoritative record could not be migrated
        # (or its directory re-asserted). Startup ends here, before the API
        # listens and before any hat exists: no planner may write a
        # replacement plan into an empty mount.
        _end_startup_on_record_write_fault(cfg, run, fault)
        lock_fh.close()
        return 1
    # Task 005 (requirement C, #202's third instance): chown the petition
    # MAC key store's mount point root-owned before anything else runs --
    # same placement rationale as `migrate_task_record` above (before the
    # API is listening, before any iteration exists to race it). A no-op
    # for the documented degrades (no boundary, an operator override, or
    # no mount at all).
    privsep.protect_run_secrets_dir()
    # Task 020 (requirement F bullet 4): fold a pre-0.9 run dir's
    # `vigilant-verified.json` sidecar into the task record before anything
    # else touches tasks.json. A no-op for any run dir that never had
    # vigilant mode on; the sidecar is only deleted once the fold is known
    # to have preserved what it named (task 005/#75) -- otherwise it is left
    # in place rather than destroyed alongside a lost verification.
    run.migrate_legacy_vigilant_verified()
    # v0.36 H.1 (compatibility only): a run directory 0.35 left at
    # `timed_out`, or `paused` on a reason v0.36 retired, is loaded as the
    # `exhausted` / `awaiting_input` state it now is. Runs before the startup
    # status write below so that write finds, and keeps, the migrated state.
    run.migrate_legacy_stop_state(
        timeout_min=cfg.input_timeout_min,
        cure_pass_ceiling=cfg.cure_pass_ceiling)

    workspace = Path(os.environ.get("RALPHD_WORKSPACE_DIR", str(WORKSPACE_DIR)))
    workspace.mkdir(parents=True, exist_ok=True)
    # PRD A.3: before anything runs as the agent (the credentials' setup
    # script is the first), shut it out of the raw docker socket.
    if docker_access.wanted():
        try:
            docker_access.shut_raw_socket_dir()
        except docker_access.ProxyStartError as fault:
            return _end_startup_without_docker_proxy(run, lock_fh, fault)
    # Task 006 (#83 class): resolve the engine's own ambient home ONCE,
    # explicitly, and thread it through every startup call that used to
    # default it internally (place_creds, refresh_redaction_map) -- the
    # same discipline place_skills()/check_hat_routes() already have.
    _skills_home = ambient_home()
    place_creds(CONFIG_DIR, home=_skills_home)
    place_skills(CONFIG_DIR, home=_skills_home)
    verify_placement_and_report(run, CONFIG_DIR, _skills_home)
    # Build the in-memory-only secret-redaction set (task 060) now that
    # creds are placed -- covers both process/LLM env and placed cred file
    # values from the very first iteration onward.
    refresh_redaction_map(home=_skills_home)

    if not run.prd_file.exists():
        prd_src = CONFIG_DIR / "prd.md"
        # Task 024 (#180 class, requirement E.2's own docker test surfaced
        # this): reading `prd.md` out of `CONFIG_DIR` is blocked by the same
        # uid mismatch `JobConfig.load()` (task 023, E.1) already borrows
        # `privsep.root_for_write()` for -- same borrow, same reason. Only
        # the *read* is elevated; `run.prd_file.write_text()` below stays
        # outside the borrow so the copy in the run dir is agent-owned, not
        # root-owned.
        with privsep.root_for_write():
            prd_text = prd_src.read_text() if prd_src.exists() else None
        if prd_text is not None:
            run.prd_file.write_text(prd_text)
        else:
            log.error("no PRD at %s or %s", run.prd_file, prd_src)
            return 2

    # Task 009 (PRD requirement D, #60 pillar 4): fail fast, before
    # iteration 1, when a configured hat's model has no route in this
    # profile -- reads `~/.pi/agent/models.json` (the same ambient home
    # place_skills() just used) locally; no gateway call, so this never
    # makes `start` depend on network health. A typo in one hat's ref must
    # surface here, not three hours in on that hat's first dispatch.
    try:
        # E.3: with the env a hat's child inherits, so a codex hat whose
        # provider declares an endpoint/token variable that is not set is
        # refused here, not at its first dispatch.
        check_hat_routes(cfg, home=_skills_home,
                         builtin_providers=read_builtin_providers(CONFIG_DIR),
                         env={**os.environ, **current_llm_env()})
    except UnroutableHatModel as exc:
        print(f"ralphd-engine: {exc}", file=sys.stderr)
        log.error("%s", exc)
        run.emit("log", level="error", message=str(exc))
        lock_fh.close()
        return EXIT_UNROUTABLE_HAT_MODEL

    # PRD A.3: the docker proxy comes up after every other startup check and
    # before the write that sets `createdAt`, so an engine refused above has
    # not touched the socket directory, and a proxy that cannot start leaves no
    # run that looks started.
    if docker_access.wanted():
        try:
            started.append(docker_access.start(cfg.run_id))
        except docker_access.ProxyStartError as fault:
            return _end_startup_without_docker_proxy(run, lock_fh, fault)
        run.emit("docker_access.labels", **started[0].labels)
        started[0].supervise(run.emit)

    # Task 017 (requirement... reconstruct FSM position from disk on
    # resume): every process start used to write `state="starting"`
    # unconditionally, including over a run dir a prior, crashed episode
    # had already left `finishing` (settled outcome, reflect unwind not
    # yet promoted -- `_finish()`/`run_job()`). That clobbered the one
    # field `run_job()`'s resume check reads BEFORE `LoopSupervisor` is
    # even constructed, so `_promote_recorded_finishing_state` -- code
    # written specifically for this restart -- could never actually run
    # through the real engine binary; only the in-process unit tests that
    # construct `LoopSupervisor` directly and skip `amain()` ever saw it
    # fire. `finishing` is the one prior state worth preserving here:
    # every other state (`running`, a stale terminal state after a budget
    # bump, or none at all for a fresh run dir) is unconditionally
    # overwritten again within moments by `_run_job_core`'s own first
    # statement (`state="running"`) or by `run_job()` itself, so nothing
    # else needs special handling at this one call site.
    _preserved_state = run.read_status().get("state")
    run.update_status(runId=cfg.run_id,
                      state=(_preserved_state
                             if _preserved_state in ("finishing",
                                                     "awaiting_input",
                                                     "exhausted")
                             else "starting"),
                      createdAt=utcnow(),
                      schemaVersion=CURRENT_SCHEMA_VERSION,
                      # Task 012 (#5): health/infraWait are part of the status
                      # contract from the very first write, so a consumer never
                      # has to treat their absence as a third case. `state`
                      # deliberately does NOT grow a "degraded" value -- that
                      # would break every consumer's terminal-state logic.
                      health="ok", infraWait=None,
                      # v0.30 F.2: likewise the rate-limit wait.
                      rateLimitWait=None,
                      # v0.30 G.2: and the pause's sub-reason.
                      pauseDetail=None,
                      # v0.36 A.3: who holds a `paused` run (null otherwise).
                      pausedBy=None, pauseNote=None,
                      # Task 006 (#16): the approach *denominator*, written
                      # with the very first status write rather than only when
                      # the loop reaches `running`, so no surface has to
                      # assemble `approach n/m` from status.json plus a second
                      # `GET /config` call -- and a job that dies before the
                      # loop ever starts still carries its budget.
                      # LoopSupervisor re-asserts it on the move to `running`;
                      # both writes read the same cfg field.
                      maxApproaches=cfg.max_approaches)
    loop = LoopSupervisor(cfg, run, workspace)
    app = create_app(cfg, run, loop)

    port = int(os.environ.get("RALPHD_PORT", "7777"))
    # RALPHD_BIND is set by `ralphctl start --network host`: with the host's
    # network namespace there is no docker port-publish boundary, so binding
    # 0.0.0.0 would expose the API on every host interface -- bind only the
    # address the operator asked for instead.
    bind = os.environ.get("RALPHD_BIND", "0.0.0.0")
    # A start never leaves a previous episode's port behind: `api.port` names
    # the port this process is serving or does not exist.
    (run.root / "api.port").unlink(missing_ok=True)
    server = _PortReportingServer(uvicorn.Config(app, host=bind, port=port,
                                                 log_level="warning"),
                                  run.root)
    sockets = None
    if port == 0:
        # `RALPHD_PORT=0` asks the kernel for the port. The engine binds and
        # listens on the socket itself (so the number is known and the
        # connection backlog is live before anything can read it) and hands
        # it to uvicorn, instead of a caller probing for a free port and
        # racing every other process for it.
        sock = socket.socket(socket.AF_INET6 if ":" in bind else socket.AF_INET)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((bind, 0))
        sock.listen(2048)
        port = sock.getsockname()[1]
        sockets = [sock]
    api_task = asyncio.create_task(server.serve(sockets=sockets))
    log.info("API listening on %s:%d (auth=%s, controlAuth=%s)", bind, port,
              bool(cfg.api_token), bool(cfg.control_token))

    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        # Task 015 (#46): `abort_on_signal`, not `abort` -- a signal nobody
        # claimed through the API is recorded as a *self-inflicted*
        # termination (with the last tool call before it as evidence), so a run
        # shot from inside its own container is still eligible for auto-resume
        # while an operator's abort remains one auto-resume never resurrects.
        asyncio.get_running_loop().add_signal_handler(
            sig, lambda s=sig: (loop.abort_on_signal(s), stop.set()))

    job_task = asyncio.create_task(loop.run_job())
    final_state = await job_task
    log.info("job finished: %s", final_state)
    if final_state == EXHAUSTED_STATE:
        # A hold is resumable, not terminal, so no client treats it as the
        # end of the `/events` stream; the API ends the stream itself, or an
        # open reader would hold the graceful shutdown below up forever.
        app.state.job_over = True
    # Task 006 (#169): the terminal `state` event is no longer emitted here.
    # `run_job()` itself now appends it (LoopSupervisor._finish()/
    # _promote_finishing_state()/_promote_recorded_finishing_state()) BEFORE
    # the status.json write that makes `state` read as terminal -- by the
    # time this coroutine resumes, both have already happened, in that
    # order. Emitting it again here would double it.

    # Operator ruling 3 (v0.24 requirement B.3, #169, cure-01-02): a hold
    # (`exhausted`) is not a terminal outcome at all -- it is the run
    # frozen exactly where it stands, immediately resumable -- so neither
    # half of the ordinary completion dance below applies to it. The
    # operator-supplied `on_complete_cmd` hook is a "the job is over, do
    # something" notification; running it on a hold would tell the
    # operator (and any wrap-up automation keyed off it) that the run
    # concluded when it did not. And idling forever with `on_complete=
    # idle` would leave a held engine process sitting around with nothing
    # left to do -- a resume starts a *fresh* container/process against
    # the frozen run dir; this one's job is done the moment the freeze is
    # written. So a hold skips `_run_on_complete_cmd` entirely and falls
    # straight through to the ordinary shutdown-funnel cleanup below,
    # whatever `cfg.on_complete` says.
    if final_state != EXHAUSTED_STATE:
        await _run_on_complete_cmd(cfg, run, final_state)

        if cfg.on_complete == "idle" and not stop.is_set():
            log.info("idling (on_complete=idle); POST /shutdown or stop the container")
            await stop.wait()

    server.should_exit = True
    await api_task
    for _sock in sockets or ():
        _sock.close()
    # PRD A.3: the job is over, so is its proxy -- here, while this engine
    # still holds the run directory, so its last reports are written under it.
    for proxy in started:
        proxy.stop()
    # Task 004 (requirement B, #202): the single shutdown funnel, whether
    # this run finished outright or idled until a signal/`/shutdown` woke
    # `stop` above -- release the protected task-record directory back to
    # the agent's own uid now that the job is over and no further write or
    # read this protection defends is coming, so a host-side `ralphctl rm`/
    # the hub's `DELETE /api/runs/<id>` (neither of which has root) can
    # still remove the whole run dir afterward, exactly as before this
    # task. A `resume`'s fresh container re-protects it on its own first
    # write.
    privsep.release_protected_tasks_dir(run)
    # Task 005 (requirement C, #202's third instance): symmetric release
    # of the run-secrets mount, same shutdown-funnel placement and reason.
    privsep.release_run_secrets_dir()
    lock_fh.close()
    return 0 if final_state == "succeeded" else 1


class _PortReportingServer(uvicorn.Server):
    """`uvicorn.Server` that writes the run dir's `api.port` once startup has
    bound and is listening -- never before, so a fixed `RALPHD_PORT` another
    process already holds (uvicorn logs the bind error and exits) leaves no
    file naming a port this engine is not serving."""

    def __init__(self, config: uvicorn.Config, run_root: Path) -> None:
        super().__init__(config)
        self._run_root = run_root

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if self.started:
            _write_api_port(self._run_root, _bound_port(self))


def _bound_port(server: uvicorn.Server) -> int:
    """The port the started server's first listening socket is bound to."""
    for srv in server.servers:
        for sock in srv.sockets or ():
            return int(sock.getsockname()[1])
    raise RuntimeError("uvicorn reported started with no listening socket")


def _write_api_port(run_root: Path, port: int) -> None:
    """Record the port the API is bound to in the run dir's `api.port`
    (decimal digits and a newline), atomically, so a reader never sees a
    partial number. Written once the server is listening, which for
    `RALPHD_PORT=0` is the only place the kernel's choice is reported."""
    tmp = run_root / ".api.port.tmp"
    tmp.write_text(f"{port}\n")
    os.replace(tmp, run_root / "api.port")


def main() -> None:
    # parse_args() calls sys.exit(0) itself for -h/--help/--version, before
    # amain() (and thus any dir creation / server / lock / config load) runs.
    args = build_arg_parser().parse_args()
    if args.llm_ping is not None:
        # A ping is not a job: no uid boundary, no control credentials, no
        # run dir. It runs as whatever uid the container was started with.
        from .llm_ping import main as llm_ping_main
        sys.exit(llm_ping_main(args.llm_ping))
    _configure_logging()
    # Task 020 (#48): establish the uid boundary before anything else runs --
    # before the first file is created, so no run-dir file is ever owned by
    # root, and before the API is listening, so there is no instant in which
    # the engine is signalable by the uid its iterations use. A no-op with one
    # warning when the engine was not started as root (the test suite, or
    # `docker run --user 1000`): see engine/privsep.py.
    #
    # Task 003 (requirement A, #201): provision the defense-in-depth control
    # credential copy BEFORE that drop -- while this process is still
    # literally root (real, effective and saved all 0) -- exactly so the
    # directory it creates is genuinely root-owned and nothing about the
    # drop that follows needs to elevate back into it.
    privsep.provision_control_credentials()
    separate_engine_identity()
    sys.exit(asyncio.run(amain()))


if __name__ == "__main__":
    main()
