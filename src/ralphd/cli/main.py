"""ralphctl — operate ralphd job containers. See docs/cli.md.

Deliberately stdlib-only (argparse + urllib) so `pipx install ralphd` is light.
"""

from __future__ import annotations

import argparse
import atexit
import bisect
import contextlib
import dataclasses
import errno
import functools
import hashlib
import http.client
import io
import ipaddress
import json
import os
import random
import re
import secrets
import shlex
import shutil
import signal
import socket
import stat as stat_mod
import subprocess
import sys
import tarfile
import tempfile
import termios
import textwrap
import threading
import time
import tty as tty_module
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple, NoReturn, Self

import yaml

from .. import __version__
from .. import siblings as siblings_mod
from ..engine.config import (
    BILLING_BASES,
    CODEX_MIN_VERSION,
    BILLING_LABEL_CONTROL_RE,
    CLAUDE_CODE_MIN_VERSION,
    DEFAULT_BILLING_BASIS,
    DEFAULT_HARNESS,
    DEFAULT_PRICE_STRATEGY,
    DEFAULT_SUBSCRIPTION_PAYER,
    HARNESS_REFUSED_BASES,
    HOST_BILLING_PAYER,
    HARNESSES,
    MODEL_HATS,
    MUTATING_METHODS,
    PRICE_STRATEGIES,
    RETIRED_HATS,
    JobConfig,
    endpoint_basis,
    forced_basis,
    without_retired_hats,
)
from ..engine import answer as answering
from ..engine import findings
from ..engine import petitions
from ..engine import plan_ingestion
from ..engine import docker_access
from ..engine import spend_caps as spend_caps_mod
from ..engine import waiting as waiting_mod
from ..engine import privsep
from ..engine import providers as providers_mod
from ..engine.llm import (UnroutableHatModel, _tier_leaf_ref, check_declared_settings,
                          check_hat_routes, check_ref_route)
from ..engine.redact import (MIN_SECRET_LEN, is_secret_name, job_yaml_secrets,
                             scrub_text, scrub_text_spans)
from ..engine.tiers import TIERS
from ..engine.pricing import resolve_pricing
from ..engine.spend_caps import CAP_KEYS as SPEND_CAP_KEYS
from ..engine.skills import InvalidSkillTar, check_skill_members
from ..engine.transitions import (
    OPERATOR_RULEABLE_TASK_STATUSES,
    OPERATOR_TASK_STATUS_EXITS,
    TASK_STATUSES,
    reopen_refusal,
)
from ..engine.state import (
    PRINCIPAL_HEADER,
    valid_correlation_id,
    valid_principal,
    DEFAULT_INPUT_TIMEOUT_MIN,
    format_money,
    status_spend as state_status_spend,
    CURRENT_SCHEMA_VERSION,
    GATE_REJECTION_ENDING_CURE_TAKEN,
    GATE_REJECTION_ENDING_CURE_UNAVAILABLE,
    GATE_REJECTION_ENDING_MERITS,
    GATE_REJECTION_ENDING_NO_VERDICT,
    IMAGE_RECORD_KEYS,
    NO_ARTIFACTS,
    NO_ROUTER_CALLS,
    LOADABLE_NONTERMINAL_STATES,
    RUN_DOCUMENT_ABSENT,
    AMENDMENT_MODE_AS_WRITTEN,
    AMENDMENT_MODE_CLAUSE_WAIVE,
    AMENDMENT_MODE_REOPEN,
    AMENDMENT_MODE_STATUS,
    AMENDMENT_MODE_WAIVE,
    AMENDMENT_WAVE_TARGET,
    TASK_BLOCKED_FIELD,
    TASK_FAILURE_KINDS,
    TASK_STATUS_LABELS,
    TASK_STATUS_PETITIONED,
    TERMINAL_STATES,
    TERMINATION_CLASS_SELF,
    names_another_run,
    EXHAUSTED_STATE,
    AWAITING_INPUT_STATE,
    LEGACY_TIMED_OUT_STATE,
    amendment_entries,
    outstanding_refused_rulings,
    refused_amendment_rulings,
    ruled_files,
    task_status_change_refusal,
    archived_approach_dir,
    archived_approaches_dir,
    archived_approaches_list,
    artifact,
    artifact_entries,
    artifact_names,
    artifact_relpath,
    artifact_text,
    cost_breakdown,
    cost_breakdown_text,
    elapsed_seconds,
    fault_explanation,
    fault_text,
    format_approach,
    format_artifact_listing,
    format_cost,
    run_cost_fields,
    format_duration,
    task_progress_budget_estimate,
    docker_access_view,
    format_docker_access,
    format_image,
    format_image_id,
    format_last_tool_call,
    format_local_time,
    format_run_timing_lines,
    run_timing,
    format_rate_limit_wait_line,
    format_pause_detail_line,
    format_provisioning_lines,
    escalation_pause_markers,
    exhausted_budget_of,
    unpause_refusal,
    format_state_display,
    format_router_calls_listing,
    format_run_document_listing,
    format_task_counts,
    format_task_status,
    image_record,
    image_record_from,
    OPERATOR_TERMINATION_FILE,
    is_operator_termination,
    read_docker_access,
    docker_access_unreadable,
    DOCKER_ACCESS_FILE,
    DEFAULT_DOCKER_REAP,
    DOCKER_REAP_FILE,
    DOCKER_REAP_VALUES,
    LAUNCH_LOCK_FILE,
    NAMESPACE_FILE,
    LAUNCH_FILE,
    LaunchRecordError,
    LAUNCH_SCHEMA,
    LaunchLock,
    LaunchLockHeld,
    check_launch_record,
    read_launch_record,
    take_launch_lock,
    WORKSPACE_NAME_RE,
    mount_host_source,
    mount_source_is_path,
    write_launch_record,
    RunNamespace,
    docker_reap_unreadable,
    read_docker_reap,
    read_run_namespace,
    write_docker_reap,
    write_run_namespace,
    atomic_write_json,
    write_in_run_dir,
    RUN_DIR_FILE,
    open_in_run_dir,
    run_dir_kind,
    NOTHING_THERE,
    read_in_run_dir,
    remove_in_run_dir,
    read_run_json,
    read_run_text,
    stat_in_run_dir,
    iteration_detail,
    iteration_detail_text,
    parse_utc,
    read_iteration_prompt,
    read_operator_termination,
    read_archived_tasks,
    read_tasks_doc,
    settled_petitioned_task_ids_on_disk,
    record_operator_termination,
    repoint_amendment,
    router_call_entries,
    router_call_summary_lines,
    run_document,
    run_document_keys,
    run_document_text,
    run_documents,
    tasks_read_notice,
    utc_from_epoch,
    utcnow,
    add_amendment,
    amendments_lock,
    applied_amendment_files,
    ruling_mode,
    TASK_DEPENDENCY_SATISFIED_STATUSES,
    WAIVED_BY_FIELD,
    ARTIFACT_KIND_LINK,
    ARTIFACT_LINK,
    ARTIFACTS_DIR_NAME,
    RUN_DIR_DIR,
    RUN_DIR_LINK,
    walk_run_dir,
)
from ..log_merge import NO_TRANSCRIPT, iteration_numbers
from ..log_merge import iteration_lines as _iteration_lines
from ..log_merge import merged_lines as _merged_lines
from . import callbacks_reader, callbacks_store, image, llm_profiles, patch, ui_server
from .endpoint import (
    ENDPOINT_FILE,
    Endpoint,
    is_full_id,
    no_endpoint_message,
    open_engine,
    run_endpoint,
    usable_address,
    write_endpoint,
)
from .operator_stop import OPERATOR_STOP_FILE, read_operator_stop, write_operator_stop
from .versions import compare_versions
from .log_render import FULL_BACKLOG_TAIL as _FULL_BACKLOG_TAIL
from .log_render import _ansi
from .log_render import new_render_state as _new_render_state
from .log_render import render_log_line as _render_log_line
from .log_render import render_pending_tool_invocations as _render_pending_tool_invocations
from .log_render import render_to_lines as _render_to_lines

DOCKER = os.environ.get("RALPHD_DOCKER", "docker")

# `RALPHD_IMAGE` is a *selection*, like `--image`: set it and ralphctl pins
# exactly that reference, hashing nothing and building nothing (task 033,
# requirement H1). Unset (`IMAGE_ENV is None`) means nobody chose an image, and
# `start` then resolves the content-hashed default `ralphd:<hash>` and builds it
# on a cache miss. DEFAULT_IMAGE stays the hand-built legacy tag: the default
# for `resume`/`doctor`/`llm test`'s own `--image` flags, and the fallback when
# the image inputs are not on disk to hash (a wheel/pipx install -- task 038
# owns that decision).
IMAGE_ENV = os.environ.get("RALPHD_IMAGE") or None
DEFAULT_IMAGE = IMAGE_ENV or "ralphd:dev"

# `ralphctl logs -f`/`logsf` Ctrl+C exit code (task 002, docs/cli.md): the
# shell convention for "terminated by signal N" is 128+N, so SIGINT (2)
# is 130. Chosen (over 0) so a script piping `logs -f` into something else
# can still tell a genuine user interrupt apart from a clean end-of-stream
# exit -- and documented once, here, so nothing else has to guess.
_SIGINT_EXIT_CODE = 130

ADJECTIVES = ("brisk", "calm", "deft", "eager", "fond", "glad", "keen",
              "merry", "nimble", "proud", "quick", "spry", "vivid", "warm")
ANIMALS = ("otter", "lynx", "heron", "badger", "finch", "marten", "newt",
           "osprey", "pika", "stoat", "swift", "tern", "vole", "wren")

# env vars forwarded into the container by `--llm host` when set on the host
# Standard, vendor-documented credential vars forwarded by `--llm host` when
# set. Anything beyond these (endpoint overrides, gateway tokens, exotic SDK
# knobs) is the operator's business: pass `--forward-env NAME` or
# `--forward-env 'PREFIX_*'` explicitly.
HOST_LLM_ENV = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY",
                "GOOGLE_API_KEY", "AWS_REGION", "AWS_DEFAULT_REGION",
                "AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
                "AWS_SESSION_TOKEN")
# host pi config files copied into the container's pi config by `--llm host`
HOST_PI_FILES = ("settings.json", "models.json", "auth.json")


def registry() -> Path:
    return Path(os.environ.get("RALPHD_REGISTRY", str(Path.home() / ".ralphd")))


def run_root(run_id: str) -> Path:
    return registry() / "runs" / run_id


def config_root(run_id: str) -> Path:
    return registry() / "configs" / run_id


# Task 020 (E.4, #150/#152): the host directory `start`/`resume` bind at
# `petitions.DEFAULT_RUN_SECRETS_DIR` (`/var/lib/ralphd/run-secrets`) inside
# the job container, so a per-run MAC key an earlier engine EPISODE minted
# (see `petitions.key_store_dir`) survives a `resume`'s fresh container
# instead of vanishing with the exited one. Lives under the run's own
# CONFIG dir (`~/.ralphd/configs/<run>/run-secrets/`), not the run dir --
# the run dir is agent-owned end to end (see `petitions.key_store_dir`'s
# docstring), and this directory only has to survive a `resume`, not be
# read by anything at the agent uid. Created/mode-fixed on both `start` and
# `resume` (never assumed already 0700) so a run dir predating this task
# self-heals the first time it resumes.
def run_secrets_dir(run_id: str) -> Path:
    return config_root(run_id) / "run-secrets"


def _bind_run_secrets_mount(run_id: str, mounts: list) -> None:
    d = run_secrets_dir(run_id)
    d.mkdir(parents=True, exist_ok=True)
    _chmod_if_ours(d, 0o700)
    mounts += ["-v", f"{d}:{petitions.DEFAULT_RUN_SECRETS_DIR}"]


def _chmod_if_ours(d: Path, mode: int) -> None:
    """`os.chmod(d, mode)` unless a job container has already chowned `d`
    root-owned from the inside (task 004: the engine does exactly that to
    the record mount, and task 003's release funnel may not have run if the
    container died abruptly). `chmod` by a non-owner is EPERM, and a
    `resume` must not die on it: the mode we would set is the mode a
    root-owned 0700 directory already has, and the protection is stronger,
    not weaker."""
    try:
        os.chmod(d, mode)
    except PermissionError:
        pass


# Task 012 (requirement I, live docker-tier finding): the run dir is
# bind-mounted read-WRITE at `/run/ralphd` (`RunDir.__post_init__` `mkdir`s
# `steering/`, `iterations/`, ... into it with no chmod of its own -- see
# `_bind_run_secrets_mount`'s neighbouring comment), and the engine writes
# into it as its *fixed* agent uid (`privsep.DEFAULT_AGENT_UID`, 1000)
# after dropping from root. That has always worked because in the
# "standard configuration" this file's own comments elsewhere describe --
# a bare host or a job container whose *launcher* process (whoever runs
# `ralphctl start`) happens to run at uid 1000 too -- `rdir.mkdir()` just
# above already leaves the directory owned by 1000, so no explicit chown
# was ever needed. heavy.yml's docker-tier job (this task) breaks that
# coincidence on purpose: it runs every step as uid 0 (root) so the plain
# `docker` client can reach the mounted socket with no `--group-add`
# gymnastics (heavy.yml's own header comment), so `rdir.mkdir()` there
# leaves `rdir` root-owned 0755 -- unwritable by the sibling's agent uid --
# and the very first thing the engine does (`RunDir.__post_init__`'s own
# `steering/` mkdir) dies with `PermissionError: ... '/run/ralphd/
# steering'` (heavy run 35187342106, job 105092135109, 20/24 docker-tier
# tests red on exactly this, all as a `Connection refused` further downstream
# once the engine process is dead before ever binding its API).
#
# The fix restores the invariant the standard configuration already gave
# for free, rather than loosening `rdir`'s mode for every uid (which would
# also loosen it for whatever OTHER uid a hostile process on the box runs
# as): when this launcher process is root, chown the freshly created `rdir`
# to the engine's own fixed agent uid before anything is bind-mounted from
# it, so the directory the sibling receives is owned by the same uid on
# both sides of the mount exactly as it always was outside this one
# containerized job. A no-op everywhere `rdir` was already agent-owned.
def _ensure_run_dir_agent_owned(d: Path) -> None:
    if os.getuid() != 0:
        return
    try:
        owner = d.stat().st_uid
    except OSError:
        return
    if owner == privsep.DEFAULT_AGENT_UID:
        return
    try:
        os.chown(d, privsep.DEFAULT_AGENT_UID, privsep.DEFAULT_AGENT_UID)
    except OSError:
        pass


# Task 004 (requirement B, #202): the host directory `start`/`resume`
# bind-mount at `privsep.DEFAULT_TASK_RECORD_DIR`
# (`/var/lib/ralphd/record`) -- where the AUTHORITATIVE tasks.json lives
# from this task on, instead of inside the run dir.
#
# Two properties are wanted at once and only this shape has both. (1) It
# must survive a `resume`'s fresh container, so it has to be a host
# directory, mounted. (2) Not one directory entry on its container path may
# be modifiable at the agent uid -- B.1's "including every ancestor entry
# on the path, not only the file". The run dir cannot give (2): it is
# agent-owned by construction (the agent writes notes.md, the artifacts
# directory and every iteration record into it), so a dropped child can
# rename any protected subdirectory of it and drop its own in place --
# exactly how this task's first attempt was falsified. `/var/lib/ralphd` is
# root-owned 0755 in the running container -- created by the docker daemon
# as it materialises this very mount point (it is in no image; task 019
# measured that, see `privsep.provision_control_credentials()`) -- so a
# directory mounted beneath it can be neither renamed, unlinked nor
# shadowed at the agent uid, and the
# engine chowns the mount point itself root-owned 0700 from inside (there
# is no user-namespace remap, so that also chowns this HOST inode --
# `privsep.release_protected_tasks_dir` hands it back at shutdown so
# `remove_run_state`'s unprivileged `rmtree` can still delete it).
#
# Under `config_root(run_id)` rather than `run_root(run_id)` for the same
# reason `run_secrets_dir` is: the run dir is bind-mounted read-WRITE at
# `/run/ralphd`, so anything inside it is an agent-writable alias of this
# directory, which would hand back the very hole this move closes. The
# config dir is mounted read-only at `/config`, where no uid can write.
# `remove_run_state` already removes `config_root(run_id)` wholesale, so
# `ralphctl rm` and the hub's DELETE take this with them unchanged.
def task_record_dir(run_id: str) -> Path:
    return config_root(run_id) / "record"


def _bind_task_record_mount(run_id: str, mounts: list) -> None:
    d = task_record_dir(run_id)
    d.mkdir(parents=True, exist_ok=True)
    _chmod_if_ours(d, 0o700)
    mounts += ["-v", f"{d}:{privsep.DEFAULT_TASK_RECORD_DIR}"]


# Task 003 (requirement A, #201): where `.control-token`/`.api-token` are
# now stored on the HOST side, read back by every later `ralphctl`
# invocation (steer/abort/budget/resume/status/logs/the hub's own proxy --
# all share this one path convention) that needs to authenticate to a run's
# API. Deliberately its OWN top-level registry directory, never a
# subdirectory of `run_root()` (bind-mounted at `/run/ralphd`) or
# `config_root()` (bind-mounted read-only at `/config`): both of those are
# passed whole to every `docker run` this module makes, so anything placed
# inside either one is readable from inside the container regardless of its
# own mode bits -- the #201 defect exactly (a file owned by the *host*
# user is also owned by the *agent* uid on the standard configuration,
# because they are numerically the same uid; `chmod 0600` restricts other
# uids, not this one). A directory this function never mounts anywhere has
# no path in the container's own namespace at all, agent or not -- the
# strongest version of "neither read nor replace" there is.
def control_creds_dir(run_id: str) -> Path:
    return registry() / "control" / run_id


def proxy_socket_dir(run_id: str) -> Path:
    """PRD A.3: the run's own directory for the labelling proxy's socket, mounted
    into a job container with docker access whose image runs the proxy."""
    return registry() / "sockets" / run_id


def _give_owner_rights(directory: Path) -> None:
    """Let the owner list and empty `directory`. Another user's cannot be
    changed, which does not say that it cannot be removed."""
    if not directory.is_symlink():
        with contextlib.suppress(OSError):
            directory.chmod(0o700)


def remove_proxy_socket_dir(run_id: str) -> str | None:
    """Remove the run's proxy socket directory, if there is one; why it is
    still there otherwise. The job could write to it, and change its mode or
    that of a directory it made in it, so each gets its owner's rights back
    first."""
    path = proxy_socket_dir(run_id)
    try:
        if path.is_symlink():
            path.unlink()
        elif path.exists():
            _give_owner_rights(path)
            for parent, names, _ in os.walk(path):
                for name in names:
                    _give_owner_rights(Path(parent, name))
            shutil.rmtree(path)
    except OSError as exc:
        return (f"the docker proxy's socket directory {path} could not be "
                f"removed ({exc.filename or path}: {exc.strerror or exc})")
    return None


def _migrate_legacy_control_creds(run_id: str, rdir: Path) -> None:
    """Task 003 (requirement A.5, #201): self-heal a run directory a
    pre-change build created. Before this task, `start`/`resume` wrote
    `.api-token`/`.control-token` straight into `rdir` -- bind-mounted at
    `/run/ralphd`, agent-readable on the standard uid-1000 configuration.
    On this run's first `resume` under the new layout, move any such
    file's VALUE into `control_creds_dir(run_id)` (never mounted into any
    container) and remove the exposed original, rather than leaving it
    readable beside the new, protected copy or failing outright because
    the old layout doesn't match what this build expects. A run dir
    already on the new layout (no legacy file present) is untouched; a run
    dir with neither file (no `--api-token`, or -- impossible after task
    004 -- no control token at all) is also untouched.

    The job can write these names, so only a regular file of at most
    `LEGACY_TOKEN_LIMIT` bytes is read, never through a symlink (H.1);
    anything else is deleted unread. A file that is read and is not UTF-8
    text is deleted too, and not moved.
    """
    dest = control_creds_dir(run_id)
    dest.mkdir(parents=True, exist_ok=True)
    os.chmod(dest, 0o700)
    for name in (".api-token", ".control-token"):
        legacy = rdir / name
        if not os.path.lexists(legacy):
            continue
        new = dest / name
        if not new.exists():
            token = _read_legacy_token(legacy)
            if token is not None:
                new.write_bytes(token)
                os.chmod(new, 0o600)
        if stat_mod.S_ISDIR(os.lstat(legacy).st_mode):
            shutil.rmtree(legacy)
        else:
            legacy.unlink()


LEGACY_TOKEN_LIMIT = 4096


def _read_legacy_token(path: Path) -> bytes | None:
    """The bytes of a regular file of at most `LEGACY_TOKEN_LIMIT` bytes,
    opened without following a symlink or waiting on a pipe. None for
    anything else, of which nothing is read, and for a file that was read
    and is not UTF-8 text. No more is read than the size that was checked,
    so a file that grows meanwhile stays within the limit."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        found = os.fstat(fd)
        if not stat_mod.S_ISREG(found.st_mode) or found.st_size > LEGACY_TOKEN_LIMIT:
            return None
        data = os.read(fd, found.st_size)
    finally:
        os.close(fd)
    try:
        data.decode()
    except UnicodeDecodeError:
        return None
    return data


# The container path every `docker run` in this module binds the run dir at
# (`-v {rdir}:/run/ralphd`), which is therefore the engine's own
# `run.root` -- and so the identity `petitions.stored_key_filename` names
# this run's key file by.
CONTAINER_RUN_DIR = "/run/ralphd"

# What `status` reports in place of a key when there is none: the check an
# operator can still run, spelled out rather than left to inference.
RUN_SECRETS_FALLBACK_CHECK = (
    "the events.jsonl petition_adjudications_recorded MAC witness")


def run_secrets_key_files(run_id: str) -> list[Path]:
    """The non-empty MAC-key files that actually exist in this run's
    run-secrets directory: the one `petitions.stored_key_filename` names
    for the engine's own run root first, then any other `*.key` an
    operator's `$RALPHD_RUN_SECRETS_DIR` override or an older engine build
    left behind.

    An EMPTY list is the no-key condition `status` must name (task 020's
    rejection): the directory existing says only that `start`/`resume`
    bound it, never that a key survived into it -- with no uid boundary
    `petitions.key_store_dir()` returns None and the mount stays empty for
    the whole run, which is exactly when the `events.jsonl` fallback check
    is the operator's only handle.
    """
    d = run_secrets_dir(run_id)
    candidates = [d / petitions.stored_key_filename(CONTAINER_RUN_DIR)]
    try:
        candidates += sorted(d.glob("*.key"))
    except OSError:
        pass
    found: list[Path] = []
    for p in candidates:
        if p in found:
            continue
        try:
            if p.is_file() and p.stat().st_size > 0:
                found.append(p)
        except OSError:
            continue
    return found


def gen_run_id() -> str:
    return (f"{random.choice(ADJECTIVES)}-{random.choice(ANIMALS)}-"
            f"{time.strftime('%H%M')}")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


PORT_TAKEN_MARKERS = ("port is already allocated", "address already in use")
PORT_PUBLISH_ATTEMPTS = 5


def _cidfile_id(cidfile: Path) -> str | None:
    """The container id the docker client wrote to `--cidfile`, if it did."""
    try:
        return cidfile.read_text().strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def docker_run_publishing(cmd: list[str], port: int,
                          api_bind: str, explicit_port: bool
                          ) -> tuple[subprocess.CompletedProcess, int]:
    """Run `docker run` and return `(result, port actually published)`.

    `free_port()` probes 127.0.0.1 but docker publishes on `api_bind`, and
    a sibling container on the same host can take that address's port
    between the probe and the publish. When the engine port was chosen by
    ralphctl (not `--port`), a refusal that names the port as taken is
    retried on a fresh port. The half-created container is removed first, by
    the id in the failed attempt's own `--cidfile`; without one nothing is
    removed, since whatever holds the name by now is not known to be ours.
    An explicit `--port` is never replaced.
    """
    res = sh(cmd)
    attempt = 1
    published = f"{api_bind}:{port}:7777"
    while (res.returncode != 0 and not explicit_port
           and attempt < PORT_PUBLISH_ATTEMPTS
           and published in cmd
           and any(m in (res.stderr or "").lower() for m in PORT_TAKEN_MARKERS)):
        if "--cidfile" in cmd:
            cidfile = Path(cmd[cmd.index("--cidfile") + 1])
            failed = _cidfile_id(cidfile)
            if failed:
                sh([DOCKER, "rm", "-f", failed])
            # the next attempt writes its own; docker refuses one that is there
            cidfile.unlink(missing_ok=True)
        port = free_port()
        cmd = [f"{api_bind}:{port}:7777" if a == published else a for a in cmd]
        published = f"{api_bind}:{port}:7777"
        res = sh(cmd)
        attempt += 1
    return res, port


def _run_job_container(cmd: list[str], port: int, api_bind: str,
                       explicit_port: bool,
                       created: Callable[[str], None] = lambda cid: None
                       ) -> tuple[subprocess.CompletedProcess, int, str | None]:
    """`docker_run_publishing` of a job container, with the container id the
    docker client wrote to `--cidfile` (None when it wrote none). The file is
    outside the run directory, which the job can write.

    A client that cannot be executed at all (no permission, an argument list
    too long, a NUL in an argument) is a failed `docker run` like any other.
    `created` gets the id the client wrote, however this ends: a failed or
    interrupted `docker run` can leave its container behind."""
    try:
        with tempfile.TemporaryDirectory(prefix="ralphd-cid-",
                                         ignore_cleanup_errors=True) as tmp:
            cidfile = Path(tmp) / "cid"
            try:
                res, port = docker_run_publishing(
                    [*cmd[:3], "--cidfile", str(cidfile), *cmd[3:]],
                    port, api_bind, explicit_port)
            finally:
                if cid := _cidfile_id(cidfile):
                    created(cid)
            return res, port, cid
    except (OSError, ValueError) as exc:
        return subprocess.CompletedProcess(cmd, 126, stdout="",
                                           stderr=str(exc)), port, None


def _job_identity_args(run_id: str, prefix: str, docker_args: list[str],
                       env_args: list[str]) -> None:
    """The job container's labels, and the variables that tell it its own name
    and, when it is not the default, its run's label prefix."""
    docker_args += siblings_mod.job_label_args(run_id, prefix)
    env_args += ["-e", "RALPHD_SELF_CONTAINER_ID="
                       f"{siblings_mod.container_name(run_id, prefix)}"]
    if prefix != siblings_mod.DEFAULT_LABEL_PREFIX:
        env_args += ["-e", f"RALPHD_RUN_LABEL_PREFIX={prefix}"]


def _network_args(network: str | None, api_bind: str, port: int,
                  docker_args: list[str], env_args: list[str]) -> list[str]:
    """Docker networking wiring shared by start/resume.

    Default (no --network): bridge network, publish the engine's :7777 on
    the host via `-p`. `--network host`: the container shares the host's
    network namespace -- port publishing is meaningless there (docker
    ignores -p with a warning), so instead the engine itself is told to
    listen on the chosen host port (RALPHD_PORT) and, because 0.0.0.0 on
    the host netns would expose the API on every interface, to bind to the
    requested --api-bind address (RALPHD_BIND). Any other value is passed
    through as a named docker network with normal port publishing.
    """
    if network == "host":
        docker_args += ["--network", "host"]
        env_args += ["-e", f"RALPHD_PORT={port}",
                     "-e", f"RALPHD_BIND={api_bind}"]
        return []
    if network:
        docker_args += ["--network", network]
    return ["-p", f"{api_bind}:{port}:7777"]


def _record_endpoint(cdir: Path, run_id: str, cid: str | None, bind: str,
                     port: int) -> bool:
    """PRD A.1: write the endpoint record of the container just launched, after
    `namespace.json`. A launch does not fail for it: when the record cannot be
    written, one warning says why and names the way out, and the answer is
    False."""
    why = "the container's full id is not known"
    if is_full_id(cid):
        try:
            # the record holds an IPv6 address without the brackets `--api-bind` may have
            write_endpoint(cdir, run_id, cid,
                           bind.removeprefix("[").removesuffix("]"), port)
            return True
        except OSError as exc:
            why = str(exc)
    print(f"ralphctl: warning: the endpoint record of run {run_id} was not written "
          f"({why}), so ralphctl cannot reach its API; to record the address: "
          f"ralphctl repair {run_id} --record-address", file=sys.stderr)
    return False


def _cannot_follow(run_id: str) -> NoReturn:
    """PRD A.1: `--no-detach` of a launch that has no endpoint record. No verdict
    is read: one on disk may be an earlier launch's."""
    die(1, f"run {run_id}: cannot follow the run, which has no endpoint record; "
           "it is left running")


def _read_json(path: Path, default=None):
    """Read one small JSON document off disk, defaulting when absent or
    mid-write. Not for a file of a run directory: that one is read through
    `read_run_json`, which follows no link there (`SPEC.md` §3.2).

    Deliberately NOT for `tasks.json` (task 004, #15): that file is rewritten
    non-atomically by the agent, so `JSONDecodeError -> default` silently
    turns a plan being rewritten into no plan. Every task read goes through
    `engine.state.read_tasks_doc()`, which distinguishes absent from
    mid-write and serves the last plan that parsed. Enforced rather than
    documented so it cannot regress quietly.
    """
    if path.name == "tasks.json":
        raise ValueError(
            "read tasks.json through engine.state.read_tasks_doc(persist=False), "
            "not _read_json: an unparseable plan must not become an empty one")
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


class _NoEndpoint(Exception):
    """The run has no usable endpoint record: no request is made and no token
    is read."""

    def __init__(self, run_id: str, reason: str) -> None:
        super().__init__(no_endpoint_message(run_id, reason))


class _NoEndpointExit(SystemExit):
    """`api()`'s exit 4 for a run without an endpoint. A reader that falls back
    to the run's files shows the line that says why."""


def _endpoint(run_id: str) -> Endpoint:
    """The run's endpoint, read from the host's record; `_NoEndpoint` without one."""
    endpoint, reason = run_endpoint(registry(), run_id)
    if endpoint is None:
        raise _NoEndpoint(run_id, reason)
    return endpoint


def _open_engine(run_id: str, path: str, *, timeout: float, method: str = "GET",
                 data: bytes | None = None, content_type: str | None = None,
                 endpoint: Endpoint | None = None):
    """Send one request to the run's engine and return the response. Every
    request this module sends an engine goes through here: the address is the
    one of the host's endpoint record (`SPEC.md` §3.2), no redirect is
    followed, and a run without a record raises `_NoEndpoint` before any token
    is read. A caller that has read the record already passes its `endpoint`."""
    if endpoint is None:
        endpoint = _endpoint(run_id)
    req = urllib.request.Request(endpoint.url + path, method=method, data=data)
    ui_server.add_correlation_header(req)
    token_file = control_creds_dir(run_id) / ".api-token"
    if token_file.exists():
        req.add_header("Authorization", f"Bearer {token_file.read_text().strip()}")
    # Task 004 (#62 candidate 1, requirement A): the mutating-only gate.
    # `.control-token` is provisioned unconditionally by `start`/`resume`
    # (unlike `.api-token`, which only exists when the operator opted into
    # `--api-token`), so every mutating command (abort/pause/resume/retry/
    # shutdown/budget/the config CRUD) works over the moved surface. Read
    # fresh per call, not cached, so a `resume` that rotates the file
    # mid-process is picked up.
    if method in MUTATING_METHODS:
        control_file = control_creds_dir(run_id) / ".control-token"
        if control_file.exists():
            req.add_header("X-Ralphd-Control-Token",
                          control_file.read_text().strip())
        if (principal := _principal()) is not None:
            req.add_header(PRINCIPAL_HEADER, principal)
    if content_type is not None:
        req.add_header("Content-Type", content_type)
    return open_engine(req, timeout)


def _check_correlation_env() -> None:
    value = os.environ.get(ui_server.CORRELATION_ENV)
    if value is not None and not valid_correlation_id(value):
        die(2, f"invalid {ui_server.CORRELATION_ENV}: {value!r} (1 to 128 characters "
               "from A-Z a-z 0-9 . _ : -)")


PRINCIPAL_ENV = "RALPHD_PRINCIPAL"


def _principal() -> str | None:
    """Who runs this command (PRD v0.44 D), or None: it goes on the mutating
    requests and on the records `ralphctl` writes itself."""
    return os.environ.get(PRINCIPAL_ENV)


def _check_principal_env() -> None:
    value = _principal()
    if value is not None and not valid_principal(value):
        die(2, f"invalid {PRINCIPAL_ENV}: {value!r} (1 to 128 characters of "
               "printable ASCII, no leading or trailing space)")


def api(run_id: str, method: str, path: str, body: dict | None = None,
        data: bytes | None = None, content_type: str | None = None,
        raw: bool = False, binary: bool = False, timeout: int = 30,
        read=None, say_no_endpoint: bool = True,
        accepted: Callable[[Endpoint], None] | None = None):
    """Send one request to the run's engine and return its answer; exit 1, 4 or
    5 without one. `accepted` is called with the endpoint that was asked as soon
    as the engine has answered with success, before the answer's body is read."""
    if data is not None:
        content_type = content_type or "application/octet-stream"
    elif body is not None:
        data, content_type = json.dumps(body).encode(), "application/json"
    else:
        content_type = None
    try:
        endpoint = _endpoint(run_id)
        with _open_engine(run_id, path, method=method, data=data, content_type=content_type,
                          timeout=timeout, endpoint=endpoint) as resp:
            if accepted is not None:
                accepted(endpoint)
            resp_data = read(resp) if read else resp.read()
            if binary:
                return resp_data
            return resp_data.decode() if raw else (json.loads(resp_data) if resp_data else {})
    except _NoEndpoint as e:
        if say_no_endpoint:
            print(f"ralphctl: {e}", file=sys.stderr)
        raise _NoEndpointExit(4) from None
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:500]
        die(5 if e.code == 409 else 1, f"API {e.code}: {detail}")
    except (urllib.error.URLError, TimeoutError, ConnectionError,
            http.client.HTTPException) as e:
        # the last two: something accepted the connection and then broke it off
        # or answered with no HTTP, as another program on a dead run's port does
        die(4, f"API unreachable: {e or type(e).__name__}")


def _require_run(run_id: str) -> None:
    """Exit 3 (documented 'run not found') before ever touching the API,
    distinct from exit 4 ('container/API unreachable') for a run that
    exists but whose container/API is currently down."""
    if not run_root(run_id).exists():
        die(3, f"run {run_id} not found")


def _tar_skill_dir(src: Path) -> bytes:
    """Tar a skill directory's *contents* at the archive root (no wrapping
    folder) for `PUT /config/skills/{name}` -- mirrors the engine's own
    tar_dir() so round-tripping via `get`/`add` is byte-for-byte shaped the
    same way."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for p in sorted(src.rglob("*")):
            if p.is_file():
                tf.add(p, arcname=str(p.relative_to(src)))
    return buf.getvalue()


def die(code: int, msg: str):
    print(f"ralphctl: {msg}", file=sys.stderr)
    sys.exit(code)


def out(args, obj, human: str | None = None):
    if args.json:
        print(json.dumps(obj, indent=2))
    else:
        print(human if human is not None else json.dumps(obj, indent=2))


def sh(cmd: list[str], *, keep_line_ends: bool = False,
       started: Callable[[], None] | None = None,
       **kw) -> subprocess.CompletedProcess:
    """THE one call site for a docker-or-any-other-external-binary invocation
    in this file (steer 013 section 2, #183): a bare `subprocess.run` used to
    let `FileNotFoundError` escape straight past this wrapper whenever `cmd[0]`
    was not on `PATH` at all (every plain-upstream nightly dev-layout image;
    this dev container happens to carry a `docker` client, which is why the
    gap went unnoticed for so long). Task 080 caught that one case at
    `_container_liveness`'s own `sh()` call, but every *other* `sh([DOCKER,
    ...])` call site in this file -- `cmd_doctor`'s own liveness ping
    (`checks["docker"]`), `run_container_exists`, the dangling-run sweep,
    sibling-container cleanup and the image/container inspect helpers -- still
    tracebacked, because each is a distinct call to `subprocess.run`, not a
    second reading of task 080's catch.

    Fixed here, once, instead of at every call site, because every caller in
    this file already treats a non-zero `returncode` as "absent / not
    running" -- exactly the shell's own convention for "command not found"
    (`127`, distinct from a 1-125 in-command failure and from a signal death).
    A caller that could not run the command at all is handed the same shape
    of failure it already knows how to read, and `_container_liveness`'s own
    `except FileNotFoundError` (task 080) is now unreachable dead code --
    removed there, not left as a second copy of this same catch.

    E.2: output is captured as bytes and decoded by `_decode_output` (UTF-8,
    invalid bytes replaced), so a client answering with bytes that are not
    UTF-8 hands its caller a malformed answer to decline, not a traceback.

    `keep_line_ends=True` leaves each stream's CR and CRLF line ends as the
    child wrote them (E.2): `_dead_container_facts` joins a container's two
    log streams before it normalises them, because a CRLF split across the
    two (CR ending stdout, LF opening stderr) is ONE line break of the log,
    and translating each stream on its own reads it as two.

    `started` is called once the command runs and before its answer is waited
    for; not when it could not be run at all."""
    if isinstance(kw.get("input"), str):
        kw["input"] = kw["input"].encode("utf-8")
    try:
        res = (subprocess.run(cmd, capture_output=True, **kw) if started is None
               else _run_telling(cmd, started, **kw))
    except FileNotFoundError:
        return subprocess.CompletedProcess(
            cmd, 127, stdout="",
            stderr=f"{cmd[0]}: command not found")
    return decoded_process(res, keep_line_ends=keep_line_ends)


def _run_telling(cmd: list[str], started: Callable[[], None], *,
                 timeout: float | None = None,
                 **kw) -> subprocess.CompletedProcess:
    """`subprocess.run` with its output captured, which calls `started` as soon
    as the command runs."""
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          **kw) as child:
        try:
            started()
            stdout, stderr = child.communicate(timeout=timeout)
        except BaseException:
            child.kill()  # and leaving the block reaps it
            raise
    return subprocess.CompletedProcess(cmd, child.returncode, stdout, stderr)


def _decode_output(data, *, keep_line_ends: bool = False) -> str:
    """A child's captured output as text (E.2): UTF-8, with every byte that
    is not valid UTF-8 replaced by U+FFFD rather than raised on, and line ends
    translated exactly as `text=True` translates them. A docker client (or a
    daemon behind it) that answers with bytes that are not UTF-8 is a
    malformed answer, which every reader of `sh()` already knows how to
    decline -- `_container_liveness` reads it as unknown -- never a
    `UnicodeDecodeError` traceback out of `status` or `rm`. With
    `keep_line_ends`, the line ends are left untranslated (see `sh`)."""
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    text = data.decode("utf-8", errors="replace")
    return text if keep_line_ends else _lf_line_ends(text)


def _lf_line_ends(text: str) -> str:
    """`text` with CRLF and bare CR line ends translated to LF, as `text=True`
    translates them."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def decoded_process(res: subprocess.CompletedProcess, *,
                    keep_line_ends: bool = False) -> subprocess.CompletedProcess:
    """`res` with its stdout and stderr decoded by `_decode_output`."""
    return subprocess.CompletedProcess(
        res.args, res.returncode,
        _decode_output(res.stdout, keep_line_ends=keep_line_ends),
        _decode_output(res.stderr, keep_line_ends=keep_line_ends))


def docker_sock() -> str:
    """Host docker socket path (RALPHD_DOCKER_SOCK overrides for tests/podman)."""
    return os.environ.get("RALPHD_DOCKER_SOCK", "/var/run/docker.sock")


def label_prefix() -> str:
    """This installation's label prefix: `RALPHD_LABEL_PREFIX`, else
    `label_prefix` in `<registry>/config.yaml`, else `ralphd`. A value that is
    not a valid prefix, or a file that cannot be read, ends the command with
    exit 2."""
    setting = "RALPHD_LABEL_PREFIX"
    value: object = os.environ.get(setting)
    if value is None:
        path = registry() / "config.yaml"
        setting = f"label_prefix in {path}"
        try:
            cfg = _registry_config(registry())
        except (OSError, UnicodeDecodeError) as exc:
            die(2, f"cannot read {setting}: {exc}")
        value = cfg.get("label_prefix") if isinstance(cfg, dict) else None
        if value is None:
            return siblings_mod.DEFAULT_LABEL_PREFIX
    if not siblings_mod.valid_label_prefix(value):
        die(2, f"invalid {setting}: {value!r} (1 to 32 characters: a lower-case "
               "letter first, then lower-case letters, digits, '_' or '.', "
               "ending in a letter or digit)")
    return str(value)


def job_container_name(run_id: str) -> str:
    """The job container's docker name under this installation's prefix, for a
    launch. A later command on the run asks `run_container_name`.

    Also the value exported as RALPHD_SELF_CONTAINER_ID: the real 64-hex id
    is not known until `docker run` has already returned, and docker accepts
    a name anywhere an id is accepted, so the name we chose ourselves is the
    identifier we can hand to the agent *before* the container exists.
    """
    return siblings_mod.container_name(run_id, label_prefix())


class ReapRefused(RuntimeError):
    """A reap by label removed nothing: it found a container with the role
    `job` that does not pass F.3's check."""


def _reap_siblings(run_id: str, prefix: str
                   ) -> tuple[str | None, list[siblings_mod.Candidate]]:
    """Best-effort removal of containers labeled <prefix>.run=<run_id>, the
    run's own prefix.

    Deliberately filters on the run label ALONE -- ralphctl reaps the job
    container together with its siblings (both carry ralphd.run=<run_id>;
    only the job container also carries ralphd.role=job). That is safe here
    and only here: `stop`/`rm` mean "take this whole run down". Guidance
    given to the agent inside the container must add
    --filter label=ralphd.role=sibling, since the same query run from there
    would destroy the container it is running in (task 035, #7).

    Containers labelled <prefix>.reap=no are left. Every other one with the
    role `job` must pass F.3's check, those that appeared since `check_reap`
    included: else `ReapRefused` is raised before anything is removed.

    The logic lives in `ralphd.siblings`, which the engine imports too (it
    reaps with `sibling_only=True` when its run ends). Returns what it could
    not do (or None), and the containers it left because of their label.
    """
    result = siblings_mod.reap_siblings(
        run_id, lambda argv: sh([DOCKER, *argv]), sibling_only=False,
        prefix=prefix,
        job_problem=lambda cid: _job_role_problem(
            run_id, prefix, cid,
            outcome="none of the run's other containers is removed"))
    if result.refused:
        raise ReapRefused(result.refused)
    if result.listing_error:
        return f"cannot list the run's containers: {result.listing_error}", []
    left = [f"could not remove container {cid[:12]}: {message}"
            for cid, message in result.errors.items()
            if not _is_missing_container_answer(message, cid)]
    return "; ".join(left) or None, result.kept


def _job_role_problem(run_id: str, prefix: str, cid: str, *,
                      outcome: str = "nothing is removed or changed"
                      ) -> str | None:
    """F.3 for one container with the role `job` that a reap by label found:
    why it may not be removed, or None when it passes the check or is gone.
    `outcome` is what the message says of the refusal."""
    res = sh([DOCKER, "inspect", "--type", "container", cid])
    found = (siblings_mod.parse_inspection(res.stdout)
             if res.returncode == 0 else None)
    if found is None:
        if res.returncode != 0 and _is_missing_container_answer(res.stderr, cid):
            return None
        return (f"cannot tell whose container {cid[:12]} with the role job is "
                f"(docker did not answer) — {outcome}; fix docker access and "
                "retry")
    problem = siblings_mod.owner_problem(
        found, run_id, str(run_root(run_id)), prefix,
        _run_namespace(run_id).container_id)
    if problem is None:
        return None
    return (f"container {cid[:12]} has the role job and the label of run "
            f"{run_id}, but is not the container of that run in this "
            f"installation: {problem} — {outcome}. If it is this run's, remove "
            f"it by hand: docker rm -f {cid[:12]}")


def check_reap(run_id: str, job: JobContainer) -> str | None:
    """F.3, before a reap by label: why the command may not go ahead, or None.
    Containers labelled <prefix>.reap=no are left out; every other one with
    the role `job` must pass the owner check."""
    found, error = siblings_mod.list_candidates(
        run_id, lambda argv: sh([DOCKER, *argv]), job.prefix)
    if error:
        return (f"cannot list the containers of run {run_id} ({error}) — "
                "nothing is removed or changed; fix docker access and retry")
    for candidate in found:
        if (candidate.kept or candidate.role != siblings_mod.JOB_ROLE
                or candidate.id == job.id):  # inspected already
            continue
        problem = _job_role_problem(run_id, job.prefix, candidate.id)
        if problem:
            return problem
    return None




def _resolve_pi_apikeys(models_json: Path) -> None:
    """pi supports `apiKey: "!command args"` (shell-out per request). Such
    helpers exist on the host, not in the container — resolve them here and
    forward the literal value instead."""
    doc = _read_json(models_json)
    if not doc:
        return
    changed = False
    for name, provider in (doc.get("providers") or {}).items():
        key = provider.get("apiKey", "")
        if isinstance(key, str) and key.startswith("!"):
            res = sh(["bash", "-lc", key[1:]])
            if res.returncode == 0 and res.stdout.strip():
                provider["apiKey"] = res.stdout.strip()
                changed = True
            else:
                print(f"ralphctl: warning: could not resolve apiKey command for "
                      f"provider '{name}': {res.stderr.strip()[:200]}",
                      file=sys.stderr)
    if changed:
        models_json.write_text(json.dumps(doc, indent=1))
        os.chmod(models_json, 0o600)


def _llm_wiring_path(cdir: Path) -> Path:
    return cdir / "llm-wiring.json"


def _write_llm_wiring(cdir: Path, mode: str, env: dict[str, str],
                      mounts: list[str], headers: dict[str, str] | None = None,
                      header_ref_names: set[str] | None = None,
                      builtin_providers: list[str] | None = None,
                      provider_decls: dict | None = None,
                      model_settings: dict | None = None,
                      anthropic_compatible: dict | None = None) -> None:
    """Persist the *resolved* env vars + extra mounts contributed by
    `--llm` wiring at `start` time (task 058, operator steering 018), and
    the resolved `--llm-header` pairs (task 045, #177), so `ralphctl
    resume` can reproduce the exact same wiring on a fresh container
    later, regardless of the operator's current shell env at resume time
    (which may lack the credentials entirely, or have different ones).
    `mode` is `"host"`, a named profile, or `"none"` -- informational
    only, not read back by resume.

    `header_ref_names` (task 047, #177) is the subset of `headers`' own
    keys whose value came from a `${env:}`/`${file:}`/`${cmd:}` reference
    rather than a literal. Once `headers` is non-empty the `headerRefNames`
    key is ALWAYS written (an empty list when every value is a literal), so
    a reader can tell "no refs" from "provenance never recorded": a file
    written before task 047 has no such key and `llm_profiles.
    read_llm_wiring_headers` masks EVERY value in it rather than betting a
    resolved `${env:}` secret sitting in `headers` was a literal.

    These values are genuinely secret (the same class of value already
    written unencrypted-but-mode-0600 to `<cdir>/pi/models.json` for
    `--llm host`'s resolved `apiKey`, or to `control_creds_dir`'s
    `.api-token`) -- this
    reuses that same at-rest pattern (private file under the job's own
    config dir, 0600, never under the run dir proper, never returned by
    any HTTP route, mounted read-only into the container like everything
    else under `<cdir>`) rather than inventing a new secret-at-rest
    mechanism.

    `builtin_providers` is the profile's `builtin_providers:` list, stored
    as `builtinProviders`; the engine's route check reads it. A profile
    that declares only that list still writes the file.

    `provider_decls` (E.3) is the profile's per-provider declarations
    (`wire`, `baseUrlEnv`, `tokenEnv` -- names, never values), stored as
    `providers`; the engine, the runners and `llm test` route by it, and
    `resume` (with or without `--llm-header`) reads it back unchanged.

    `model_settings` (E.5) is the profile's `models.<ref>.effort_map` entries
    (`{ref: {"effortMap": {...}}}`), stored as `models` and read back by the
    runners; values are provider effort strings, never secrets.

    `anthropic_compatible` (E.6) is the profile's opt-in block for claude-code
    hats (`baseUrlEnv`, `tokenEnv`, `billing`, `models`: names and a billing
    basis, never a value), stored as `anthropicCompatible`; the runner, the
    route check and `resume` read it back unchanged.
    """
    path = _llm_wiring_path(cdir)
    if (not env and not mounts and not headers and not builtin_providers
            and not provider_decls and not model_settings
            and not anthropic_compatible):
        # nothing --llm-wiring-specific to remember (e.g. `--llm none`, or
        # a profile/host env that set nothing) -- leave no file rather
        # than writing an empty one.
        path.unlink(missing_ok=True)
        return
    doc = {"mode": mode, "env": env, "mounts": mounts}
    if headers:
        doc["headers"] = headers
        # always recorded now (see the docstring): absence == a pre-047 file
        doc["headerRefNames"] = sorted(n for n in (header_ref_names or ()) if n in headers)
    if builtin_providers:
        doc["builtinProviders"] = list(builtin_providers)
    if provider_decls:
        doc["providers"] = json.loads(json.dumps(provider_decls))
    if model_settings:
        doc["models"] = json.loads(json.dumps(model_settings))
    if anthropic_compatible:
        doc[providers_mod.ANTHROPIC_COMPATIBLE_KEY] = json.loads(
            json.dumps(anthropic_compatible))
    path.write_text(json.dumps(doc, indent=2))
    os.chmod(path, 0o600)


def _read_llm_wiring(cdir: Path) -> dict:
    """The `{"mode", "env", "mounts", "headers", "headerRefNames",
    "builtinProviders"}` `--llm`
    wiring persisted by `_write_llm_wiring` at `start` time, or empty
    defaults for a run started before task 058 (no file at all) or with
    nothing to reproduce. `headers` (task 045, #177) is the resolved
    `--llm-header` name -> value map. `headerRefNames` (task 047) is the
    subset of its keys that came from a reference, as a `set` ready for
    `name in ...` tests -- and for a file predating that key (no
    provenance recorded at all) it is EVERY header name, never none."""
    doc = _read_json(_llm_wiring_path(cdir), {}) or {}
    headers = doc.get("headers") or {}
    recorded = doc.get("headerRefNames")
    return {"mode": doc.get("mode") or "host", "env": doc.get("env") or {},
            "mounts": doc.get("mounts") or [], "headers": headers,
            "headerRefNames": set(headers if recorded is None else recorded),
            "builtinProviders": list(doc.get("builtinProviders") or []),
            "providers": providers_mod.clean_declarations(doc.get("providers")),
            "models": providers_mod.clean_model_settings(doc.get("models")),
            "anthropicCompatible": providers_mod.clean_anthropic_compatible(
                doc.get(providers_mod.ANTHROPIC_COMPATIBLE_KEY))}


def _extra_env_wiring_path(cdir: Path) -> Path:
    return cdir / "env-wiring.json"


# THE default for the per-run `auto_resume` setting (task 026, issue #8,
# PRD req F) -- the *only* place this default value is written down. Every
# other reader (`start`'s flag layering via `_TEMPLATE_SCALAR_FIELDS`, the
# `_read_auto_resume_setting()` fallback for runs started before this
# existed, `doctor --fix`) goes through this constant, which is why flipping
# the default was this one line.
#
# v0.7 (requirement O) flipped it from False to True: the two rules that
# make self-recovery safe have now been validated on real runs -- the
# crash-loop guard (AUTO_RESUME_MAX_ATTEMPTS below, progress-keyed on
# iterationsUsed) and "never resurrect a run the operator killed"
# (`is_operator_termination()`, which v0.7 narrowed so an accidental
# SELF-inflicted signal is still resumable). An unattended run whose host
# rebooted or whose container was OOM-killed is worth more resumed than
# sitting dangling until someone notices; an operator who disagrees opts a
# run out with `--no-auto-resume`, or the whole registry with
# `ralphctl config set auto_resume false`. Nothing else about the sweep
# changed: it still only ever acts on the dangling condition, and only
# under `doctor --fix`.
AUTO_RESUME_DEFAULT = True


def _auto_resume_path(cdir: Path) -> Path:
    return cdir / "auto-resume.json"


def _as_bool(v) -> bool:
    """Coerce a `true`/`false` scalar from a YAML/JSON/CLI source (which may
    hand us a real bool or its string spelling, e.g. a hand-edited
    `<registry>/config.yaml`) into a bool -- never `bool("false") is True`."""
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


def _write_auto_resume_setting(cdir: Path, enabled: bool) -> None:
    """Persist the run's `auto_resume` opt-in alongside its other
    start-time wiring (`llm-wiring.json`, `env-wiring.json`) in the job's
    config dir, so it survives the container it was started with: a
    `ralphctl resume` (whether operator-typed or, per task 027, issued by
    `doctor --fix`) replaces the container but never the config dir, so
    the opt-in a run was started with is still the opt-in that applies.

    Not a secret (unlike its two sibling wiring files) -- a plain readable
    file, since `doctor --fix` has to sweep it for every run in the
    registry.
    """
    _auto_resume_path(cdir).write_text(
        json.dumps({"auto_resume": bool(enabled)}, indent=2) + "\n")


# Issue #297: the ONE wording of the root-equivalent warning, printed on every
# container launch that mounts the socket (start, and every resume that
# re-applies it -- flag or record).
_DOCKER_SOCK_WARNING = (
    "ralphctl: WARNING: --allow-docker mounts the host docker socket "
    "into the job container. The docker socket is ROOT-EQUIVALENT "
    "access to this host — the job can mount any host path and run "
    "privileged containers. Only use with PRDs you trust.")


def _write_docker_access_setting(cdir: Path, enabled: bool, set_by: str) -> None:
    """Persist the run's docker access (issue #297) next to
    `auto-resume.json` in the config dir -- `/config:ro` inside the
    container, so unlike host.json in the agent-writable run dir the job
    cannot grant itself the socket for its next resume. `set_by` is
    "start" or "resume" (a resume that passed an explicit flag)."""
    # Atomic: a truncated record would read as damaged and refuse every
    # later bare resume (see `_resolve_resume_docker_access`).
    atomic_write_json(cdir / DOCKER_ACCESS_FILE,
                      {"allow_docker": bool(enabled), "setBy": set_by,
                       "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})


def _start_docker_reap(flag: str | None) -> str:
    """A new run's `docker_reap`: `--docker-reap`, else `docker_reap` in
    `<registry>/config.yaml`, else `caller`."""
    if flag is not None:
        return flag
    path = registry() / "config.yaml"
    try:
        cfg = _registry_config(registry())
    except (OSError, UnicodeDecodeError) as exc:
        die(2, f"cannot read docker_reap in {path}: {exc}")
    value = cfg.get("docker_reap") if isinstance(cfg, dict) else None
    if value is None:
        return DEFAULT_DOCKER_REAP
    if value not in DOCKER_REAP_VALUES:
        die(2, f"invalid docker_reap in {path}: {value!r} (one of "
               f"{', '.join(DOCKER_REAP_VALUES)})")
    return value


def _resume_docker_reap(flag: str | None, cdir: Path) -> str:
    """`--docker-reap`, else what the run recorded, else (a run from before the
    record) `caller`. The registry's config is not read: the run keeps its own."""
    if flag is not None:
        return flag
    if docker_reap_unreadable(cdir):
        die(2, f"ralphctl resume: this run's docker_reap record "
               f"{cdir / DOCKER_REAP_FILE} exists but cannot be used -- pass "
               f"--docker-reap to decide (recorded, so later resumes follow it)")
    return read_docker_reap(cdir) or DEFAULT_DOCKER_REAP


def _run_namespace(run_id: str) -> RunNamespace:
    return read_run_namespace(config_root(run_id), label_prefix())


def _unknown_prefix_refusal(run_id: str, namespace: RunNamespace) -> str:
    """F.2: why the run's prefix is not known, with the record's path and what
    to write there."""
    why = {"lost": "its record is missing",
           "older": "it has no record, which reads as ralphd only while the "
                    "installation's prefix is ralphd"}.get(
        namespace.status, f"its record {namespace.problem}")
    prefix = ("ralphd" if namespace.status == "older"
              else "<the prefix the run was started with>")
    return (f"the label prefix of run {run_id} is not known: {why}. Write "
            f"{config_root(run_id) / NAMESPACE_FILE} with "
            f'{{"labelPrefix": "{prefix}", "containerId": null}} and try again')


def run_container_name(run_id: str) -> str | None:
    """The job container's docker name under the run's recorded prefix (F.4),
    whatever the setting is by now. None when the prefix is not known (F.2):
    a command that only reads then asks docker nothing about the run."""
    prefix = _run_namespace(run_id).prefix
    return None if prefix is None else siblings_mod.container_name(run_id, prefix)


def _prefix_problem(run_id: str) -> str | None:
    """F.2: that the run's record is missing (or unusable) and where it
    belongs, for a command that only reads; None when the prefix is known."""
    if not run_root(run_id).is_dir():
        return None
    namespace = _run_namespace(run_id)
    return (None if namespace.prefix
            else _unknown_prefix_refusal(run_id, namespace))


def _say_prefix_problem(run_id: str) -> None:
    problem = _prefix_problem(run_id)
    if problem:
        print(f"ralphctl: {problem}", file=sys.stderr)


@dataclasses.dataclass(frozen=True)
class JobContainer:
    """A run's job container as one inspection found it, and F.3's verdict on
    it. A command that stops, removes or replaces it acts on `id`."""
    name: str
    prefix: str
    state: str                  # CONTAINER_ABSENT/_RUNNING/_EXITED/_LIVENESS_UNKNOWN
    id: str | None = None
    refusal: str | None = None  # why nothing may be stopped, removed or replaced
    adopt: bool = False         # the run's record is missing and this container settles it
    unanswered: bool = False    # refused only because docker did not answer
    found: siblings_mod.Inspection | None = None  # the answer all of this is from

    @property
    def running(self) -> bool:
        return self.state == CONTAINER_RUNNING

    @property
    def exists(self) -> bool:
        return self.state in (CONTAINER_RUNNING, CONTAINER_EXITED)


def inspect_job_container(run_id: str, *, half_made: bool = False) -> JobContainer:
    """F.3's check, with F.2's rule for a run whose prefix is not recorded:
    one `docker inspect` of the run's container name.

    A container passes with the run's id in its run label and either the
    recorded id or this registry's run directory bound at /run/ralphd. A run
    whose prefix is not known (its record lost, or older under another prefix)
    is looked for as `ralphd-<run-id>`, and goes ahead only if that exists and
    passes. An id the registry does not hold has no record to miss: it is
    looked for under the installation's prefix, and no container is no run.
    With `half_made`, a `start` that has only made the run's directories, the
    same holds: it has no record yet."""
    namespace = _run_namespace(run_id)
    known = run_root(run_id).exists() and not half_made
    prefix = namespace.prefix
    unknown_prefix = None
    if not known:
        if namespace.status != "recorded":
            prefix = label_prefix()
    elif namespace.status == "invalid":
        # an unreadable or invalid record says nothing to ask docker about
        return JobContainer(
            siblings_mod.container_name(run_id, label_prefix()), label_prefix(),
            CONTAINER_LIVENESS_UNKNOWN,
            refusal=_unknown_prefix_refusal(run_id, namespace))
    elif prefix is None:
        unknown_prefix = _unknown_prefix_refusal(run_id, namespace)
        prefix = siblings_mod.DEFAULT_LABEL_PREFIX
    name = siblings_mod.container_name(run_id, prefix)

    res = sh([DOCKER, "inspect", "--type", "container", name])
    found = (siblings_mod.parse_inspection(res.stdout)
             if res.returncode == 0 else None)
    if found is None:
        if res.returncode != 0 and _is_missing_container_answer(res.stderr, name):
            return JobContainer(name, prefix, CONTAINER_ABSENT,
                                refusal=unknown_prefix)
        refusal = ("cannot tell whether the job container exists (docker did "
                   f"not answer for {name} with the container or a "
                   "missing-container response) — nothing is removed or "
                   "changed; fix docker access and retry")
        if unknown_prefix:
            refusal = f"{refusal}. Also, {unknown_prefix}"
        return JobContainer(name, prefix, CONTAINER_LIVENESS_UNKNOWN,
                            refusal=refusal, unanswered=unknown_prefix is None)

    state = CONTAINER_RUNNING if found.running else CONTAINER_EXITED
    problem = siblings_mod.owner_problem(
        found, run_id, str(run_root(run_id)), prefix, namespace.container_id)
    refusal = None
    if problem:
        refusal = unknown_prefix or (
            f"container {name} ({found.id[:12]}) is not the container of run "
            f"{run_id} in this installation: {problem} — nothing is removed or "
            "changed. If it is this run's, from before the state directory "
            f"was moved, remove it by hand: docker rm -f {found.id[:12]}")
    return JobContainer(name, prefix, state, found.id, refusal,
                        adopt=unknown_prefix is not None and not problem,
                        found=found)


def record_adopted_container(run_id: str, job: JobContainer) -> None:
    """F.2: a run with no record that passed the check gets it, before the
    command goes ahead."""
    if job.adopt:
        config_root(run_id).mkdir(parents=True, exist_ok=True)
        write_run_namespace(config_root(run_id), job.prefix, job.id)


def _validated_docker_sock(source: str, cdir: Path | None = None) -> tuple[str, int]:
    """Stat the host docker socket, returning `(path, gid)`, or die 2.

    `source` is "flag" (an explicit `--allow-docker`: today's wording) or
    "recorded" (a resume re-applying the run's record: name the record and
    the `--no-allow-docker` way out, since silently dropping the socket is
    exactly the #297 bug)."""
    sock = docker_sock()
    problem = None
    try:
        st = os.stat(sock)
    except OSError:
        problem = f"docker socket {sock} not found"
    else:
        if not stat_mod.S_ISSOCK(st.st_mode):
            problem = f"{sock} is not a socket"
    if problem is None:
        return sock, st.st_gid
    if source == "recorded":
        rec = read_docker_access(cdir) or {}
        die(2, f"ralphctl resume: this run has docker access recorded "
               f"({cdir / DOCKER_ACCESS_FILE}, set by {rec.get('setBy') or 'start'}) "
               f"but {problem} -- restore the socket, or pass --no-allow-docker "
               f"to drop docker access (recorded, so later resumes keep it dropped)")
    die(2, f"--allow-docker: {problem}")


def _docker_access_args(rdir: Path, run_id: str, ws, ws_named, *,
                        source: str, cdir: Path | None = None,
                        proxy: bool = False, docker_reap: str | None = None
                        ) -> tuple[list[str], list[str]]:
    """The `docker run` args (socket mount + group) and env
    (`RALPHD_HOST_*`, `RALPHD_RUN_ID`, `RALPHD_DOCKER_REAP`) that give a job
    container docker access -- the single copy `start` and `resume` share,
    re-validating the socket and printing the ROOT-EQUIVALENT warning every
    time. With `proxy` (PRD A.3) the host's socket is mounted where only the
    engine looks, with the run's proxy socket directory beside it."""
    sock, gid = _validated_docker_sock(source, cdir)
    sockets = proxy_socket_dir(run_id)
    if proxy:
        docker_args = ["-v", f"{sock}:{docker_access.RAW_SOCKET_DIR / docker_access.RAW_SOCKET_NAME}",
                       "-v", f"{sockets}:{docker_access.PROXY_DIR}"]
    else:
        docker_args = ["-v", f"{sock}:/var/run/docker.sock"]
    docker_args += ["--group-add", str(gid)]
    env_args: list[str] = []
    if ws:
        env_args += ["-e", f"RALPHD_HOST_WORKSPACE={ws}"]
    elif ws_named:
        hostwss = json.dumps({n: str(p) for n, p in ws_named.items()})
        env_args += ["-e", f"RALPHD_HOST_WORKSPACES={hostwss}"]
    env_args += ["-e", f"RALPHD_HOST_RUN_DIR={rdir}",
                 "-e", f"RALPHD_RUN_ID={run_id}"]
    if docker_reap:
        env_args += ["-e", f"RALPHD_DOCKER_REAP={docker_reap}"]
    if proxy:
        env_args += ["-e", f"RALPHD_HOST_DOCKER_SOCK={sock}",
                     "-e", f"RALPHD_HOST_DOCKER_PROXY_DIR={sockets}"]
    print(_DOCKER_SOCK_WARNING, file=sys.stderr)
    return docker_args, env_args


def _resolve_resume_docker_access(args, cdir: Path) -> tuple[bool, str]:
    """Issue #297 precedence: an explicit `--allow-docker`/`--no-allow-docker`
    > the run's record > off. Returns `(enabled, source)`, source one of
    "flag"/"recorded"/"default". A run with no record (predating #297) is
    off, exactly as a bare resume always was; a record that exists but cannot
    be read may have been a grant, so a bare resume refuses (exit 2) rather
    than silently dropping the socket -- an explicit flag settles it."""
    flag = getattr(args, "allow_docker", None)
    if flag is not None:
        return bool(flag), "flag"
    rec = read_docker_access(cdir)
    if rec is not None:
        return rec["allow_docker"], "recorded"
    if docker_access_unreadable(cdir):
        die(2, f"ralphctl resume: this run's docker-access record "
               f"{cdir / DOCKER_ACCESS_FILE} exists but cannot be read -- it "
               f"may have been a grant, so it is not treated as off; pass "
               f"--allow-docker or --no-allow-docker to decide (recorded, so "
               f"later resumes follow it)")
    return False, "default"


def _read_auto_resume_setting(run_id: str) -> bool:
    """The run's persisted `auto_resume` opt-in, falling back to
    `AUTO_RESUME_DEFAULT` for a run started before task 026 (no file at
    all) or one whose config dir is gone.

    Task 018 (v0.24 requirement F.2, issue #46): also False while the run
    is currently recorded `exhausted` -- the hold exists so a human decides
    to spend another window, and an unattended `doctor --fix` sweep that
    keeps granting one back defeats the point (the budget stops being a
    budget). This is the ONE call site `_auto_resume_dangling` consults to
    decide whether to act on a dangling entry at all -- before it ever
    reads the crash-loop guard's own bookkeeping (`_read_auto_resume_state`/
    `_write_auto_resume_state`) or asks the backoff schedule
    (`_auto_resume_backoff_s`) anything -- so the exclusion lives here and
    nowhere else: neither the guard's per-run attempt/lastAt record nor the
    backoff arithmetic has to learn about the hold, both keep covering
    everything else they cover today exactly as before, and a held run's
    crash-loop counters are left untouched (neither advanced nor reset)
    while it stays held, matching the PRD's "only the hold is excluded".
    """
    status = read_run_json(run_root(run_id), "status.json", {}) or {}
    if status.get("state") in (EXHAUSTED_STATE, LEGACY_TIMED_OUT_STATE):
        return False
    doc = _read_json(_auto_resume_path(config_root(run_id)), {}) or {}
    if "auto_resume" not in doc:
        return AUTO_RESUME_DEFAULT
    return _as_bool(doc["auto_resume"])


# Task 028 (#8, PRD req F): the auto-resume crash-loop guard. Self-recovery
# that never gives up is a crash loop: a run whose container dies within
# seconds of every resume (broken image, missing credential, corrupt run
# dir) would otherwise be resurrected by every `doctor --fix` tick forever,
# burning the operator's LLM budget and hiding the real defect behind an
# endless stream of fresh containers. So consecutive auto-resume attempts
# are spaced by an escalating backoff and stop entirely after
# AUTO_RESUME_MAX_ATTEMPTS, leaving a readable reason behind.
#
# Both constants live here alone (the tests read them rather than repeating
# the numbers). The schedule's shape mirrors the engine's infra backoff:
# quick first retry (a genuinely transient host hiccup recovers in seconds),
# escalating fast so a hard failure costs at most a handful of containers.
AUTO_RESUME_MAX_ATTEMPTS = 5
AUTO_RESUME_BACKOFF_S = [30, 120, 600, 1800, 3600]


def _auto_resume_state_path(run_id: str) -> Path:
    """The guard's bookkeeping, in the *run* dir (not the config dir, which
    holds the immutable start-time `auto_resume` opt-in): this is mutable
    per-run history, written by whoever runs `doctor --fix` on the host."""
    return run_root(run_id) / "auto-resume.json"


def _read_auto_resume_state(run_id: str) -> dict:
    """The run's `autoResume` record -- {attempts, lastAt, maxAttempts} plus
    the give-up verdict -- normalised so a missing/hand-mangled file reads as
    "no attempts yet" instead of crashing the sweep.

    `iterationsUsed` is the run's iteration count as of the last attempt: it
    is how the guard tells a crash loop (nothing ever progresses) from a run
    that resumed, did real work, and later died again -- the latter resets
    the counter, so a long-lived job is not eventually refused recovery
    because it was recovered four times over its lifetime.
    """
    doc = read_run_json(run_root(run_id), _auto_resume_state_path(run_id).name, {}) or {}
    try:
        attempts = int(doc.get("attempts") or 0)
    except (TypeError, ValueError):
        attempts = 0
    try:
        max_attempts = int(doc.get("maxAttempts") or AUTO_RESUME_MAX_ATTEMPTS)
    except (TypeError, ValueError):
        max_attempts = AUTO_RESUME_MAX_ATTEMPTS
    used = doc.get("iterationsUsed")
    return {"attempts": max(0, attempts),
            "lastAt": doc.get("lastAt"),
            "maxAttempts": max(1, max_attempts),
            "iterationsUsed": used if isinstance(used, int) else None,
            "gaveUp": bool(doc.get("gaveUp")),
            "reason": doc.get("reason")}


def _write_auto_resume_state(run_id: str, state: dict) -> None:
    path = _auto_resume_state_path(run_id)
    if not path.parent.is_dir():
        return
    write_in_run_dir(path.parent, path.name,
                     json.dumps(state, indent=2, sort_keys=True) + "\n")


def _auto_resume_backoff_s(attempts: int) -> int:
    """Seconds that must pass after `attempts` consecutive failed
    auto-resumes before the next one is allowed (0 before the first)."""
    if attempts <= 0:
        return 0
    return AUTO_RESUME_BACKOFF_S[min(attempts, len(AUTO_RESUME_BACKOFF_S)) - 1]


def _auto_resume_give_up_reason(state: dict) -> str:
    return (f"auto-resume gave up after {state['attempts']} attempts "
            f"(max {state['maxAttempts']}, last attempt "
            f"{state['lastAt'] or 'unknown'}): the run's container keeps "
            f"dying without the run making progress, which is a crash loop, "
            f"not a recoverable outage -- investigate, then delete "
            f"auto-resume.json in the run dir to re-arm auto-recovery "
            f"(or resume manually with `ralphctl resume <run-id>`)")


def _auto_resume_decision(run_id: str) -> tuple[str, dict]:
    """Should `doctor --fix` auto-resume this dangling run right now?

    Returns (verdict, state) with verdict one of:
      "go"      -- resume it (and record the attempt),
      "waiting" -- inside the crash-loop backoff, try again later,
      "gave-up" -- AUTO_RESUME_MAX_ATTEMPTS consecutive attempts made no
                   progress; auto-recovery is off for this run until an
                   operator clears the record.
    The returned state is already progress-reset where applicable, so the
    caller can write it back as-is.
    """
    state = _read_auto_resume_state(run_id)
    status = read_run_json(run_root(run_id), "status.json", {}) or {}
    used = status.get("iterationsUsed")
    if (state["attempts"] and isinstance(used, int)
            and state["iterationsUsed"] is not None
            and used > state["iterationsUsed"]):
        # the run got further after the last auto-resume: whatever killed it
        # this time is a new incident, not the same crash loop
        state = {"attempts": 0, "lastAt": None,
                 "maxAttempts": state["maxAttempts"], "iterationsUsed": None,
                 "gaveUp": False, "reason": None}
    if state["attempts"] >= state["maxAttempts"]:
        return "gave-up", state
    wait_s = _auto_resume_backoff_s(state["attempts"])
    since = elapsed_seconds(state["lastAt"]) if state["lastAt"] else None
    if since is not None and since < wait_s:
        return "waiting", state
    return "go", state


def _auto_resume_next_attempt_at(state: dict) -> str | None:
    if not state["lastAt"]:
        return None
    try:
        return utc_from_epoch(parse_utc(str(state["lastAt"]))
                              + _auto_resume_backoff_s(state["attempts"]))
    except (ValueError, TypeError):
        return None


def _write_extra_env_wiring(cdir: Path, pairs: list[str]) -> None:
    """Persist the *resolved* `name=value` pairs contributed by
    `--forward-env`, `--llm-env`, and `--env` at `start` time (task 001,
    same defect class as `_write_llm_wiring`/task 058) so `ralphctl resume`
    can reproduce them byte-for-byte later regardless of the resuming
    shell's own environment. `pairs` is kept in the exact order the flags
    were applied at `start` (forward-env, then llm-env, then env) so a
    later duplicate name wins on replay exactly as it did the first time
    (docker `-e NAME=A -e NAME=B` -- last one wins).

    Same at-rest pattern as `llm-wiring.json`: private file under the job's
    own config dir, 0600, never under the run dir proper, never returned by
    any HTTP route.
    """
    path = _extra_env_wiring_path(cdir)
    if not pairs:
        path.unlink(missing_ok=True)
        return
    path.write_text(json.dumps({"extra_env": pairs}, indent=2))
    os.chmod(path, 0o600)


#: PRD A.4: the variables of the launch contract for docker access. Only a
#: launcher sets them, so no setting of a run passes one on.
RESERVED_LAUNCH_ENV = frozenset({
    "RALPHD_HOST_WORKSPACE", "RALPHD_HOST_WORKSPACES", "RALPHD_HOST_RUN_DIR",
    "RALPHD_RUN_ID", "RALPHD_RUN_LABEL_PREFIX", "RALPHD_DOCKER_REAP",
    "RALPHD_HOST_DOCKER_SOCK", "RALPHD_HOST_DOCKER_PROXY_DIR",
    "RALPHD_PRINCIPAL"})


def _without_reserved_env(pairs: list[str]) -> list[str]:
    """`pairs` (`NAME=value`, or `NAME` for docker to forward) without the
    reserved names, each of which is told on stderr."""
    kept, dropped = [], []
    for pair in pairs:
        name = pair.partition("=")[0]
        (dropped if name in RESERVED_LAUNCH_ENV else kept).append(pair)
    for name in dict.fromkeys(pair.partition("=")[0] for pair in dropped):
        print(f"ralphctl: warning: {name} is reserved for the launcher and is not passed on",
              file=sys.stderr)
    return kept


def _read_extra_env_wiring(cdir: Path) -> list[str]:
    """The ordered `name=value` list persisted by `_write_extra_env_wiring`,
    or an empty list for a run started before task 001 (no file at all)."""
    doc = _read_json(_extra_env_wiring_path(cdir), {}) or {}
    return list(doc.get("extra_env") or [])


# recognized creds extras copied verbatim alongside *.env and *.vars files
_CREDS_EXTRA_FILES = ("gitconfig", "git-credentials", "netrc", "setup.sh")
_CREDS_SKIP_REASON = "not `*.env`, `*.vars` or a recognized extra"


def _creds_skipped(src: Path) -> list[tuple[str, bool]]:
    """`(name, is_dir)` for every entry of the creds directory `src` that
    `_copy_creds` would NOT copy, sorted by name: anything that is not a
    `*.env`/`*.vars` file, a recognized extra file or the `ssh/` directory.
    Hidden entries count -- nothing is dropped without being named."""
    copied_globs = {p for pat in ("*.env", "*.vars") for p in src.glob(pat)
                    if p.is_file()}
    out: list[tuple[str, bool]] = []
    for entry in sorted(src.iterdir(), key=lambda p: p.name):
        if entry in copied_globs:
            continue
        if entry.name in _CREDS_EXTRA_FILES and entry.is_file():
            continue
        if entry.name == "ssh" and entry.is_dir():
            continue
        out.append((entry.name, entry.is_dir()))
    return out


def _creds_skipped_line(name: str, is_dir: bool) -> str:
    kind = "directory " if is_dir else ""
    return f"ignored {kind}`{name}{'/' if is_dir else ''}` ({_CREDS_SKIP_REASON})"


def _copy_creds(src: Path, cdir: Path) -> None:
    """Copy `*.env`, `*.vars` (non-secret values, #314) plus recognized
    extras (gitconfig, git-credentials, netrc, ssh/, setup.sh) from `src`
    into the job config dir's `creds/`. Anything else in `src` is not copied,
    and every such file or directory is named on stderr. The engine (not this
    CLI) places these under $HOME/.creds etc. at container startup -- this
    only stages the config-dir copy that gets mounted read-only at /config.
    """
    src = src.expanduser().resolve()
    if not src.is_dir():
        die(2, f"--creds: {src} is not a directory")
    dest = cdir / "creds"
    dest.mkdir(exist_ok=True)
    for pattern in ("*.env", "*.vars"):
        for cred_file in sorted(src.glob(pattern)):
            if cred_file.is_file():
                shutil.copy2(cred_file, dest / cred_file.name)
    for name in _CREDS_EXTRA_FILES:
        f = src / name
        if f.is_file():
            shutil.copy2(f, dest / name)
            if name == "setup.sh":
                (dest / name).chmod((dest / name).stat().st_mode | 0o100)
    ssh_src = src / "ssh"
    if ssh_src.is_dir():
        shutil.copytree(ssh_src, dest / "ssh", dirs_exist_ok=True)
    for name, is_dir in _creds_skipped(src):
        print(f"--creds: {_creds_skipped_line(name, is_dir)}", file=sys.stderr)


def _doctor_creds_skipped(reg: Path) -> list[dict]:
    """What `--creds` would skip, for `ralphctl doctor`: the registry's
    default creds directory (`<registry>/creds`) and every template's creds
    directory (the `creds:` name in its `job.yaml`, default `creds`). Only
    directories that exist are reported; one entry per skipped file or
    directory: `{source, name, directory}`."""
    sources: list[tuple[str, Path]] = [("registry creds", reg / "creds")]
    tdir_root = reg / "templates"
    if tdir_root.is_dir():
        for tdir in sorted(p for p in tdir_root.iterdir() if p.is_dir()):
            cname = "creds"
            cfg_file = tdir / "job.yaml"
            try:
                cfg = yaml.safe_load(cfg_file.read_text()) if cfg_file.is_file() else None
            except (OSError, yaml.YAMLError):
                cfg = None
            if isinstance(cfg, dict) and cfg.get("creds"):
                cname = str(cfg["creds"])
            sources.append((f"template {tdir.name}", tdir / cname))
    found: list[dict] = []
    for label, d in sources:
        try:
            if not d.is_dir():
                continue
            skipped = _creds_skipped(d)
        except OSError:
            continue
        for name, is_dir in skipped:
            found.append({"source": label, "path": str(d), "name": name,
                          "directory": is_dir})
    return found


def _copy_skills(sdir: str, cdir: Path) -> None:
    """Validate and copy one --skills argument into the job config dir's
    `skills/`. `src` must either:
      - contain a `SKILL.md` itself (one skill), or
      - be a directory whose every immediate subdirectory contains a
        `SKILL.md` (a directory-of-skills, expanded to one copy per child).
    Anything else is a usage error (exit 2), naming the offending path.
    """
    src = Path(sdir).expanduser().resolve()
    if not src.is_dir():
        die(2, f"--skills: {src} is not a directory")
    (cdir / "skills").mkdir(exist_ok=True)
    if (src / "SKILL.md").is_file():
        shutil.copytree(src, cdir / "skills" / src.name, dirs_exist_ok=True)
        return
    children = sorted(p for p in src.iterdir() if p.is_dir())
    if children and all((c / "SKILL.md").is_file() for c in children):
        for c in children:
            shutil.copytree(c, cdir / "skills" / c.name, dirs_exist_ok=True)
        return
    die(2, f"--skills: {src} is neither a skill (no SKILL.md) nor a directory "
           f"of skills (not every immediate child has a SKILL.md)")


def _parse_workspace_specs(specs: list[str]) -> list[tuple[str | None, Path]]:
    """Parse repeatable `--workspace DIR[:NAME]` values into (name-or-None,
    resolved host path) pairs, validating each dir exists. A bare `DIR` (no
    `:NAME`) is unnamed -- when it is the *only* entry it mounts at
    /workspace exactly as before; two or more entries each require a name
    (enforced by the caller, since a single named entry is legal too).
    """
    out: list[tuple[str | None, Path]] = []
    for spec in specs:
        raw, name = spec, None
        if ":" in spec:
            head, _, tail = spec.rpartition(":")
            if head and WORKSPACE_NAME_RE.match(tail):
                raw, name = head, tail
        ws = Path(raw).expanduser().resolve()
        if not ws.is_dir():
            die(2, f"workspace {ws} is not a directory")
        out.append((name, ws))
    return out


def _workspace_layout(specs: list[str]) -> list[tuple[str | None, Path]]:
    """`_parse_workspace_specs` plus the layout rule `start` and `resume` share:
    one directory may go without a name, two or more each need one."""
    parsed = _parse_workspace_specs(specs)
    if len(parsed) > 1 and any(name is None for name, _ in parsed):
        die(2, "when more than one --workspace is given, every one "
               "needs a name: --workspace DIR:NAME")
    return parsed


# ------------------------------------------------------- job image (#20 H1)
# Producing the job image, as opposed to hashing its inputs (cli/image.py) or
# selecting somebody else's tag. `container/Dockerfile` has existed since v0.1
# and nothing ever built it: two runs of this project executed a ten-day-old
# engine and no surface could say so. Tagging by content hash makes "the image
# matches the source" structural -- a source change produces a new tag, and a
# missing tag is a build.

# How the image `start` is about to run was arrived at. Recorded here as
# vocabulary (task 036 puts it in run state, task 037 compares it against the
# current source hash) so no surface invents its own word for it.
IMAGE_SOURCE_PINNED = "pinned"        # --image / RALPHD_IMAGE / template / registry
IMAGE_SOURCE_CACHED = "cached"        # the hashed tag already present -- tag lookup only
IMAGE_SOURCE_BUILT = "built"          # the hashed tag was missing and got built
IMAGE_SOURCE_UNHASHABLE = "unhashable"  # no source tree to hash (wheel/pipx)
# Task 036 (#20 H4): `resume` reproducing the image THIS RUN started on, from
# the record in its own run state -- neither hashed nor built, just reused.
IMAGE_SOURCE_RECORDED = "recorded"
# ... and the last resort: a run whose state records no image and whose job.yaml
# holds no recipe (a pre-v0.6 run dir), resumed on DEFAULT_IMAGE. A word of its
# own because it is the one case where nothing at all is known about the image
# -- neither content hash nor operator intent (task 037 must not read it as a
# deliberate pin).
IMAGE_SOURCE_DEFAULT = "default"

# `cached`/`built` describe *both* hashed repositories, and `imageBase` is what
# tells them apart: None for the default `ralphd:<hash>`, the operator's base
# reference for a derived `ralphd-derived:<hash>` (task 034, requirement H2).
# One vocabulary rather than two more words, because the *act* is the same one
# -- hash the inputs, look the tag up, build only on a miss -- and only the
# ingredients differ.
IMAGE_NO_SOURCE_TO_DERIVE = (
    "cannot derive a job image from base {base}: no ralphd source to layer on "
    f"top of it -- no checkout next to this install (no {image.SOURCE_MARKER}) "
    f"and no packaged image inputs inside it (no "
    f"{image.PACKAGED_DIR_NAME}/{image.SOURCE_MARKER}). Install ralphd from a "
    "checkout or a wheel that ships its image inputs, or pin a finished image "
    "with --image (which is run as-is, not used as a base).")
IMAGE_BASE_AND_PIN_NOTICE = (
    "--image and --base-image/--dockerfile are different things: --image (or "
    "RALPHD_IMAGE, or a template's or the registry's image) pins a finished "
    "job image and runs it as-is, while --base-image and --dockerfile supply a "
    "base to layer the engine and pi onto. Pass one or the other, not both.")
IMAGE_BASE_AND_DOCKERFILE_NOTICE = (
    "--base-image and --dockerfile are two ways to supply the same thing -- "
    "the base the job image is derived from: one names an image that already "
    "exists, the other a recipe to build one. Pass one or the other, not both.")
IMAGE_DOCKERFILE_UNUSABLE = "cannot build a base image from {what}: {why}"

# Task 036 (#20 H4): what `resume` says when the image a run started on cannot
# be reproduced exactly. Every one of these is a warning, never a refusal: a
# resume that will not start is worse than a resume the operator was told about.
IMAGE_RECORDED_MOVED_NOTICE = (
    "run state records this run's image as {ref} (id {short}), but {ref} now "
    "names a different image -- running the recorded id instead, so this "
    "resume continues on the image the run started on.")
IMAGE_RECORDED_ID_GONE_NOTICE = (
    "run state records this run's image as {ref} (id {short}), but {ref} now "
    "names a different image and the recorded id is no longer on this daemon "
    "-- running {ref} as it is today. This resume may run a different engine "
    "than the run started with.")
IMAGE_RECORDED_GONE_NOTICE = (
    "the image this run started on ({ref}) is no longer on this daemon -- "
    "rebuilding one from this run's own base_image recipe instead. This "
    "resume may run a different engine than the run started with.")

# The three keys that decide which image `start` runs, resolved as ONE unit
# (`_resolve_image_supply`, task 035 / requirement H3) rather than field by
# field: they are three answers to the same question, so the most specific
# *level* that answers it wins whole, instead of a `--dockerfile` on the
# command line being silently combined with a registry-wide `image:` pin from
# `config.yaml`.
IMAGE_SUPPLY_KEYS = ("image", "base_image", "dockerfile")
IMAGE_SUPPLY_FLAGS = {"image": "--image", "base_image": "--base-image",
                      "dockerfile": "--dockerfile"}
IMAGE_SUPPLY_LEVEL_FLAG = "the command line"
IMAGE_SUPPLY_LEVEL_TEMPLATE = "the template's job.yaml"
IMAGE_SUPPLY_LEVEL_REGISTRY = "the registry's config.yaml"
IMAGE_SUPPLY_CLASH_NOTICE = (
    "{where} supplies both {keys}, which contradict each other: --image / "
    "image: pins a finished job image and runs it as-is, while --base-image / "
    "base_image: and --dockerfile / dockerfile: supply a base to layer the "
    "engine and pi onto. Set exactly one of the three per level.")

# Bounded build output (requirement H4: "visible enough to debug a failing
# build without drowning the start path"). Every line is echoed, prefixed and
# clipped, until ECHO_LINES; past that only the last TAIL_LINES are kept, and
# they are printed if -- and only if -- the build then fails.
IMAGE_BUILD_ECHO_LINES = 200
IMAGE_BUILD_TAIL_LINES = 40
IMAGE_BUILD_LINE_WIDTH = 200
IMAGE_BUILD_PREFIX = "  build: "
IMAGE_BUILD_ELIDED_NOTICE = (
    f"... more than {IMAGE_BUILD_ECHO_LINES} lines of build output; "
    f"showing the last {IMAGE_BUILD_TAIL_LINES} only if the build fails")
IMAGE_NO_SOURCE_NOTICE = (
    "cannot hash the job image inputs: no ralphd checkout next to this install "
    f"(no {image.SOURCE_MARKER}) and no packaged image inputs inside it (no "
    f"{image.PACKAGED_DIR_NAME}/{image.SOURCE_MARKER}), so nothing can be "
    f"built from content -- falling back to {DEFAULT_IMAGE}. Pin one with "
    "--image, or see docs/architecture.md on where the image inputs come from.")
# Task 038 (#20 H4), the packaging interaction, decided: a wheel/pipx install
# ships the image inputs as package data and builds from a staged copy of them.
# Said out loud on every such build, because it is a different provenance for
# the same tag -- the inputs are the ones frozen at install time, not a working
# tree the operator can edit -- and requirement H4 asks for the packaging
# fallback to be observable rather than a silent behaviour change.
IMAGE_PACKAGED_INPUTS_NOTICE = (
    "job image inputs come from this install's own package data ({where}): "
    f"there is no ralphd checkout next to it (no {image.SOURCE_MARKER}), so "
    "container/ and the install recipe are taken from the wheel and the "
    "installed engine is staged into a build context. This produces the same "
    "content-hashed tag a checkout of this version builds.")


def image_exists(ref: str) -> bool:
    """Is this image reference present on the local daemon? (The cache check.)"""
    return sh([DOCKER, "image", "inspect", ref]).returncode == 0


#: The sentence in which `docker image inspect` says that the daemon has no such
#: image, docker's or podman's. The reference is not compared: each names it in
#: its own spelling.
_MISSING_IMAGE_ANSWER = re.compile(
    r"(?:(?:Error(?: response from daemon)?: )?No such (?:image|object): \S+"
    r"|Error: \S+: image not known)",
    re.IGNORECASE)

#: The start of a line that the client itself marks as a warning or a notice.
_CLIENT_NOTICE_LINE = re.compile(
    r'WARNING|time=(?:"[^"]*"|\S+) level=warning(?: |$)|Emulate Docker CLI using podman')

#: What `docker image inspect --format '{{.Id}}'` answers: `sha256:` and the
#: digest's 64 hexadecimal digits. Podman leaves the algorithm out.
_IMAGE_ID_ANSWER = re.compile(r"(?:sha256:)?[0-9a-f]{64}")


def _is_missing_image_answer(stderr: str) -> bool:
    """True when `stderr` is one sentence saying that there is no such image,
    beside nothing but the client's own warnings and notices."""
    said = [line for line in stderr.strip().splitlines()
            if not _CLIENT_NOTICE_LINE.match(line)]
    return len(said) == 1 and _MISSING_IMAGE_ANSWER.fullmatch(said[0].strip()) is not None


def inspect_image(ref: str, undecided: list[str] | None = None
                  ) -> tuple[bool, str | None]:
    """`(present, image id)` for a reference on the local daemon (task 036).

    Two questions in one call because they must be answered about the same
    instant: `resume` has to know both whether the image it recorded is still
    here *and* whether that reference still names the same image (a mutable pin
    like `ralphd:dev` moves under a run). `(False, None)` for an absent
    reference; `(True, None)` when the daemon has it but would not say which id
    (never inferred as absence -- unknown is not gone).

    An inspection that fails without the client saying that it has no such image
    (`_is_missing_image_answer`) also answers `(False, None)`, and is described in `undecided` when given.
    One that succeeds with an answer that is not an image id is described there
    too; the image is still present.
    """
    res = sh([DOCKER, "image", "inspect", "--format", "{{.Id}}", ref])
    if res.returncode != 0:
        said = res.stderr.strip()
        if undecided is not None and not _is_missing_image_answer(said):
            undecided.append(f"docker image inspect {ref} failed: "
                             f"{said or f'exit {res.returncode}'}")
        return False, None
    answer = res.stdout.strip()
    if undecided is not None and not _IMAGE_ID_ANSWER.fullmatch(answer):
        undecided.append(f"docker image inspect {ref} failed: its answer is not an "
                         f"image id: {answer[:200]!r}")
    return True, answer or None


def _is_label_set(answer: object) -> bool:
    """Whether a decoded `{{json .Config.Labels}}` answer is an image's labels:
    an object whose values are strings, or null for an image without any."""
    return answer is None or (isinstance(answer, dict)
                              and all(isinstance(value, str) for value in answer.values()))


#: PRD A.4: the image label of a job image that runs the labelling proxy. It
#: describes the image, so its name does not follow the label prefix.
DOCKER_PROXY_LABEL = "ralphd.docker-proxy"


def _image_runs_proxy(ref: str, resuming: bool = False) -> bool:
    """Whether the image carries `ralphd.docker-proxy=1`. One that is not on
    this daemon is pulled first. A pull or an inspection that fails, or one
    whose answer is not a set of labels, ends the command: `start` with exit 1,
    a `resume`, whose step 1 this is (H.2), with exit 2 and nothing changed."""
    code, unchanged = (2, " -- nothing was changed") if resuming else (1, "")
    argv = [DOCKER, "image", "inspect", "--format", "{{json .Config.Labels}}", ref]
    res = sh(argv)
    if res.returncode != 0:
        print(f"ralphctl: pulling job image {ref} to check it", file=sys.stderr)
        pulled = sh([DOCKER, "pull", ref])
        if pulled.returncode != 0:
            die(code, f"docker pull {ref} failed: {pulled.stderr.strip()}{unchanged}")
        res = sh(argv)
        if res.returncode != 0:
            die(code, f"docker image inspect {ref} failed: {res.stderr.strip()}{unchanged}")
    try:
        labels = json.loads(res.stdout)
        readable = _is_label_set(labels)
    except (ValueError, RecursionError):
        readable = False
    if not readable:
        die(code, f"docker image inspect {ref} failed: its answer is not the image's "
                  f"labels: {res.stdout.strip()[:200]!r}{unchanged}")
    return (labels or {}).get(DOCKER_PROXY_LABEL) == "1"


def _check_proxy_image(run_id: str, ref: str, prefix: str, docker_reap: str,
                       resuming: argparse.Namespace | None = None) -> bool:
    """PRD A.4, for a launch with docker access, before it changes anything:
    True for an image that runs the labelling proxy. One that does not gets the
    host's socket as it is, with one warning line, and is refused with exit 2
    where that would break a promise: under another prefix than the default,
    under another `docker_reap` than `caller`, and while a container of this
    prefix and run id carries `<prefix>.reap=no`, which the older engine in
    such an image could remove. `resuming` is `resume`'s arguments: a refusal
    there names its own ways on."""
    if _image_runs_proxy(ref, resuming=resuming is not None):
        return True
    missing = f"the image {ref} lacks the label {DOCKER_PROXY_LABEL}=1"
    if resuming is None:
        who, unchanged = "--allow-docker", "nothing was started"
        image_option, another = "", "another --run-id"
    else:
        who, unchanged = "ralphctl resume", "nothing was changed"
        image_option, another = " (--image REF)", "pass --no-allow-docker"

    def refuse(why: str) -> NoReturn:
        if resuming is not None and not resuming.image:
            resuming.resume_options = "--image REF"
        die(2, f"{who}: {missing}{why}")

    if prefix != siblings_mod.DEFAULT_LABEL_PREFIX or docker_reap != DEFAULT_DOCKER_REAP:
        setting = (f"the label prefix {prefix!r}" if prefix != siblings_mod.DEFAULT_LABEL_PREFIX
                   else f"docker_reap {docker_reap!r}")
        otherwise = (f" -- {unchanged}. Use a job image built by this version{image_option}, "
                     f"or {another}" if resuming is not None
                     else ". Use a job image built by this version")
        refuse(f", so nothing would label what the job creates: it is refused under "
               f"{setting}{otherwise}")
    found, error = siblings_mod.list_candidates(
        run_id, lambda argv: sh([DOCKER, *argv]), prefix)
    if error:
        refuse(f", and the containers of run {run_id} cannot be listed ({error}), so none of "
               f"them may be labelled {prefix}.reap=no -- {unchanged}; fix docker access and "
               "retry")
    kept = [f"{c.name} ({c.id[:12]})" for c in found if c.kept]
    if kept:
        refuse(f", and the engine in it could remove the containers of run {run_id} labelled "
               f"{prefix}.reap=no: {', '.join(kept)} -- {unchanged}. Use a job image built by "
               f"this version{image_option}, {another}, or remove them by hand")
    print(f"ralphctl: warning: {missing}: labels are not enforced for this run, and the job "
          "gets the host docker socket as it is", file=sys.stderr)
    return False


def container_image_id(container: str) -> str | None:
    """The content id of the image a container is actually running, or None.

    Asked of the container rather than of the reference on purpose: it is the
    only answer that stays true for a reference the daemon resolved itself (a
    pinned tag `docker run` pulled, or a tag that moves later). Never fatal --
    an unanswerable id is recorded as absent, not as an error.
    """
    res = sh([DOCKER, "inspect", "--format", "{{.Image}}", container])
    if res.returncode != 0:
        return None
    return res.stdout.strip() or None


def _image_build_env() -> dict:
    """Environment for the build.

    Defaults to the legacy builder because the case ralphd itself has to work
    in is a build from *inside* a job container, which ships the static docker
    client only -- no buildx plugin, so a BuildKit build there fails with a
    confusing "buildx not found". An operator who has BuildKit and wants it
    sets `DOCKER_BUILDKIT=1` themselves; we never override that choice.
    """
    env = dict(os.environ)
    env.setdefault("DOCKER_BUILDKIT", "0")
    return env


def _build_image(tag: str, root: Path, dockerfile: Path,
                 label: str = "job image") -> tuple[int, list[str], bool]:
    """Build `tag` from `root` with `dockerfile`; return (code, tail, elided).

    `label` names *what* is being built, for the operator watching stderr: the
    job image itself, or (task 035) the base image an operator's own
    `--dockerfile` produces before the engine is layered onto it.

    Output is streamed as it arrives (a 20-minute image build must not look
    hung) but bounded: clipped per line, capped at IMAGE_BUILD_ECHO_LINES, and
    the last IMAGE_BUILD_TAIL_LINES retained for the caller to print on
    failure. On stderr, because stdout of `start` is the run's own report.
    """
    cmd = [DOCKER, "build", "-t", tag, "-f", str(dockerfile), str(root)]
    print(f"ralphctl: building {label} {tag} from {root}", file=sys.stderr)
    tail: list[str] = []
    echoed = 0
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True,
                                bufsize=1, env=_image_build_env())
    except OSError as e:
        return 127, [str(e)], False
    assert proc.stdout is not None
    for raw in proc.stdout:
        line = raw.rstrip("\n")[:IMAGE_BUILD_LINE_WIDTH]
        tail.append(line)
        del tail[:-IMAGE_BUILD_TAIL_LINES]
        if echoed < IMAGE_BUILD_ECHO_LINES:
            print(f"{IMAGE_BUILD_PREFIX}{line}", file=sys.stderr)
        elif echoed == IMAGE_BUILD_ECHO_LINES:
            print(f"{IMAGE_BUILD_PREFIX}{IMAGE_BUILD_ELIDED_NOTICE}",
                  file=sys.stderr)
        echoed += 1
    return proc.wait(), tail, echoed > IMAGE_BUILD_ECHO_LINES


def _report_build_failure(code: int, tail: list[str], elided: bool,
                          what: str) -> None:
    """Die (exit 1) on a failed build, showing the tail only if it was elided.

    Re-printing the tail when the live echo was complete would repeat lines
    the operator already has above: noise, not context.
    """
    if elided:
        print(f"{IMAGE_BUILD_PREFIX}last {len(tail)} lines:", file=sys.stderr)
        for line in tail:
            print(f"{IMAGE_BUILD_PREFIX}{line}", file=sys.stderr)
    die(1, f"job image build failed (exit {code}): {what}. No run state was "
           f"created -- fix the build, or pin an existing image with --image.")


def _dockerfile_base_image(spec: str) -> image.DockerfileBase:
    """Build (or reuse) the operator's own Dockerfile as a *base* image.

    Requirement H3's third supply point: `--dockerfile <path>` (or a
    `dockerfile:` key in a template's job.yaml / the registry config) is built
    with the Dockerfile's own directory as the build context and tagged
    `ralphd-base:<hash>` over that context -- and the result is a **base**, not
    the job image: the engine and pi are layered onto it by `_derived_job_image`
    exactly as for `--base-image`. Two builds, two cache keys, one rule: hash
    the inputs, look the tag up, build only on a miss.
    """
    try:
        df = image.dockerfile_base(spec)
    except image.ImageInputError as e:
        die(2, IMAGE_DOCKERFILE_UNUSABLE.format(what=f"--dockerfile {spec}",
                                                why=e))
    if image_exists(df.tag):
        return df
    code, tail, elided = _build_image(df.tag, df.context, df.dockerfile,
                                     label="base image")
    if code != 0:
        _report_build_failure(code, tail, elided,
                              f"{df.tag} from {df.dockerfile} with "
                              f"{df.context} as the context")
    print(f"ralphctl: built base image {df.tag}", file=sys.stderr)
    return df


def _derived_job_image(base: str, src: Path,
                       dockerfile: Path | None = None) -> dict:
    """Resolve (and on a cache miss build) the image derived from `base`.

    Requirement H2: a user-supplied base image is **not** the job image. The
    engine and pi are layered on top of it by a generated Dockerfile
    (`image.derive`), the result is tagged `ralphd-derived:<hash>` where the
    hash covers the base reference *and* the source *and* the recipe, and it is
    cached and invalidated by exactly the same rules as the default image: one
    `image inspect`, a build only on a miss. The base itself is never run -- it
    has no `ralphd-engine` in it.

    `dockerfile` is the operator's own recipe when the base came from one (task
    035), recorded on the result so a later surface can say where the base came
    from rather than only that it was `ralphd-base:<hash>`.
    """
    try:
        derived = image.derive(src, base)
    except image.ImageInputError as e:
        # An unusable base, or a `container/Dockerfile` that no longer declares
        # what the recipe copies out of it: refuse, never build something else.
        die(2, f"cannot derive a job image from base {base}: {e}")
    if not derived.tree.complete:
        print(f"ralphctl: warning: image inputs missing from {src}: "
              f"{', '.join(derived.tree.missing)}", file=sys.stderr)
    fields = {"imageHash": derived.hash, "imageBase": derived.base,
              "imageDockerfile": str(dockerfile) if dockerfile else None}
    if image_exists(derived.tag):
        return {"image": derived.tag, "imageSource": IMAGE_SOURCE_CACHED,
                **fields}
    print(f"ralphctl: deriving job image {derived.tag} from base "
          f"{derived.base}", file=sys.stderr)
    # The generated Dockerfile lives outside the build context on purpose: it
    # is a build input, not a source file, and writing it into the checkout
    # would leave litter behind a failed build (and race two concurrent
    # `start`s over the same path).
    with tempfile.TemporaryDirectory(prefix="ralphd-derived-") as td:
        dockerfile = Path(td) / "Dockerfile"
        dockerfile.write_text(derived.dockerfile)
        code, tail, elided = _build_image(derived.tag, derived.root, dockerfile)
    if code != 0:
        _report_build_failure(code, tail, elided,
                              f"{derived.tag} derived from base "
                              f"{derived.base} with {src} as the context")
    print(f"ralphctl: built job image {derived.tag}", file=sys.stderr)
    return {"image": derived.tag, "imageSource": IMAGE_SOURCE_BUILT, **fields}


@contextlib.contextmanager
def _image_inputs_tree(supply: image.InputsSupply):
    """Yield a build context for `supply` -- staging package data if that is
    where this install's image inputs live (task 038, requirement H4).

    A checkout yields its own tree and nothing is copied. A wheel/pipx install
    yields a temporary context assembled by `image.stage_inputs`, which lives
    exactly as long as the build that needs it: the context is derived data, so
    leaving it behind (in the install directory, or anywhere else) would be
    litter that the next build has to distrust.

    Never silent: the staged case announces itself on stderr, since the same tag
    is then built from inputs frozen at install time rather than from a tree the
    operator can edit.
    """
    if supply.kind == image.INPUTS_CHECKOUT:
        yield supply.root
        return
    print("ralphctl: " + IMAGE_PACKAGED_INPUTS_NOTICE.format(
        where=supply.packaged), file=sys.stderr)
    with tempfile.TemporaryDirectory(prefix="ralphd-image-inputs-") as td:
        yield image.stage_inputs(supply, Path(td))


def resolve_job_image(selected: str | None, *, base: str | None = None,
                      dockerfile: str | None = None,
                      root: Path | None = None) -> dict:
    """Resolve the image `start` will run, building it if it does not exist.

    The one place image *production* happens. Returns
    `{image, imageSource, imageHash, imageBase, imageDockerfile}` --
    `imageHash` is None whenever the reference was not derived from content, so
    a later surface can tell "pinned, staleness unknowable" from "built from
    this exact source"; `imageBase` is non-None exactly when the reference is a
    *derived* image, whose hash is a function of that base as well as of the
    source; `imageDockerfile` is non-None exactly when that base was itself
    built from an operator's own recipe.

    `selected` not None (an `--image` flag, `RALPHD_IMAGE`, a template's or the
    registry's `image`) pins it: **no hash is computed and no build runs**, so
    deliberately running an old engine stays possible and cheap.

    `base` not None (requirement H2) makes that reference a *base layer*: the
    engine and pi are layered on top of it and the derived image is what runs.
    `dockerfile` not None (requirement H3) builds that recipe into a base first
    -- with its own directory as the build context -- and then derives from it,
    so the two are alternative spellings of the same ingredient and passing
    both is a usage error.

    The build context is this install's image inputs: its checkout when there is
    one, otherwise (task 038) a staged copy of the inputs the wheel ships, which
    hashes to the same tag. Only an install with neither falls back to
    DEFAULT_IMAGE, and it says so.

    Dies (exit 1) on a failed build, exit 2 on contradictory input. Callers
    must call this *before* creating any run state -- requirement H4: no
    half-registered run.
    """
    if selected and (base or dockerfile):
        die(2, IMAGE_BASE_AND_PIN_NOTICE)
    if base and dockerfile:
        die(2, IMAGE_BASE_AND_DOCKERFILE_NOTICE)
    if selected:
        return {"image": selected, "imageSource": IMAGE_SOURCE_PINNED,
                "imageHash": None, "imageBase": None, "imageDockerfile": None}
    supply = image.find_inputs(root)
    if not supply.buildable:
        if base or dockerfile:
            # Deriving needs the engine source to install: there is no
            # fallback that could honour the operator's base, so this is an
            # error rather than the observable default below.
            die(1, IMAGE_NO_SOURCE_TO_DERIVE.format(
                base=base or f"the image built from {dockerfile}"))
        print(f"ralphctl: warning: {IMAGE_NO_SOURCE_NOTICE}", file=sys.stderr)
        return {"image": DEFAULT_IMAGE, "imageSource": IMAGE_SOURCE_UNHASHABLE,
                "imageHash": None, "imageBase": None, "imageDockerfile": None}
    with _image_inputs_tree(supply) as src:
        recipe = None
        if dockerfile:
            # The operator's own recipe becomes a hash-tagged base image; the
            # job image is then derived from that tag by the H2 path below.
            recipe = _dockerfile_base_image(dockerfile)
            base = recipe.tag
        if base:
            return _derived_job_image(
                base, src, dockerfile=recipe.dockerfile if recipe else None)
        tree = image.hash_image_inputs(src)
        tag = image.image_tag(tree.hash)
        if not tree.complete:
            # A hash over a partial input set is still a real hash of what is
            # there, but the build is likely to fail on the missing piece -- say
            # so now rather than letting `pip install /opt/ralphd` explain it.
            print(f"ralphctl: warning: image inputs missing from {src}: "
                  f"{', '.join(tree.missing)}", file=sys.stderr)
        if image_exists(tag):
            return {"image": tag, "imageSource": IMAGE_SOURCE_CACHED,
                    "imageHash": tree.hash, "imageBase": None,
                    "imageDockerfile": None}
        code, tail, elided = _build_image(tag, src, src / image.SOURCE_MARKER)
        if code != 0:
            _report_build_failure(code, tail, elided,
                                  f"{tag} from {src} ({image.SOURCE_MARKER})")
        print(f"ralphctl: built job image {tag}", file=sys.stderr)
        return {"image": tag, "imageSource": IMAGE_SOURCE_BUILT,
                "imageHash": tree.hash, "imageBase": None,
                "imageDockerfile": None}


def _image_record_fields(resolved: dict, container: str) -> dict:
    """The job-image record `start`/`resume` write into host.json beside
    `image` (task 036, requirement H4).

    Two halves: the *provenance* `resolve_job_image`/`_resume_image` reported
    (how the reference was arrived at, the content hash it was tagged by, the
    base and the operator Dockerfile behind it), and the *identity* of the image
    the container actually got -- observed from the container itself, so a
    pinned reference the daemon pulled, or one that moves tomorrow, is still
    recorded as the image this run runs.

    Keys nothing is known about are omitted rather than written as nulls, which
    is host.json's existing convention (`network`/`workspace`); readers get the
    explicit-null contract from `engine.state.image_record` instead. `image`
    itself is left to the caller, which already writes it.
    """
    fields = {k: v for k, v in resolved.items()
              if k in IMAGE_RECORD_KEYS and k != "image" and v is not None}
    observed = container_image_id(container)
    if observed:
        fields["imageId"] = observed
    return fields


# ------------------------------------------- job-image staleness (#20 H4)
# Requirement H4: `doctor` reports image **staleness** -- the source hash
# against the tag in use -- not merely that some image exists. "Exists" was
# the pre-v0.6 check, and it is exactly the check that let two runs of this
# project execute a ten-day-old engine with nothing to say so.
#
# The whole difficulty is that a tag is only comparable to a source hash when
# it was *produced* by hashing that source. There are three hash namespaces
# (`ralphd:<hash>`, `ralphd-derived:<hash>`, `ralphd-base:<hash>`, task 032-035)
# and only the first is a function of ralphd's source alone; a pinned or
# hand-built reference is a function of nothing this host can recompute. So
# there are FOUR answers, not two, and `unknowable` is a first-class one:
# reporting a pin as "up to date" would be the same lie in the other direction.
IMAGE_STALENESS_FRESH = "fresh"          # built from exactly these inputs
IMAGE_STALENESS_STALE = "stale"          # hashed from some other source tree
IMAGE_STALENESS_MISSING = "missing"      # not on this daemon at all
IMAGE_STALENESS_UNKNOWABLE = "unknowable"  # not comparable to a source hash
IMAGE_STALENESS_VERDICTS = (IMAGE_STALENESS_FRESH, IMAGE_STALENESS_STALE,
                            IMAGE_STALENESS_MISSING,
                            IMAGE_STALENESS_UNKNOWABLE)

# Which hash namespace a reference lives in -- read with cli/image.py's own
# readers (`tag_hash`/`derived_tag_hash`/`base_tag_hash`), never by matching
# the string here, so "what is a ralphd tag" stays defined in one module.
IMAGE_TAG_DEFAULT = "default"    # ralphd:<hash>         -- comparable
IMAGE_TAG_DERIVED = "derived"    # ralphd-derived:<hash> -- covers a base too
IMAGE_TAG_BASE = "base"          # ralphd-base:<hash>    -- covers a context
IMAGE_TAG_UNHASHED = "unhashed"  # a pin, a registry ref, a hand-built tag
IMAGE_TAG_NONE = "none"          # nothing recorded at all

IMAGE_FRESH_NOTE = (
    "{ref} was built from exactly this source tree's image inputs (source "
    "hash {source})")
IMAGE_STALE_NOTE = (
    "{ref} was built from different image inputs than this source tree, whose "
    "job image is {expected} -- a run on {ref} executes an engine that is not "
    "this source")
IMAGE_MISSING_BUILDABLE_NOTE = (
    "{ref} is this source tree's job image but is not on this daemon -- the "
    "next `ralphctl start` builds it")
IMAGE_MISSING_NOTE = (
    "{ref} is not on this daemon and is not this source tree's job image "
    "({expected}), so nothing here builds it: a run on {ref} cannot start")
IMAGE_NO_SOURCE_HASH_NOTE = (
    "{ref} cannot be compared against a source hash: this install has neither "
    "a ralphd checkout next to it (no {marker}) nor packaged image inputs "
    "inside it to hash")
IMAGE_DERIVED_NOTE = (
    "{ref} is a derived image, whose hash covers the base image it was layered "
    "onto as well as ralphd's source, so it is not comparable to a bare source "
    "hash -- this source tree's own default job image is {expected}")
IMAGE_BASE_TAG_NOTE = (
    "{ref} is a base image built from an operator's own Dockerfile, whose hash "
    "covers that build context rather than ralphd's source, so it is not "
    "comparable to a source hash -- this source tree's own default job image "
    "is {expected}")
IMAGE_PIN_NOTE = (
    "{ref} was not produced by hashing ralphd's source, so whether it matches "
    "this source tree cannot be established -- this source tree's own job "
    "image is {expected}")
IMAGE_NO_REFERENCE_NOTE = (
    "no image reference is recorded for this run, so which engine it runs "
    "cannot be established (a run dir written before v0.6 records none)")
# Appended to an `unknowable` verdict for a run: the record's own word for how
# the reference was chosen (IMAGE_SOURCE_*), which is the only thing that can
# explain the ignorance -- `pinned` and `default` mean staleness is unknowable
# by construction, not that the image is current.
IMAGE_RECORDED_SOURCE_CLAUSE = " (run state records it as `{source}`)"
IMAGE_NO_SOURCE_EXPECTED = "unknown (nothing here to hash)"


def image_tag_kind(ref: str | None) -> tuple[str, str | None]:
    """`(namespace, content hash)` for an image reference (task 037).

    The hash is read by cli/image.py's own three readers rather than by
    pattern-matching a tag here: they are what define the namespaces, and a
    second implementation is how `ralphd-derived:<hash>` would eventually get
    compared against a source hash it has nothing to do with.
    """
    ref = (ref or "").strip()
    if not ref:
        return IMAGE_TAG_NONE, None
    for kind, reader in ((IMAGE_TAG_DEFAULT, image.tag_hash),
                         (IMAGE_TAG_DERIVED, image.derived_tag_hash),
                         (IMAGE_TAG_BASE, image.base_tag_hash)):
        found = reader(ref)
        if found:
            return kind, found
    return IMAGE_TAG_UNHASHED, None


def current_source_hash(root: Path | None = None) -> tuple[Path | None, str | None]:
    """`(where the image inputs are, content hash of them)`, or `(None, None)`.

    `(None, None)` means this install has neither a checkout nor packaged image
    inputs, and it means staleness is unknowable, never "fresh": there is
    nothing to compare a tag against. For a wheel/pipx install (task 038) the
    inputs *are* there -- shipped as package data -- so they are staged into a
    throwaway context and hashed, which yields the same hash the checkout of
    that version yields; the directory reported is the package data itself,
    since the staged copy is gone by the time this returns.

    One hash per `doctor` invocation (cheap by construction, task 032: excluded
    directories are pruned, not walked).
    """
    supply = image.find_inputs(root)
    if supply.kind == image.INPUTS_CHECKOUT and supply.root is not None:
        return supply.root, image.hash_image_inputs(supply.root).hash
    if supply.kind == image.INPUTS_PACKAGED:
        with tempfile.TemporaryDirectory(prefix="ralphd-image-inputs-") as td:
            staged = image.stage_inputs(supply, Path(td))
            return supply.packaged, image.hash_image_inputs(staged).hash
    return None, None


def _comparable_image_hash(kind: str, tag_hash: str | None,
                           rec: dict | None) -> str | None:
    """The hash of an image that a ralphd *source* hash may be compared to.

    None means "not comparable" -- which is an answer, not a failure. A
    derived or base tag's hash covers ingredients that are not this source, so
    it is refused here even though it is a real content hash.

    A run's own record (task 036) answers when the reference cannot: a resume
    that had to fall back to the recorded image *id* runs a reference with no
    tag to read, while `host.json` still says which source hash produced it.
    Only for `cached`/`built`/`recorded` with no base -- `pinned`, `unhashable`
    and `default` mean nobody hashed anything.
    """
    rec = rec or {}
    if rec.get("imageBase") or rec.get("imageDockerfile"):
        return None
    if kind == IMAGE_TAG_DEFAULT:
        return tag_hash
    recorded = rec.get("imageHash")
    if (isinstance(recorded, str) and recorded.strip()
            and rec.get("imageSource") in (IMAGE_SOURCE_CACHED,
                                           IMAGE_SOURCE_BUILT,
                                           IMAGE_SOURCE_RECORDED)):
        return recorded.strip()
    return None


def image_staleness(ref: str | None, *, source_hash: str | None,
                    present: bool | None = None,
                    rec: dict | None = None) -> dict:
    """Is `ref` the image this source tree builds? (requirement H4's question.)

    Pure: every docker fact it uses is passed in (`present`, `None` when nobody
    asked the daemon -- which is never read as absence), so the verdict is
    testable without a daemon and so one implementation can answer both about
    the host's own job image and about the image a run recorded (task 036).

    Returns `{image, imageKind, imageHash, imageSource, sourceHash,
    sourceImage, present, staleness, note}` -- `staleness` one of
    IMAGE_STALENESS_VERDICTS, `note` the operator-facing sentence (worded once,
    here, so the text report and `--json` cannot disagree).
    """
    ref = (ref or "").strip()
    rec = rec or {}
    kind, tag_hash = image_tag_kind(ref)
    comparable = _comparable_image_hash(kind, tag_hash, rec)
    expected = image.image_tag(source_hash) if source_hash else None
    matches = bool(comparable and source_hash and comparable == source_hash)
    fmt = {"ref": ref, "source": source_hash,
           "expected": expected or IMAGE_NO_SOURCE_EXPECTED,
           "marker": image.SOURCE_MARKER}
    if not ref:
        verdict, note = IMAGE_STALENESS_UNKNOWABLE, IMAGE_NO_REFERENCE_NOTE
    elif present is False:
        verdict = IMAGE_STALENESS_MISSING
        note = (IMAGE_MISSING_BUILDABLE_NOTE if matches
                else IMAGE_MISSING_NOTE).format(**fmt)
    elif not source_hash:
        verdict = IMAGE_STALENESS_UNKNOWABLE
        note = IMAGE_NO_SOURCE_HASH_NOTE.format(**fmt)
    elif comparable:
        verdict = IMAGE_STALENESS_FRESH if matches else IMAGE_STALENESS_STALE
        note = (IMAGE_FRESH_NOTE if matches else IMAGE_STALE_NOTE).format(**fmt)
    else:
        verdict = IMAGE_STALENESS_UNKNOWABLE
        note = {IMAGE_TAG_DERIVED: IMAGE_DERIVED_NOTE,
                IMAGE_TAG_BASE: IMAGE_BASE_TAG_NOTE}.get(
                    kind, IMAGE_PIN_NOTE).format(**fmt)
    recorded_source = rec.get("imageSource")
    if verdict == IMAGE_STALENESS_UNKNOWABLE and recorded_source and ref:
        note += IMAGE_RECORDED_SOURCE_CLAUSE.format(source=recorded_source)
    return {"image": ref or None, "imageKind": kind, "imageHash": comparable,
            "imageSource": recorded_source, "sourceHash": source_hash,
            "sourceImage": expected, "present": present,
            "staleness": verdict, "note": note}


# ---------------------------------------------------------------- start
# job-config fields a template's job.yaml may default; explicit CLI flags
# (checked via `is not None`/falsy, since every one of these argparse
# options defaults to None/empty when omitted -- see the `start` subparser)
# always win over the template.
_TEMPLATE_SCALAR_FIELDS = {
    "iterations": 25, "max_approaches": 1, "vigilant": False,
    "reflect": False, "on_complete": "exit", "on_complete_cmd": None, "timeout": 480,
    "iteration_timeout": 45, "llm": "host",
    # v0.36 E.1: the minutes before a park's first reminder
    # (`--input-timeout`); `0` = one every 24 hours. Explicit flag > template > `<registry>/config.yaml`'s
    # `input_timeout_min` > the engine default. Written to job.yaml as
    # `input_timeout_min`, so it is always explicit there.
    "input_timeout": DEFAULT_INPUT_TIMEOUT_MIN,
    # Task 003 (#278 B.5): ON by default -- an unset flag/template key
    # resolves to the same `True` the engine's own `JobConfig.
    # route_task_selection` default would apply anyway.
    "route_task_selection": True,
    # v0.40.2: the PRD brief (worker/verify/steer prompts) is ON by default,
    # the same shape as `route_task_selection` just above; `--no-prd-brief`
    # turns it off.
    "prd_brief": True,
    # Task 006 (#60 pillar 4 cleanup): `model_strategy`/`fast_model` are
    # RETIRED (see `cmd_config`'s rejection for the config-key half, and
    # `engine/config._migrate_legacy_model_config` for the job.yaml half) --
    # neither name is a `start` flag/template scalar any more.
    "model": None, "thinking": None,
    # Task 010 (#14): None here means "nobody on the host decided" -- the
    # profile may then supply one, and if nothing does the key is omitted
    # from job.yaml so the engine's own default (`none`) applies. The default
    # lives in engine/config.DEFAULT_PRICE_STRATEGY alone.
    "price_strategy": None,
    # v0.20.2 task 010 (requirement B.2, #197): the notify hat tool's
    # endpoint. None here means "nobody on the host decided", and the key is
    # then omitted from job.yaml entirely, so the engine's own default
    # (`JobConfig.notifier_url is None`, unconfigured) applies. Being in this
    # dict is what makes a `--template`'s own `notifier_url:` key reach the
    # run's job.yaml when the flag is absent -- without an entry here a
    # template's key is read by nothing. There is deliberately no
    # `_REGISTRY_CONFIG_FIELD_KEYS` entry (no `ralphctl config set
    # notifier_url`): an endpoint is one operator's channel for one job,
    # not a fleet-wide default.
    "notifier_url": None,
    # #208: the judging hats' operator-authorized disposable-clone protocol.
    # None means "nobody on the host decided", so the key is omitted from
    # job.yaml and the prompts' own Python recipe stands. Being in this dict
    # is what makes a `--template`'s own `review_clone_protocol:` key reach
    # the run's job.yaml when the flag is absent. No
    # `_REGISTRY_CONFIG_FIELD_KEYS` entry, for the same reason
    # `notifier_url` has none: the path is a property of one product's
    # repository, not a fleet-wide default.
    "review_clone_protocol": None,
    "network": None,
    # default lives in AUTO_RESUME_DEFAULT alone (task 026) -- never a
    # second literal here
    "auto_resume": AUTO_RESUME_DEFAULT,
}

# For these `start` scalar fields, `ralphctl config set <regkey> ...` (task
# 038) supplies a registry-wide fallback that sits BETWEEN a template's
# value and the hardcoded fallback above: explicit CLI flag > template >
# `<registry>/config.yaml` > hardcoded default. `llm`'s registry key is
# named `default_llm_profile` (matches doctor's existing read of it);
# the others share their field name.
#
# The three image supply keys (`image`, `base_image`, `dockerfile`) are NOT
# here: they contradict each other, so they are settled as one unit by
# `_resolve_image_supply` below -- under the same key names, at the same three
# levels -- rather than filled in field by field.
#
# Task 043 (#52): `model` and `thinking` are here too. A named LLM profile can
# already carry `model`, but a profile answers *where do I route and with what
# credentials*, which is a routing fact rather than a registry-wide default,
# so a registry-wide value still beats the profile's. Task 006 retired
# `fast_model`/`model_strategy` at this level too (see `cmd_config`'s
# rejection below) -- neither is a registry key any more.
_REGISTRY_CONFIG_FIELD_KEYS = {"on_complete": "on_complete",
                               "llm": "default_llm_profile", "network": "network",
                               "auto_resume": "auto_resume",
                               "price_strategy": "price_strategy",
                               "model": "model",
                               "thinking": "thinking",
                               "input_timeout": "input_timeout_min"}
# Task 008 (#60 pillar 4, requirement A): the per-hat `models`/
# `model_overrides` table is the table-aware equivalent of the two maps
# above -- it cannot be one more entry in either because a table MERGES
# across levels (registry < template < explicit `--model-for` flags) where
# every field above REPLACES. See `_resolve_model_table`.


def _table_from(d: dict) -> dict:
    """Merge a dict's own `models`/`model_overrides` keys the same way
    `JobConfig.__post_init__` does: `model_overrides` wins on any key both
    name. `d` is a raw parsed YAML mapping (a template's `job.yaml`, or
    `<registry>/config.yaml`), never a JobConfig."""
    merged = dict(d.get("models") or {})
    merged.update(d.get("model_overrides") or {})
    return merged


def _tier_table_from(d: dict) -> dict:
    """Task 004: a dict's own `model_tiers` key (JobConfig's single field of
    that name -- unlike `models`/`model_overrides` there is no second name
    to merge here), shallow-copied at both the hat and tier level so the
    caller's own merge (`_merge_tier_tables`) never mutates the source
    dict it was read from."""
    raw = d.get("model_tiers") or {}
    if not isinstance(raw, dict):
        return {}
    return {hat: dict(tiers) for hat, tiers in raw.items() if isinstance(tiers, dict)}


def _merge_tier_tables(base: dict, overlay: dict) -> dict:
    """Task 004: merge two hat -> tier -> leaf tables key by key at BOTH
    levels -- `overlay` wins per (hat, tier) rung, but a rung `overlay`
    never mentions (for a hat it does mention, or a hat it never mentions
    at all) survives from `base` untouched. This is the tier-table
    equivalent of `_table_from`'s per-hat merge above, one level deeper."""
    merged = {hat: dict(tiers) for hat, tiers in base.items()}
    for hat, tiers in overlay.items():
        if not isinstance(tiers, dict):
            continue
        existing = dict(merged.get(hat) or {})
        existing.update(tiers)
        merged[hat] = existing
    return merged


def _resolve_model_tiers_table(args, cfg: dict, reg_cfg: dict) -> dict:
    """Task 004 (#68): the hat x tier `model_tiers` table (task 002's
    JobConfig field), reachable from `ralphctl start` the same shape task
    008 gave the flat per-hat `models`/`model_overrides` table
    (`_resolve_model_table` above), except every level's merge happens at
    BOTH the hat key and the tier key (`_merge_tier_tables`), never
    replace-whole at either.

    Order, weakest to strongest:

    1. `<registry>/config.yaml`'s own `model_tiers:` key.
    2. the `--template`'s `job.yaml` `model_tiers:` key.
    3. one or more explicit `--model-for-tier HAT:TIER=REF` flags on this
       command, applied last (so they win per (hat, tier) rung over both
       levels above) and in argv order (last one for a repeated rung
       wins).

    A named LLM profile has no tier table of its own yet either (same gap
    `_resolve_model_table` already documents for the flat table) -- that
    rung is presently always empty for this table too.
    """
    table = _tier_table_from(reg_cfg)
    table = _merge_tier_tables(table, _tier_table_from(cfg))
    flag_table: dict = {}
    for spec in args.model_for_tier or []:
        hat_tier, sep, ref = spec.partition("=")
        hat, csep, tier = hat_tier.partition(":")
        if not sep or not csep or not hat.strip() or not tier.strip() or not ref.strip():
            die(2, f"--model-for-tier {spec!r} must be HAT:TIER=REF, e.g. "
                    f"worker:hard=prov/model-id (known hats: {', '.join(MODEL_HATS)}; "
                    f"known tiers: {', '.join(TIERS)}; an unrecognised hat or tier "
                    "name still resolves via the anti-downgrade rule, see docs/cli.md)")
        flag_table.setdefault(hat.strip(), {})[tier.strip()] = ref.strip()
    return without_retired_hats(_merge_tier_tables(table, flag_table))


def _resolve_model_table(args, cfg: dict, reg_cfg: dict) -> dict:
    """Task 008 (#60 pillar 4, requirement A): the per-hat `models`/
    `model_overrides` table, reachable from the same three levels the
    scalar `model`/`thinking` knobs already are (`_TEMPLATE_SCALAR_FIELDS`/
    `_REGISTRY_CONFIG_FIELD_KEYS`), except a *table* has to MERGE key by
    key rather than replace-whole: setting `--model-for worker=...` must
    not blank out a `verify` entry a template or the registry already
    supplied for a different hat.

    Order, weakest to strongest:

    1. `<registry>/config.yaml`'s own `models:`/`model_overrides:` key -- a
       nested mapping, read directly off the parsed YAML like `pricing:`
       is (there is no scalar `ralphctl config set` for a table).
    2. the `--template`'s `job.yaml` `models:`/`model_overrides:` key.
    3. one or more explicit `--model-for HAT=REF` flags on this command,
       applied last (so they win per-hat over both levels above) and in
       argv order (last one for a repeated hat wins).

    A named LLM profile has no per-hat table of its own yet (only the
    single `model:` scalar, docs/llm-profiles.md) -- so that rung, which
    would sit between level 1 and the hardcoded default (absent = engine's
    own per-hat default, `model_for`), is presently always empty for this
    table rather than skipped; a future profile schema could add one at
    that exact position without another resolver.
    """
    table = _table_from(reg_cfg)
    table.update(_table_from(cfg))
    for spec in args.model_for or []:
        hat, sep, ref = spec.partition("=")
        if not sep or not hat.strip() or not ref.strip():
            die(2, f"--model-for {spec!r} must be HAT=REF, e.g. worker=prov/model-id "
                    f"(known hats: {', '.join(MODEL_HATS)}; an unrecognised name still "
                    f"resolves via the anti-downgrade rule, see docs/cli.md)")
        table[hat.strip()] = ref.strip()
    return without_retired_hats(table)


def _resolve_harness_table(args, cfg: dict, reg_cfg: dict,
                           profile_harness: str = DEFAULT_HARNESS) -> dict:
    """The per-hat agent-harness table `start` persists as job.yaml's
    `harnesses:` -- every hat in `MODEL_HATS`, each one of `HARNESSES`.

    Order, weakest to strongest (the same per-key merge `_resolve_model_table`
    does for `models:`):

    1. the LLM profile's `harness:` (every hat; `pi` for `host`/`none`);
    2. `<registry>/config.yaml`'s `harnesses:` map;
    3. the `--template`'s `job.yaml` `harnesses:` map;
    4. repeatable `--harness-for HAT=NAME`, in argv order.

    `brief` takes the router's resolved entry unless one of 2-4 names it.

    Unlike a model table, an unknown hat or harness name is an error
    (`die(2)`): a typo must not silently run a hat on the wrong harness.
    """
    table = {hat: profile_harness for hat in MODEL_HATS}
    named: set[str] = set()
    for label, layer in (("registry config.yaml", reg_cfg.get("harnesses")),
                         ("template job.yaml", cfg.get("harnesses"))):
        if layer is None:
            continue
        if not isinstance(layer, dict):
            die(2, f"{label}: harnesses: must be a mapping of hat to harness name")
        for hat, name in layer.items():
            _check_harness_entry(f"{label} harnesses:", hat, name)
            table[hat] = name
            named.add(hat)
    for spec in getattr(args, "harness_for", None) or []:
        hat, sep, name = spec.partition("=")
        if not sep or not hat.strip() or not name.strip():
            die(2, f"--harness-for {spec!r} must be HAT=NAME, e.g. worker=claude-code "
                    f"(known hats: {', '.join(MODEL_HATS)}; "
                    f"harnesses: {', '.join(HARNESSES)})")
        _check_harness_entry("--harness-for", hat.strip(), name.strip())
        table[hat.strip()] = name.strip()
        named.add(hat.strip())
    # v0.40.2: the brief hat runs where the router runs unless a layer names
    # it (the engine's own `JobConfig.harness_for` fallback, made explicit
    # here because job.yaml carries every hat).
    if "brief" not in named:
        table["brief"] = table["router"]
    return without_retired_hats(table)


def _check_harness_entry(where: str, hat, name) -> None:
    if hat not in (*MODEL_HATS, *RETIRED_HATS):
        die(2, f"{where}: unknown hat {hat!r} (known hats: {', '.join(MODEL_HATS)})")
    if name not in HARNESSES:
        die(2, f"{where}: unknown harness {name!r} for hat {hat!r} "
                f"(known harnesses: {', '.join(HARNESSES)})")


def _resolve_image_supply(args, cfg: dict, reg_cfg: dict) -> None:
    """Settle `image` / `base_image` / `dockerfile` as one unit (task 035, H3).

    Requirement H3's "most specific winning", read the only way that does not
    quietly combine two contradictory answers: the three keys are three answers
    to *one* question -- which image does this job run -- so the most specific
    **level** that answers it at all wins whole, and lower levels are not
    consulted for the other two keys. `--dockerfile ci/Dockerfile` on the
    command line therefore beats a standing `image:` pin in the registry's
    `config.yaml` instead of colliding with it; two of the three *within* one
    level is a usage error (exit 2), because there is no way to rank them.

    `RALPHD_IMAGE` is deliberately not a level: it is ambient, so rather than
    being silently dropped by a `--dockerfile` (or silently winning over one) it
    is carried into `resolve_job_image`, which refuses the combination by name
    (task 034's IMAGE_BASE_AND_PIN_NOTICE). Nobody answering anywhere leaves
    all three unset, which is "build `ralphd:<hash>` from source" (task 033).

    Mutates `args` in place; called from `_apply_template` before the
    field-by-field loop, which no longer knows about these three keys.
    """
    levels = ((IMAGE_SUPPLY_LEVEL_FLAG,
               {k: getattr(args, k, None) for k in IMAGE_SUPPLY_KEYS}),
              (IMAGE_SUPPLY_LEVEL_TEMPLATE, cfg),
              (IMAGE_SUPPLY_LEVEL_REGISTRY, reg_cfg))
    chosen: tuple[str, str] | None = None
    for where, level in levels:
        picked = [(k, str(level.get(k)).strip()) for k in IMAGE_SUPPLY_KEYS
                  if level.get(k) not in (None, "")]
        if not picked:
            continue
        if len(picked) > 1:
            die(2, IMAGE_SUPPLY_CLASH_NOTICE.format(
                where=where,
                keys=" and ".join(IMAGE_SUPPLY_FLAGS[k] for k, _ in picked)))
        chosen = picked[0]
        break
    for key in IMAGE_SUPPLY_KEYS:
        setattr(args, key, chosen[1] if chosen and chosen[0] == key else None)
    if chosen is None or chosen[0] != "image":
        # ambient RALPHD_IMAGE: the bottom of the ladder when nothing else
        # answered, and a refusal (never a silent drop) when something did.
        args.image = IMAGE_ENV


def _load_template_and_registry(template: str | None) -> tuple[Path | None, dict, dict]:
    """`(template dir, its parsed job.yaml, <registry>/config.yaml)` -- the
    two layers `start` merges under its own flags, loaded once for `start`
    (`_apply_template`) and for `llm test --hats`. Dies 3 on an unknown
    template and 2 on a job.yaml that is not a mapping."""
    tdir = None
    cfg: dict = {}
    if template:
        tdir = registry() / "templates" / template
        if not tdir.is_dir():
            die(3, f"unknown template: {template} (expected {tdir})")
        cfg_file = tdir / "job.yaml"
        if cfg_file.is_file():
            cfg = yaml.safe_load(cfg_file.read_text()) or {}
            if not isinstance(cfg, dict):
                die(2, f"template {template}: job.yaml must be a mapping")
    return tdir, cfg, _registry_config(registry())


def _input_timeout_value(value, label: str) -> int | float:
    """A non-negative number of minutes from a flag, template or registry
    value; exits 2 on anything else."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        die(2, f"{label}: {value!r} is not a number of minutes")
    if number < 0 or number != number:
        die(2, f"{label}: must be 0 or a positive number of minutes")
    return int(number) if number == int(number) else number


# Settings of things that ralphd no longer has (PRD v0.46 R10.2). A job.yaml,
# the registry's config.yaml, a template or a command line may still name them,
# and the entries of `RETIRED_HATS` wherever a hat is named: accepted, without
# effect, and listed in one warning per `start` or `resume`.
RETIRED_SETTINGS = ("dead_end", "dead_end_resolutions",
                    "dead_end_resolutions_per_task",
                    "task_absorption_max_iterations")
RETIRED_ENV = "RALPHD_TASK_ABSORPTION_MAX_ITERATIONS"
# flag spellings that take `HAT=...` or `HAT:TIER=...`
_HAT_FLAG_ARGS = ("model_for", "model_for_tier", "harness_for", "spend_cap",
                  "spend_cap_approach")
_HAT_TABLE_KEYS = ("models", "model_overrides", "model_tiers", "harnesses",
                   "thinking_overrides")


def _ignored_names(args, configs, env, prompt_dirs) -> list[str]:
    """The names of removed settings that this launch still carries, each once:
    in the parsed YAML mappings `configs`, on the command line, among the
    environment variables of the shell and the `NAME[=VALUE]` entries `env`,
    and as a `prompts/<hat>.md` override under `prompt_dirs`."""
    found: list[str] = []
    for cfg in configs:
        found += [key for key in RETIRED_SETTINGS if key in cfg]
        pause = cfg.get("operator_input_needed_pause")
        if pause is not None and not _as_bool(pause):
            found.append("operator_input_needed_pause")
        caps = cfg.get("spend_caps")
        tables = [cfg.get(key) for key in _HAT_TABLE_KEYS]
        tables += list(caps.values()) if isinstance(caps, dict) else []
        found += [hat for table in tables if isinstance(table, dict)
                  for hat in RETIRED_HATS if hat in table]
    if getattr(args, "dead_end", None) is not None:
        found.append("--dead-end")
    if getattr(args, "operator_input_needed_pause", None) is not None:
        found.append("--no-operator-input-needed-pause")
    for dest in _HAT_FLAG_ARGS:
        for spec in getattr(args, dest, None) or []:
            hat = spec.partition("=")[0].partition(":")[0].strip()
            if hat in RETIRED_HATS:
                found.append(hat)
    if RETIRED_ENV in os.environ or any(
            entry.partition("=")[0] == RETIRED_ENV for entry in env):
        found.append(RETIRED_ENV)
    found += [hat for folder in prompt_dirs for hat in RETIRED_HATS
              if (folder / "prompts" / f"{hat}.md").is_file()]
    return list(dict.fromkeys(found))


def _warn_of_ignored_settings(args, *, configs, env=(), prompt_dirs=()) -> None:
    names = _ignored_names(args, configs, env, prompt_dirs)
    if names:
        print("ralphctl: warning: ignored, as ralphd no longer has what they "
              f"name: {', '.join(names)}", file=sys.stderr)


def _apply_template(args) -> Path | None:
    """Load `<registry>/templates/<name>/` (PRD req 25) and fill in any
    `start` flag the caller left at its argparse default with the
    template's value, then any registry-wide default (`ralphctl config`,
    task 038), then the hardcoded fallback -- run unconditionally (even
    with no `--template`) since these flags now default to None in the
    argparse `start` subparser, so this is the single place that fills in
    their real defaults. Mutates `args` in place; returns the template dir
    (for `--prd`/`--skills`/`--creds` defaulting below) or None if no
    `--template` was given.
    """
    tdir, cfg, reg_cfg = _load_template_and_registry(args.template)
    # the three image supply points first, as one unit (task 035): the loop
    # below fills fields independently, which is exactly wrong for three keys
    # that contradict each other.
    _resolve_image_supply(args, cfg, reg_cfg)
    # Task 008 (#60 pillar 4, requirement A): the per-hat `models`/
    # `model_overrides` table -- a fourth thing `_TEMPLATE_SCALAR_FIELDS`'s
    # loop below cannot handle field-by-field because it MERGES across
    # levels instead of one level replacing the last. `args.model_overrides`
    # is not an argparse field; `cmd_start` reads it from here.
    args.model_overrides = _resolve_model_table(args, cfg, reg_cfg)
    # Task 004 (#68): the hat x tier `model_tiers:` table -- same reason
    # this cannot be one more `_TEMPLATE_SCALAR_FIELDS` entry as
    # `args.model_overrides` above: it merges across levels at two key
    # levels (hat AND tier) rather than one level replacing the last.
    # `args.model_tiers` is not an argparse field; `cmd_start` reads it
    # from here.
    args.model_tiers = _resolve_model_tiers_table(args, cfg, reg_cfg)
    # #321: the `spend_caps:` block merges per hat and per level across
    # registry < template < `--spend-cap`/`--spend-cap-approach`, each entry
    # keeping the layer that set it. `args.spend_caps` is not an argparse
    # field; `cmd_start` reads it from here, empty when no layer set a cap.
    try:
        args.spend_caps = spend_caps_mod.resolve(
            reg_cfg.get("spend_caps"), cfg.get("spend_caps"),
            getattr(args, "spend_cap", None),
            getattr(args, "spend_cap_approach", None))
    except spend_caps_mod.SpendCapError as e:
        die(2, str(e))
    # The `harnesses:` layers can only be merged once the LLM profile (the
    # weakest layer) is resolved in `cmd_start`; keep the template and
    # registry dicts for `_resolve_harness_table`.
    args.template_cfg = cfg
    args.registry_cfg = reg_cfg
    for key, hard_default in _TEMPLATE_SCALAR_FIELDS.items():
        if getattr(args, key) is None:
            reg_key = _REGISTRY_CONFIG_FIELD_KEYS.get(key)
            fallback = reg_cfg.get(reg_key, hard_default) if reg_key else hard_default
            setattr(args, key, cfg.get(key, fallback))
    # the one non-string scalar that can arrive from a template/registry
    # YAML as either a bool or its string spelling
    args.auto_resume = _as_bool(args.auto_resume)
    # Task 045 (#177): a template may set default `--llm-header` specs too
    # (`llm_header:` list of `Name: value`/`Name=value` strings, same shape
    # a flag argument takes). No registry-wide level here (unlike the
    # scalar fields above) -- a header is a routing/auth fact bound to one
    # job's LLM wiring, not a fleet-wide policy. Explicit `--llm-header`
    # flags are appended AFTER the template's own specs so
    # `resolve_header_specs`'s existing "a later spec for the same name
    # wins" rule gives the precedence for free: flag > template > whatever
    # the profile's own `pi.providers.<p>.headers:` already carries
    # (`merge_headers_into_pi_config`'s "flag wins, others kept" rule).
    template_headers = cfg.get("llm_header") or []
    if template_headers and not isinstance(template_headers, list):
        die(2, f"template {args.template}: llm_header must be a list of strings")
    if template_headers:
        args.llm_header = [str(h) for h in template_headers] + list(args.llm_header or [])
    if not args.skills:
        skill_names = cfg.get("skills") or []
        args.skills = [str(tdir / s) for s in skill_names] or None
    # A template's creds directory is the `creds:` name in its job.yaml,
    # default `creds/` -- so a template with no job.yaml (or one that does
    # not name a creds directory) still contributes its `creds/` when it
    # has one (#314; the same default `ralphctl doctor` reports against).
    if not args.creds and tdir is not None:
        if cfg.get("creds"):
            args.creds = str(tdir / cfg["creds"])
        elif (tdir / "creds").is_dir():
            args.creds = str(tdir / "creds")
    if args.prd is None and tdir is not None:
        prd_name = cfg.get("prd", "prd.md")
        prd_path = tdir / prd_name
        if prd_path.is_file():
            args.prd = str(prd_path)
    return tdir


def _print_rubric_status(prd_text: str, workspace_root: Path) -> None:
    """Print which materiality rubric applies to `prd_text` (task 005,
    requirement A.3): exactly one line -- `rubric: inline`, `rubric: by
    reference (<path>)` or `rubric: engine default` -- mirroring
    `findings.resolve_materiality_rubric` (the same resolver
    `LoopSupervisor._review_materiality_rubric_context` uses at review
    time, task 003), so a PRD reports the same rubric before and after the
    run starts. Warns, once per unresolved reference, using that
    resolver's own `log_events` (a referenced rubric path that does not
    resolve to a readable file, or that resolves but carries no rubric
    section of its own).

    Everything this function emits -- the rubric line as well as the
    warnings -- goes to **stderr** (task 041): `ralphctl start`'s stdout is
    a machine-readable contract (`out()`'s single JSON object under
    `--json`, parsed by every docker e2e via `json.loads(res.stdout)` /
    `_first_json_object`, and by operator scripts), and task 005 shipped
    this line on stdout, which broke that contract in 0.18.0. The line is
    still printed exactly once per invocation, so requirement A.3 holds;
    only the stream changed.
    """
    resolution = findings.resolve_materiality_rubric(prd_text, workspace_root)
    if resolution.rubric is None:
        line = "rubric: engine default"
    elif resolution.source_path is not None:
        line = f"rubric: by reference ({resolution.source_path})"
    else:
        line = "rubric: inline"
    print(line, file=sys.stderr)
    for event in resolution.log_events:
        print(f"ralphctl: warning: {event['message']}", file=sys.stderr)


def _job_billing(args, llm_profile, registry_billing: dict) -> dict | None:
    """#298: the job.yaml `billing` block. Each of payer/basis takes the
    first of: the `--billing-*` flag; the named profile's billing block (the
    registry block for `host`); the fallback. `None` for `--llm none`.
    Raises `ProfileError` where the result breaks `HARNESS_FORCED_BASIS`."""
    flag_payer = getattr(args, "billing_payer", None)
    flag_basis = getattr(args, "billing_basis", None)
    if args.llm == "none":
        if flag_payer is not None or flag_basis is not None:
            die(2, "--billing-payer/--billing-basis need --llm <profile> or host")
        return None
    if flag_payer is not None and not flag_payer.strip():
        die(2, "--billing-payer must not be blank")
    if flag_payer is not None and BILLING_LABEL_CONTROL_RE.search(flag_payer.strip()):
        die(2, "--billing-payer must not contain control characters")
    if llm_profile is not None:
        base, profile, harness = llm_profile["billing"], args.llm, llm_profile["harness"]
    else:
        # host: the registry block, already resolved with the host fallbacks
        # (HOST_BILLING_PAYER, DEFAULT_BILLING_BASIS) for any field it omits.
        base, profile, harness = registry_billing, "host", DEFAULT_HARNESS
    payer = flag_payer.strip() if flag_payer else base["payer"]
    basis = flag_basis or base["basis"]
    # E.6: decided per model -- a claude-code job whose default model the
    # profile's `anthropic_compatible` block maps bills the block's basis.
    block = (llm_profile or {}).get("anthropic_compatible") or {}
    job_model = args.model or ((llm_profile or {}).get("model"))
    endpoint = endpoint_basis(block, harness, job_model)
    if flag_basis is None:
        # `--model` may move the default on or off the endpoint's models.
        basis = endpoint or forced_basis(harness, job_model, block) or basis
    if endpoint and basis != endpoint:
        die(2, f"--billing-basis {basis!r} contradicts the model {job_model!r}, "
               f"which runs on the Anthropic-compatible endpoint and bills "
               f"{endpoint!r}")
    forced = forced_basis(harness, job_model, block)
    if forced and basis != forced:
        die(2, f"--billing-basis {basis!r} contradicts harness {harness!r}, "
               f"which always bills {forced!r}")
    if basis in HARNESS_REFUSED_BASES.get(harness, ()):
        die(2, f"--billing-basis {basis!r} contradicts harness {harness!r}, "
               f"which bills {DEFAULT_BILLING_BASIS!r} and never {basis!r}")
    return {"payer": payer, "basis": basis, "profile": profile,
            "harness": harness,
            "subscription_payer": (registry_billing.get("subscription_payer")
                                   or DEFAULT_SUBSCRIPTION_PAYER)}


def _refuse_unpriceable_spend_caps(args, llm_profile, *, caps=None) -> None:
    """#321 A.4: exit 2 for a cap on a hat whose resolved model has no price in
    the pricing chain (the operator `pricing:` map, then the `price_strategy`
    table). A `total` cap needs the whole lineup priceable and names each hat
    that is not. Runs before any run directory is created."""
    caps = args.spend_caps if caps is None else caps
    if not caps:
        return
    pricing_cfg = _registry_config(registry()).get("pricing") or None
    strategy = args.price_strategy or (
        llm_profile.get("price_strategy") if llm_profile else None)
    try:
        job = JobConfig(
            model=args.model or (llm_profile.get("model") if llm_profile else None),
            model_overrides=dict(args.model_overrides or {}),
            model_tiers=dict(args.model_tiers or {}),
            pricing=pricing_cfg or {}, price_strategy=strategy or DEFAULT_PRICE_STRATEGY)
    except (TypeError, ValueError) as e:
        die(2, f"spend caps: the merged model tables do not load: {e}")
    # An unused provider from the registry or a template is accepted and
    # inert; one from `--spend-cap`/`--spend-cap-approach` is refused.
    _refuse_unpriceable_for_job(job, caps, unused_sources=("flag",))


def _refuse_unpriceable_for_job(job, caps, *, unused_sources=None) -> None:
    """Exit 2 with the refusal for `caps` under `job`: a provider no lineup
    model is on (only from `unused_sources` when given), or a capped hat or
    provider whose model has no price."""
    refusal = spend_caps_mod.refusal(
        caps, job, resolve_pricing(job.pricing, job.price_strategy),
        unused_sources=unused_sources)
    if refusal:
        die(2, refusal)


def _budget_job_config(job: dict) -> JobConfig:
    """The run's own model tables, as `job.yaml` records them."""
    try:
        return JobConfig(
            model=job.get("model"),
            model_overrides=dict(job.get("model_overrides") or {}),
            models=dict(job.get("models") or {}),
            model_tiers=dict(job.get("model_tiers") or {}),
            pricing=job.get("pricing") or {},
            price_strategy=job.get("price_strategy") or DEFAULT_PRICE_STRATEGY)
    except (TypeError, ValueError) as e:
        die(2, f"spend caps: the run's model tables do not load: {e}")


def _budget_spend_caps(args, run_id: str) -> tuple[dict, dict, dict]:
    """`budget --spend` / `--spend-approach` (#321 D): the parsed specs
    `{level: [(hat, kind, usd)]}`, the caps `job.yaml` records now and the
    caps after the specs. Exit 2 for a malformed spec, a top-up of a cap that
    is not there, and (A.4) a cap on a hat whose model has no price. The
    unpriceable check is made against the run's own `job.yaml` (its models,
    `pricing:` map and price strategy), and only for the entries the specs
    set or top up: removing a cap is never refused."""
    specs: dict[str, list] = {}
    try:
        for level, flag, raw in (
                ("overall", "--spend", args.spend),
                ("per_approach", "--spend-approach", args.spend_approach)):
            if raw:
                specs[level] = [spend_caps_mod.parse_budget_spec(flag, r)
                                for r in raw]
        job_path = config_root(run_id) / "job.yaml"
        job = _read_job_yaml(job_path) if job_path.is_file() else {}
        before = spend_caps_mod.normalize_recorded(job.get("spend_caps"))
        cfg = None
        if any(spend_caps_mod.is_provider_key(hat)
               for items in specs.values() for hat, _kind, _u in items):
            cfg = _budget_job_config(job)
            unused = spend_caps_mod.unused_provider_spec_refusal(specs, cfg)
            if unused:
                die(2, unused)
        after = spend_caps_mod.apply_budget_specs(before, specs)
    except spend_caps_mod.SpendCapError as e:
        die(2, str(e))
    touched: dict[str, dict] = {}
    for level, items in specs.items():
        for hat, kind, _usd in items:
            if kind != spend_caps_mod.BUDGET_REMOVE and hat in after.get(level, {}):
                touched.setdefault(level, {})[hat] = after[level][hat]
    # A provider cap a spec sets or tops up is judged even when a later spec
    # removes it again; a hat or `total` entry keeps 0.39's rule above.
    for level, entries in spend_caps_mod.provider_specs_set(specs).items():
        for key, entry in entries.items():
            touched.setdefault(level, {}).setdefault(key, entry)
    if touched:
        _refuse_unpriceable_for_job(cfg or _budget_job_config(job), touched)
    return specs, before, after


def _spend_cap_lines(before: dict, after: dict) -> list[str]:
    """One report line per cap the change touched."""
    lines = []
    for level, label in (("overall", "spend cap"),
                         ("per_approach", "spend cap per approach")):
        old, new = before.get(level, {}), after.get(level, {})
        for hat in dict.fromkeys((*old, *new)):
            a = (old.get(hat) or {}).get("usd")
            b = (new.get(hat) or {}).get("usd")
            if a == b and (old.get(hat) or {}).get("source") == (
                    new.get(hat) or {}).get("source"):
                continue
            was = f"${a:g}" if a is not None else "none"
            now = f"${b:g}" if b is not None else "none"
            if spend_caps_mod.is_provider_key(hat):
                # v0.40 (#325 D): a provider cap says so, and names the layer
                # each side came from, so an override of a registry or
                # template entry is visible. A hat's line is 0.39's.
                was += _cap_source_suffix(old.get(hat))
                now += _cap_source_suffix(new.get(hat))
                lines.append(f"{label} {hat} (provider): {was} -> {now}")
                continue
            lines.append(f"{label} {hat}: {was} -> {now}")
    return lines


def _cap_source_suffix(entry) -> str:
    source = entry.get("source") if isinstance(entry, dict) else None
    return f" ({source})" if source else ""


def _launches(run_id: str):
    """The run callbacks' side of a `start` or `resume` of `run_id`: nothing for
    a run without a registration (`callbacks_register.Launches`)."""
    from . import callbacks_register

    return callbacks_register.Launches(
        callbacks_store.Store(), callbacks_store.Run.at(registry(), run_id),
        lambda message: print(f"ralphctl: {message}", file=sys.stderr))


def _take_launch_lock(run_id: str, *, wait: bool = True) -> LaunchLock:
    """The run's launch lock (H.2), taken before the callbacks' one."""
    try:
        return take_launch_lock(config_root(run_id), wait=wait)
    except LaunchLockHeld:
        die(5, f"another launch of run {run_id} holds its launch lock -- try "
               "again when that ends")


def _say_callbacks_down(state) -> None:
    """A process that cannot be started is told and changes no exit code."""
    if state is not None:
        _say_down(state)


def cmd_start(args):
    with contextlib.ExitStack() as held:  # the launch lock, however it ends
        _start(args, held)


def _start(args, held: contextlib.ExitStack):
    tdir = _apply_template(args)
    # Task 006 (#60 pillar 4 cleanup): `--fast-model`/`--model-strategy` are
    # retired -- refuse explicitly, naming the replacement, rather than
    # silently dropping the flag's value (a no-op) or letting it land
    # unexplained. `_apply_template` never fills these from a template/
    # registry value any more (dropped from `_TEMPLATE_SCALAR_FIELDS`/
    # `_REGISTRY_CONFIG_FIELD_KEYS`), so only an explicit CLI flag reaches
    # this check.
    if args.fast_model is not None or args.model_strategy is not None:
        flag = "--fast-model" if args.fast_model is not None else "--model-strategy"
        die(2, f"{flag} is removed (task 006): per-hat models are now a "
                "job.yaml `models:` (or `model_overrides:`) table, e.g.\n"
                "  models:\n    worker: prov/fast-model\n    verify: prov/fast-model\n"
                "naming any of: planning, worker, verify, review, reflect, router "
                "-- an unnamed hat falls back to `model`.")
    if args.prd is None:
        die(2, "--prd is required (or use --template with a prd.md skeleton)")
    # refused here, before anything is created
    docker_reap = _start_docker_reap(getattr(args, "docker_reap", None))
    # Run callbacks (PRD C.1): refused here, before anything is created.
    on_event = getattr(args, "on_event", None) or []
    for command in on_event:
        from . import callbacks_register
        problem = callbacks_register.command_problem(command)
        if problem:
            die(2, f"--on-event: {problem}")
    # Named LLM profile (docs/llm-profiles.md): resolved once, here (before any
    # run directory exists, so the spend-cap refusal below can name each hat's
    # model and still leave nothing behind), before
    # anything else touches it -- job.yaml's `model` default and
    # the later env/mounts/pi wiring both read from this single resolution
    # so a `${cmd:...}` reference is never shelled out twice.
    llm_profile = None
    # Task 010 (#14, D.1): populated by `resolve_profile` with every header
    # NAME (top-level `headers:` shorthand or a provider's own `headers:`
    # entry) whose value came from a `${env:}`/`${file:}`/`${cmd:}`
    # reference, over the profile's OWN headers -- kept apart from the
    # flag's own `header_ref_names` below until the wiring-only merge a
    # little further down, so the functional `merge_headers_into_pi_config`
    # call keeps using the flag-only map it always has (never fanning a
    # merged, provider-agnostic header value out across every provider).
    profile_header_ref_names: set[str] = set()
    if args.llm not in ("host", "none"):
        try:
            llm_profile = llm_profiles.resolve_profile(
                args.llm, registry(), header_ref_names=profile_header_ref_names)
        except llm_profiles.ProfileError as e:
            die(2, str(e))

    _refuse_unpriceable_spend_caps(args, llm_profile)
    run_id = args.run_id or gen_run_id()
    rdir = run_root(run_id)
    if rdir.exists() and any(rdir.iterdir()):
        die(2, f"run {run_id} already exists")
    cdir = config_root(run_id)
    # H.2: a deleted run of this id may have left its launch record; a start
    # that fails from here on must not leave it as this run's. With a run
    # directory it can be the record of a start under way.
    if not rdir.exists():
        _drop_launch_record(cdir)
        _drop_operator_stop(run_id)
    # Then the callbacks a deleted run of this id left: a start they refuse
    # builds no image. While the id has no directory, nothing can be registered
    # for the new run.
    _forget_previous_callbacks(run_id)
    # A.4: a docker socket that cannot be had is refused before the image is
    # resolved, and so before anything of the new run is made
    if args.allow_docker:
        _validated_docker_sock("flag")
    # Requirement H1/H4 (#20): resolve -- and, on a cache miss, BUILD -- the
    # job image *before* any run state exists, so a failed build aborts here
    # instead of leaving a half-registered run dir behind. An explicit
    # selection (flag/env/template/registry) pins and skips both steps; a base
    # or a `--dockerfile` recipe (task 035) is layered into a derived image.
    resolved_image = resolve_job_image(args.image, base=args.base_image,
                                       dockerfile=args.dockerfile)
    args.image = resolved_image["image"]
    # A.4: what docker access may do with this image, decided before anything
    # of the new run is made
    proxied = bool(args.allow_docker) and _check_proxy_image(
        run_id, args.image, label_prefix(), docker_reap)
    _drop_deleted_runs_records(run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    _ensure_run_dir_agent_owned(rdir)
    cdir.mkdir(parents=True, exist_ok=True)
    os.chmod(cdir, 0o700)
    # Task 012 (requirement I, second live docker-tier finding): `cdir` is
    # bind-mounted read-ONLY at `/config` -- unlike `rdir`, no in-container
    # root step ever re-chowns it (it can't: the mount is `:ro`), so a
    # root-launcher `start` (heavy.yml's docker-tier job, since this same
    # task) leaves it root-owned 0700 forever, EACCES-ing the agent uid on
    # every path under it -- job.yaml, prd.md, auto-resume.json, the lot --
    # not just `record` (which is deliberately agent-unreadable on ANY
    # launcher uid, its own separate nested mount, untouched by this call).
    # Confirmed live the same way `rdir`'s own fix above was: a root-owned
    # `/config` 0700 makes `docker exec --user 1000:1000 ... cat
    # /config/job.yaml` EACCES with nothing written to either stream (the
    # directory itself refuses `x` to `other`, so `find`/`cat` never even
    # reach a file to fail ON), which is exactly the empty-stdout/stderr,
    # exit-1 shape `test_control_plane_auth_docker.py`'s script_c hit.
    _ensure_run_dir_agent_owned(cdir)
    launch_lock = held.enter_context(_take_launch_lock(run_id))
    # Another launch of the id may have held the lock until now: what it left,
    # or a removal it is in the middle of, is not this start's.
    if not launch_lock.held or not rdir.is_dir() or any(rdir.iterdir()):
        die(2, f"run {run_id} already exists: another launch of it came first")
    _drop_launch_record(cdir)
    # What names the run's containers is on disk before anything else is: a
    # start that ends early leaves no run whose prefix is not known. The prefix
    # first: a `docker_reap` record without it reads as a lost prefix.
    prefix = label_prefix()
    write_run_namespace(cdir, prefix, None)
    write_docker_reap(cdir, docker_reap, "start")

    prd = sys.stdin.read() if args.prd == "-" else Path(args.prd).read_text()
    (cdir / "prd.md").write_text(prd)

    # Task 003 (requirement A, #201): `.api-token`/`.control-token` are
    # HOST-ONLY from here on -- `control_creds_dir` is never bind-mounted
    # into any container this run starts (unlike `rdir`, the pre-task-003
    # location, mounted whole at `/run/ralphd`), so a fully dropped agent
    # child has no container-namespace path to either value at all. The
    # in-container copy that authenticates the engine's own API is the
    # `-e RALPHD_API_TOKEN=`/`-e RALPHD_CONTROL_TOKEN=` env vars below,
    # already stripped from every spawned iteration's own environment
    # (`engine.config.CONTROL_PLANE_ENV_VARS`, `engine.runner.PiRunner.run`).
    ccdir = control_creds_dir(run_id)
    ccdir.mkdir(parents=True, exist_ok=True)
    os.chmod(ccdir, 0o700)

    token = None
    if args.api_token:
        token = secrets.token_urlsafe(24) if args.api_token == "auto" else args.api_token
        tf = ccdir / ".api-token"
        tf.write_text(token)
        os.chmod(tf, 0o600)

    # Task 004 (#62 candidate 1, requirement A): the mutating-only gate's
    # secret. Provisioned unconditionally -- NOT gated on `--api-token` --
    # so a real run closes `/abort`, `/pause`, `/resume`, `/retry`,
    # `/shutdown`, `PATCH /config/budget` and every `PUT`/`DELETE` under
    # `/config` to an iteration by default, whether or not the operator
    # ever opted into `--api-token`. `.control-token` lives beside
    # `.api-token` in `control_creds_dir` for the same reason `.api-token`
    # does now (task 003, requirement A: neither is ever written into a
    # directory this module bind-mounts into a container).
    control_token = secrets.token_urlsafe(24)
    ctf = ccdir / ".control-token"
    ctf.write_text(control_token)
    os.chmod(ctf, 0o600)

    # #298: the registry `billing:` block (for `--llm host` and the
    # subscription label), validated once for every --llm value.
    try:
        registry_billing = llm_profiles.resolve_billing(
            _registry_config(registry()).get("billing"),
            label="registry config.yaml", harness=DEFAULT_HARNESS,
            default_payer=HOST_BILLING_PAYER,
            extra_keys=("subscription_payer",))
        job_billing = _job_billing(args, llm_profile, registry_billing)
    except llm_profiles.ProfileError as e:
        die(2, str(e))

    # The per-hat harness table, now that the profile's `harness:` is known.
    harness_table = _resolve_harness_table(
        args, getattr(args, "template_cfg", None) or {},
        getattr(args, "registry_cfg", None) or {},
        llm_profile["harness"] if llm_profile else DEFAULT_HARNESS)

    # `--llm-header` (#177): parsed + resolved once, here, alongside the
    # profile above and for the same reason -- a `${cmd:...}` header value
    # shells out on the host exactly once, before the container starts, and
    # a malformed spec or unresolvable reference dies here rather than
    # after `docker run`.
    header_overrides: dict[str, str] = {}
    header_ref_names: set[str] = set()
    if args.llm_header:
        try:
            header_overrides = llm_profiles.resolve_header_specs(
                args.llm_header, ref_names=header_ref_names)
        except llm_profiles.HeaderError as e:
            die(2, str(e))
    # Task 010 (#14, D.1): the WIRING record's own header map -- flag/
    # template headers (`header_overrides`, unchanged) with any
    # profile-provided header folded in UNDERNEATH them (the existing
    # flag-wins-a-same-name precedence, unchanged) so a profile's own
    # header is visible on `status`/the hub/the redacted `job.yaml` with no
    # flag supplied at all. Deliberately a SEPARATE map from
    # `header_overrides` itself: `merge_headers_into_pi_config` below still
    # merges only the flag's own headers into the container's `pi/
    # models.json` (each provider's own resolved headers, already correct
    # per requirement D.4's per-provider override rule, must never be
    # overwritten by a single flattened cross-provider view) -- this pair
    # is for DISPLAY/persistence only.
    wiring_headers = header_overrides
    wiring_header_ref_names = header_ref_names
    if llm_profile is not None:
        profile_headers = llm_profiles.profile_effective_headers(llm_profile["pi"])
        if profile_headers:
            wiring_header_ref_names = (
                (profile_header_ref_names - set(header_overrides)) | header_ref_names)
            wiring_headers = {**profile_headers, **header_overrides}
    # Task 047 (#177): the DISPLAY copy of the flag's own resolved headers
    # -- every ref-derived value already replaced by `llm_profiles.MASK`,
    # every literal value left visible -- written into job.yaml itself so
    # `ralphctl docs <run> job.yaml` (redacted mechanically on top of this)
    # shows header names+values without a second, functional-secret file
    # ever needing to be read for display. The REAL values (used to build
    # the container's own `pi/models.json`) live only in `<cdir>/
    # llm-wiring.json`, 0600, never here.
    llm_headers_display = ({name: (llm_profiles.MASK if name in wiring_header_ref_names else value)
                            for name, value in wiring_headers.items()}
                           if wiring_headers else None)

    job = {
        "run_id": run_id,
        "iterations": args.iterations,
        "max_approaches": args.max_approaches,
        "vigilant": args.vigilant,
        "on_complete": args.on_complete,
        "on_complete_cmd": args.on_complete_cmd,
        "reflect": args.reflect,
        # Task 017 (D.3, #117 side finding): forwarded exactly like
        # `vigilant`/`reflect` above -- omitted from job.yaml entirely when
        # the flag is absent (the `if v is not None` filter a few lines
        # below this dict), so the engine's own `JobConfig` default (False)
        # applies unconditionally-off, same as the two flags it sits beside.
        "peer_plan_review": args.peer_plan_review,
        "peer_verdict_gate": args.peer_verdict_gate,
        # Task 022 (PRD requirement K.2, #169): forwarded exactly like the
        # two peer gates above -- omitted from job.yaml entirely when the
        # flag is absent, so the engine's own `JobConfig.mid_plan_review`
        # default (False) applies.
        "mid_plan_review": args.mid_plan_review,
        # PRD v0.43 A.8: forwarded like `mid_plan_review` -- omitted from
        # job.yaml when the flag is absent, so the engine's own
        # `JobConfig.confirm_last_cure_pass` default (False) applies.
        "confirm_last_cure_pass": args.confirm_last_cure_pass,
        # PRD v0.43 A.3: forwarded like `on_complete_cmd` -- omitted from
        # job.yaml when the flag is absent, so the engine's own
        # `JobConfig.pre_review_gate_cmd` default (unset) applies.
        "pre_review_gate_cmd": args.pre_review_gate,
        # v0.36 E.1: resolved by the same loop (flag > template > registry
        # `input_timeout_min` > 60); job.yaml always carries it.
        "input_timeout_min": _input_timeout_value(args.input_timeout,
                                                  "--input-timeout"),
        # Task 003 (#278 B.5): resolved by the same `_TEMPLATE_SCALAR_FIELDS`
        # loop (explicit `--no-route-tasks` > template's own key > hard
        # default `True`), so this is never `None` by the time it reaches
        # this dict either -- job.yaml always carries an explicit value, and
        # `resume` (which never rewrites this key) replays it unchanged.
        "route_task_selection": args.route_task_selection,
        # v0.40.2: resolved by the same loop (explicit `--no-prd-brief` >
        # template key > hard default `True`), always explicit in job.yaml.
        "prd_brief": args.prd_brief,
        "model": args.model or (llm_profile.get("model") if llm_profile else None),
        # Task 047 (#177): the display-redacted `--llm-header` map, right
        # beside `model` -- so `ralphctl docs`'s redacted `job.yaml` view
        # (and any operator hand-reading the file) sees this run's own
        # request headers under the model it names, without touching the
        # separate 0600 `llm-wiring.json` that holds the functional
        # (unmasked) values `resume` replays. Omitted entirely (never
        # `llm_headers: {}`/`null`) when no `--llm-header`/template
        # `llm_header:` default applied, exactly like `models`/`model_tiers`
        # above.
        "llm_headers": llm_headers_display,
        # Task 006 (#60 pillar 4 cleanup): `fast_model`/`model_strategy` are
        # retired job.yaml keys -- a named LLM profile may still declare its
        # own `fast_model` (docs/llm-profiles.md's schema, unchanged), but
        # `start` no longer forwards it into job.yaml; per-hat overrides live
        # in the `models:`/`model_overrides:` job.yaml table, reachable from
        # `start` via the repeatable `--model-for HAT=REF` flag (task 008,
        # see `_resolve_model_table` below) as well as by hand-editing
        # job.yaml directly.
        # Task 008: the resolved per-hat table (explicit `--model-for`
        # flags merged over the template's and the registry's own
        # `models:`/`model_overrides:` key, see `_resolve_model_table`) --
        # omitted entirely when empty so an unconfigured run's job.yaml
        # carries no table at all, exactly like `model`/`thinking` above.
        "models": args.model_overrides or None,
        # Task 004 (#68): the resolved hat x tier table (explicit
        # `--model-for-tier` flags merged over the template's and the
        # registry's own `model_tiers:` key, see
        # `_resolve_model_tiers_table`) -- omitted entirely when empty,
        # exactly like `models` above.
        "model_tiers": args.model_tiers or None,
        # Every hat's resolved agent harness (`_resolve_harness_table`);
        # `resume` replays it unchanged, an absent key means all `pi`.
        "harnesses": harness_table,
        "thinking": args.thinking,
        "iteration_timeout_s": args.iteration_timeout * 60,
        "job_timeout_s": args.timeout * 60,
        # omitted when the flag is absent (the `if v is not None` filter
        # below), so the engine's JobConfig default applies -- the default
        # lives in engine/config.py alone, never duplicated here.
        "infra_outage_budget_s": args.infra_outage_budget,
        # Task 052 (#10): the host-side pricing map (`pricing:` in
        # `<registry>/config.yaml`) is inlined here, at start, so the engine
        # inside the container sees it and a `ralphctl resume` keeps using the
        # exact rates the run started with. Absent key -> no map -> an
        # unpriced iteration stays *unknown* (never a made-up $0).
        "pricing": _registry_config(registry()).get("pricing") or None,
        # Task 010 (#14): which built-in rate table may derive a cost for an
        # unpriced route. Explicit flag > template > registry config.yaml >
        # the profile's own `price_strategy:` (a gateway profile knows what
        # bills it) > omitted, i.e. the engine default `none`. Persisted here
        # so `ralphctl resume` (which re-runs this same job.yaml) keeps the
        # strategy the run started with.
        "price_strategy": args.price_strategy or (
            llm_profile.get("price_strategy") if llm_profile else None),
        # #298: who pays for the run's tokens (`_job_billing`); omitted for
        # `--llm none`, so a run without it keeps the legacy layout.
        "billing": job_billing,
        # Task 010 (requirement B.2, #197): by the time cmd_start reads it,
        # `args.notifier_url` is already the layered answer (explicit flag >
        # `--template`'s own `notifier_url:` key > None) -- see
        # `_TEMPLATE_SCALAR_FIELDS` above, which is the ONLY thing that makes
        # a template's key reach this dict. None omits the key from job.yaml
        # entirely, exactly like `model`/`thinking` above, so an unset run
        # stays unconfigured. See the `--notifier-url` argparse entry below
        # for the full precedence statement (flag/template/job.yaml key <
        # RALPHD_NOTIFIER_URL).
        "notifier_url": args.notifier_url,
        # #208: same layering as `notifier_url` above (explicit flag >
        # `--template`'s own `review_clone_protocol:` key > None), and None
        # omits the key so the judging prompts' Python recipe stays the
        # protocol for every run that does not declare one.
        "review_clone_protocol": args.review_clone_protocol,
        # Task 035 (#20 H3): the *recipe* this run's image was derived from,
        # persisted so `ralphctl resume` can rebuild a `base_image` one and
        # knows of a `dockerfile` one, which it refuses to rebuild (see
        # `_resume_job_image` and `_image_refusal`). Only the ingredients an
        # operator supplied are recorded -- the resolved tag itself is run
        # state, not job config, and lives in host.json.
        "base_image": args.base_image,
        "dockerfile": resolved_image["imageDockerfile"],
        # #321: the resolved caps with each entry's source. Absent (None is
        # filtered below) for a run with no caps, so such a job.yaml is
        # byte-identical to 0.38's.
        "spend_caps": args.spend_caps or None,
    }
    (cdir / "job.yaml").write_text(
        "".join(f"{k}: {json.dumps(v)}\n" for k, v in job.items() if v is not None))

    port = args.port or free_port()
    env_args: list[str] = []
    mounts = [
        "-v", f"{rdir}:/run/ralphd",
        "-v", f"{cdir}:/config:ro",
    ]
    # Task 020 (E.4): the per-run MAC-key host directory, mode 0700, bound
    # at the fixed container path `petitions.DEFAULT_RUN_SECRETS_DIR` --
    # see `_bind_run_secrets_mount`'s docstring above.
    _bind_run_secrets_mount(run_id, mounts)
    # Task 004 (requirement B, #202): the ancestor-protected host directory
    # the AUTHORITATIVE tasks.json lives in from this task on -- see
    # `_bind_task_record_mount`'s docstring above for why it cannot be a
    # subdirectory of the run dir.
    _bind_task_record_mount(run_id, mounts)
    ws: Path | None = None          # single-unnamed workspace (legacy path)
    ws_named: dict[str, Path] = {}  # name -> host path (multi-workspace)
    ws_specs = _workspace_layout(args.workspace or [])
    if len(ws_specs) == 1 and ws_specs[0][0] is None:
        ws = ws_specs[0][1]
        mounts += ["-v", f"{ws}:/workspace"]
    else:
        for name, path in ws_specs:
            mounts += ["-v", f"{path}:/workspace/{name}"]
            ws_named[name] = path
        if ws_named:
            env_args += ["-e", f"RALPHD_WORKSPACES={','.join(ws_named)}"]
    # Task 005 (A.3): which rubric this run's PRD resolves to, printed
    # exactly once -- resolved against the workspace that will actually be
    # mounted at /workspace (the single unnamed one, else the first named
    # one, else the CLI's own cwd when no --workspace was given at all, so
    # a rubric-by-reference PRD with no workspace still gets an honest
    # warning instead of a silent skip).
    _print_rubric_status(prd, ws if ws is not None else
                          (next(iter(ws_named.values())) if ws_named else Path.cwd()))

    # The run label reaps the whole run; the role label distinguishes THIS
    # container from siblings the job starts, so cleanup guidance handed to
    # the agent can exclude it (task 034, #7).
    docker_args: list[str] = []
    _job_identity_args(run_id, prefix, docker_args, env_args)
    port_args = _network_args(args.network, args.api_bind, port,
                              docker_args, env_args)
    if args.allow_docker:
        _d, _e = _docker_access_args(rdir, run_id, ws, ws_named, source="flag",
                                     proxy=proxied, docker_reap=docker_reap)
        docker_args += _d
        env_args += _e
    for sdir in args.skills or []:
        _copy_skills(sdir, cdir)

    if args.creds:
        _copy_creds(Path(args.creds), cdir)

    # LLM wiring
    if args.llm == "host":
        pi_dir = Path.home() / ".pi" / "agent"
        dest = cdir / "pi"
        dest.mkdir(exist_ok=True)
        for name in HOST_PI_FILES:
            f = pi_dir / name
            if f.exists():
                shutil.copy2(f, dest / name)
        _resolve_pi_apikeys(dest / "models.json")
        if header_overrides:
            models_json_path = dest / "models.json"
            doc = _read_json(models_json_path)
            if doc:
                llm_profiles.merge_headers_into_pi_config(doc, header_overrides)
                models_json_path.write_text(json.dumps(doc, indent=1))
                os.chmod(models_json_path, 0o600)
        host_env = {}
        for var in HOST_LLM_ENV:
            if os.environ.get(var):
                env_args += ["-e", f"{var}={os.environ[var]}"]
                host_env[var] = os.environ[var]
        aws = Path.home() / ".aws"
        host_mounts = []
        if aws.is_dir():
            mounts += ["-v", f"{aws}:/home/agent/.aws:ro"]
            host_mounts.append(f"{aws}:/home/agent/.aws:ro")
        _write_llm_wiring(cdir, "host", host_env, host_mounts, header_overrides,
                          header_ref_names)
    elif args.llm != "none":
        assert llm_profile is not None  # resolved (or died) above
        for k, v in llm_profile["env"].items():
            env_args += ["-e", f"{k}={v}"]
        for m in llm_profile["mounts"]:
            mounts += ["-v", m]
        if llm_profile["pi"]:
            dest = cdir / "pi"
            dest.mkdir(exist_ok=True)
            pi_doc = llm_profiles.merge_headers_into_pi_config(
                llm_profile["pi"], header_overrides)
            (dest / "models.json").write_text(json.dumps(pi_doc, indent=1))
            os.chmod(dest / "models.json", 0o600)
        _write_llm_wiring(cdir, args.llm, llm_profile["env"], llm_profile["mounts"],
                          wiring_headers, wiring_header_ref_names,
                          llm_profile["builtin_providers"],
                          llm_profile.get("provider_decls"),
                          llm_profile.get("model_settings"),
                          llm_profile.get("anthropic_compatible"))
    else:
        _write_llm_wiring(cdir, "none", {}, [])
    # Resolved `name=value` pairs from --forward-env/--llm-env/--env, in
    # the exact order applied below -- persisted so `resume` can reproduce
    # them byte-for-byte later regardless of the resuming shell's own
    # environment (task 001, same defect class as the --llm wiring above).
    extra_env: list[str] = []
    for pattern in args.forward_env or []:
        if pattern.endswith("*"):
            names = [k for k in os.environ if k.startswith(pattern[:-1])]
        else:
            names = [pattern] if os.environ.get(pattern) else []
            if not names:
                print(f"ralphctl: warning: --forward-env {pattern} not set on host",
                      file=sys.stderr)
        for name in names:
            extra_env.append(f"{name}={os.environ[name]}")
    extra_env += [*(args.llm_env or []), *(args.env or [])]
    extra_env = _without_reserved_env(extra_env)
    for entry in extra_env:
        env_args += ["-e", entry]
    _write_extra_env_wiring(cdir, extra_env)
    _warn_of_ignored_settings(
        args, configs=(args.registry_cfg, args.template_cfg),
        env=[*extra_env, *(llm_profile["env"] if llm_profile else ())],
        prompt_dirs=[d for d in (tdir, cdir) if d is not None])
    # Host-side setting: the engine never resumes itself, so this is only
    # ever read back by `ralphctl` (task 027's `doctor --fix`); it is
    # deliberately not passed into the container.
    _write_auto_resume_setting(cdir, args.auto_resume)
    # Issue #297: docker access is a property of the run, recorded on/off so
    # every later container (bare resume, auto-resume) re-applies it.
    _write_docker_access_setting(cdir, bool(args.allow_docker), "start")
    # H.2: what this launch puts on the host, resolved now, before the job can
    # run: a resume takes it from here.
    launch = _launch_record(
        run_id, workspace=ws, workspaces=ws_named,
        image={**resolved_image, "imageId": None}, network=args.network,
        mount_sources=_resolved_mount_sources(_read_llm_wiring(cdir)["mounts"]))
    if token:
        env_args += ["-e", f"RALPHD_API_TOKEN={token}"]
    env_args += ["-e", f"RALPHD_CONTROL_TOKEN={control_token}"]

    cmd = [DOCKER, "run", "-d", "--name", job_container_name(run_id),
           "--init", "--ulimit", "core=0", *port_args,
           *docker_args, *mounts, *env_args, args.image]
    _warn_of_reachable_records(run_id, [str(path) for _, path in ws_specs],
                               _read_llm_wiring(cdir)["mounts"])
    record_offset = callbacks_reader.record_size(rdir)
    launches = _launches(run_id)
    callbacks: list[str] = []
    created: list[str] = []  # the id of this launch's container
    with launches:
        try:
            _replace_proxy_socket_dir(run_id, proxied)
            try:
                write_launch_record(cdir, run_id, launch)
            except (LaunchRecordError, OSError) as exc:
                die(2, f"the launch record cannot be written: {exc}")
            if on_event:
                # On disk before the container exists (PRD C.2), so that no
                # event of a run that ends at once is missed.
                try:
                    callbacks = launches.register(on_event, os.environ,
                                                  record_offset)
                except (OSError, callbacks_store.StoreError) as exc:
                    die(1, "the callback cannot be stored: "
                           f"{getattr(exc, 'strerror', None) or exc}")
            res, port, cid = _run_job_container(
                cmd, port, args.api_bind, bool(args.port), created.append)
            if res.returncode != 0:
                die(1, f"docker run failed: {res.stderr.strip()}")
            container = res.stdout.strip()
            write_run_namespace(cdir, prefix, cid)
            recorded = _record_endpoint(cdir, run_id, cid, args.api_bind, port)
            launches.container(container)
            launches.release()
            meta = {"runId": run_id, "container": container, "port": port,
                    "apiUrl": f"http://{args.api_bind}:{port}",
                    "image": args.image,
                    **_image_record_fields(resolved_image, container),
                    "startedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                               time.gmtime())}
            if args.network:
                meta["network"] = args.network
            if ws is not None:
                # host path only -- never mounted into the container -- so
                # `resume` can remount the same workspace over a fresh
                # container later.
                meta["workspace"] = str(ws)
            elif ws_named:
                meta["workspaces"] = {n: str(p) for n, p in ws_named.items()}
            launch["image"]["imageId"] = meta.get("imageId")
            _write_observed_launch_record(
                cdir, run_id, launch,
                "the image id was not added to the launch record")
            # not part of what the command prints
            write_in_run_dir(rdir, "host.json",
                             json.dumps({**meta, "recordOffset": record_offset}, indent=2))
        except BaseException:
            # H.2: a start that fails, however it does, leaves no launch
            # record. First, so that nothing below can keep it.
            _drop_launch_record(cdir)
            if _removed_failed_container(run_id, created):
                left = remove_proxy_socket_dir(run_id)
                if left:
                    print(f"ralphctl: warning: {left}", file=sys.stderr)
                for made in (rdir, ccdir):
                    shutil.rmtree(made, ignore_errors=True)
                _remove_locked_config_dir(cdir, launch_lock)
                if callbacks:
                    launches.remove()
                launches.release()
                if on_event:
                    _forget_callbacks(run_id)  # again, if that failed
            raise
    _say_callbacks_down(launches.ensure_process())
    launch_lock.release()  # before the run is followed
    out(args, {**meta, "authenticated": bool(token),
               **({"callbacks": callbacks} if callbacks else {})},
        f"{run_id}\n  container: {container[:12]}\n  api: {meta['apiUrl']}")
    if not args.detach:
        if not recorded:
            _cannot_follow(run_id)
        # fatal=False: if the container/API dies right at job completion
        # (on_complete=exit tears the server down immediately after emitting
        # the final event), a request racing that shutdown can see the
        # stream cut off before the terminal event is fully delivered. Don't
        # let that crash or hang the CLI — fall through to the status.json
        # fallback below instead of a hard failure.
        _follow_to_the_end(args, run_id)
        sys.exit(_no_detach_exit_code(run_id, rdir, container))


def _resolved_mount_sources(mounts: list[str]) -> dict[str, str]:
    """Each LLM wiring mount's host source to the path it resolves to now; a
    volume's name stays as it is."""
    sources = filter(None, map(mount_host_source, mounts))
    return {source: os.path.realpath(source) if mount_source_is_path(source)
            else source for source in sources}


def _path_problem(run_id: str, sources: list[tuple[str, str]],
                  also_mounted: list[Path] | None = None) -> str | None:
    """H.4: why a host path that a relaunch mounts may not be mounted: a symlink
    below the state directory (which may be one itself) on the way to the run
    directory, the config directory or its mounted subdirectories, or a source
    of `sources`, (path, recorded resolved path) pairs, that is missing or
    resolves elsewhere. A missing directory is none: `resume` creates it.
    `also_mounted`: further directories of ralphd's own that are mounted."""
    state = registry()
    for mounted in (run_root(run_id), run_secrets_dir(run_id),
                    task_record_dir(run_id), *(also_mounted or ())):
        for path in (mounted, *mounted.parents):
            if path == state:
                break
            if path.is_symlink():
                return (f"{path} is a symlink; below the state directory {state} "
                        "there may be none on the way to what is mounted")
    for source, recorded in sources:
        if not os.path.exists(source):
            return f"the mount source {source} does not exist"
        if os.path.realpath(source) != recorded:
            return (f"the mount source {source} resolves to "
                    f"{os.path.realpath(source)}, not to the recorded {recorded}")
    return None


def _warn_of_reachable_records(run_id: str, workspaces: list[str],
                               wiring_mounts: list[str]) -> None:
    """H.4: a writable mount that reaches ralphd's records is told, in one line,
    not refused."""
    state = Path(os.path.realpath(registry()))
    config = Path(os.path.realpath(config_root(run_id)))
    writable = [*workspaces]
    for spec in wiring_mounts:
        source = mount_host_source(spec)
        options = spec.split(":")[2:3]
        if (source and mount_source_is_path(source)
                and not (options and "ro" in options[0].split(","))):
            writable.append(source)
    for source in writable:
        path = Path(os.path.realpath(source))
        if (state.is_relative_to(path) or config.is_relative_to(path)
                or path.is_relative_to(config)):
            print(f"ralphctl: warning: the job can change ralphd's own records: "
                  f"its writable mount {source} reaches the state directory {state}",
                  file=sys.stderr)
            return


def _replace_proxy_socket_dir(run_id: str, proxied: bool) -> None:
    """A.3: the socket directory of a launch, before its container. One that is
    there was left under the id by an earlier launch or run, so a `start` that
    cannot remove it ends, whether it needs one or not, and so does a `resume`
    that needs one."""
    left = remove_proxy_socket_dir(run_id)
    if left:
        die(1, f"{left}. An earlier launch left it: remove it by hand and try "
               "again; no container was started")
    if not proxied:
        return
    path = proxy_socket_dir(run_id)
    try:
        path.mkdir(parents=True)
    except OSError as exc:
        die(1, f"the docker proxy's socket directory {path} cannot be made: "
               f"{exc.strerror or exc}")
    _ensure_run_dir_agent_owned(path)


def _removed_failed_container(run_id: str, created: list[str]) -> bool:
    """Remove, by the id docker gave it, the container of a `start` that
    failed. False, and said, when it may still be there: it holds the run's
    directories, so they stay."""
    for cid in created:
        try:
            res = sh([DOCKER, "rm", "-f", cid])
        except OSError as exc:
            problem = str(exc)
        else:
            if res.returncode == 0 or _is_missing_container_answer(res.stderr, cid):
                continue
            problem = res.stderr.strip()
        print(f"ralphctl: warning: the container of the failed start, "
              f"{cid[:12]}, could not be removed: {problem}\n"
              f"  remove both by hand: docker rm -f {cid[:12]}; "
              f"ralphctl rm {run_id} --force",
              file=sys.stderr)
        return False
    return True


def _remove_locked_config_dir(cdir: Path, launch_lock: LaunchLock) -> None:
    """Remove the config directory of a `start` that failed, and give up the
    launch lock in it. The directory leaves its name in one step: a `resume`
    then either waits for the lock or finds no directory, and never puts a lock
    file of its own into one that is being emptied."""
    going = cdir.with_name(f".{cdir.name}.{secrets.token_hex(8)}")
    try:
        cdir.rename(going)
    except OSError:
        shutil.rmtree(cdir, ignore_errors=True)
        return
    launch_lock.release()
    shutil.rmtree(going, ignore_errors=True)


def _write_observed_launch_record(cdir: Path, run_id: str, launch: dict,
                                  lost: str) -> None:
    """Write the record of a launch whose container is up, so a failure is only
    told, as `lost`: what the run's config dir held before stands."""
    try:
        write_launch_record(cdir, run_id, launch)
    except (LaunchRecordError, OSError) as exc:
        print(f"ralphctl: warning: {lost}: {exc}", file=sys.stderr)


def _drop_launch_record(cdir: Path) -> None:
    with contextlib.suppress(OSError):
        (cdir / LAUNCH_FILE).unlink()


# What a launch leaves in the config directory, one of them at least, whatever
# the job does to its run directory.
_RUN_RECORDS = (NAMESPACE_FILE, DOCKER_REAP_FILE, "job.yaml", LAUNCH_FILE,
                ENDPOINT_FILE)


def _drop_deleted_runs_records(run_id: str) -> None:
    """Remove the records a deleted run of the id left, before `start` makes
    the run directory: an empty one beside them is an established run's, which
    its job emptied. Under the launch lock, so that they are not those of
    another `start`, which has files in the run directory by then or has
    written nothing."""
    rdir = run_root(run_id)
    with _take_launch_lock(run_id) as lock:
        if not lock.held or (rdir.exists() and any(rdir.iterdir())):
            return
        for name in _RUN_RECORDS:
            with contextlib.suppress(OSError):
                (config_root(run_id) / name).unlink()


def _only_made(run_id: str) -> bool:
    """Whether a `start` has done no more for the run than make directories."""
    return (not any(run_root(run_id).iterdir())
            and not any(os.path.lexists(config_root(run_id) / name)
                        for name in _RUN_RECORDS))


def _launch_record(run_id: str, *, workspace, workspaces: dict, image: dict,
                   network: str | None, mount_sources: dict[str, str]) -> dict:
    """The document `write_launch_record` takes (H.2): paths already resolved,
    `image` a `resolve_job_image`-shaped record with the observed `imageId`."""
    return {"schema": LAUNCH_SCHEMA, "runId": run_id,
            "workspace": str(workspace) if workspace else None,
            "workspaces": {name: str(path) for name, path in workspaces.items()},
            "image": {key: image.get(key) for key in IMAGE_RECORD_KEYS},
            "network": network or None,
            "mountSources": mount_sources}


def _final_verdict(status) -> str | None:
    """The supervisor's final verdict a status document carries (`verified`,
    `unverified`, `unreviewed`, ...), or `None` when it carries none."""
    if not isinstance(status, dict):
        return None
    verdict = status.get("verdict")
    return verdict if isinstance(verdict, str) and verdict else None


def _follow_to_the_end(args, run_id: str) -> None:
    """Follow the event stream of a `--no-detach` run until it ends.

    The stream is a progress view, never the source of the exit code: however
    it ends -- the terminal event, a cut connection, or a line the CLI cannot
    decode or parse as the API dies -- the CLI goes on to the final status
    read in `_no_detach_exit_code`, so a broken stream cannot turn a final
    verdict into a traceback or swallow the no-verdict message."""
    try:
        _follow_events(args, run_id, fatal=False)
    except Exception:  # noqa: BLE001 -- the exit code comes from the status read
        pass


def _persisted_verdict(rdir: Path) -> str | None:
    """The final verdict the run's persisted `status.json` carries, or `None`
    whenever the file reports none: absent, unreadable (a directory, no
    permission), not UTF-8, not JSON, not an object, or no verdict in it. A
    file the CLI cannot read reports nothing; it never raises."""
    try:
        return _final_verdict(json.loads(read_in_run_dir(rdir, "status.json")
                                         .decode("utf-8")))
    except Exception:  # noqa: BLE001 -- any unreadable file is "no verdict"
        return None


def _no_detach_exit_code(run_id: str, rdir: Path, container: str) -> int:
    """The exit code of `start`/`resume --no-detach` once its event stream
    ended: 0 whenever the supervisor reached a final verdict, `verified` or
    not (#337). The verdict itself is in the job's status and the final event
    stream; the exit code says only that the supervisor finished and its
    verdict was read.

    The final `/status` read can land right as the container exits, when the
    API is gone or answers only half a response (refused, reset, truncated,
    an error status, unparseable). Whatever the API does there, the verdict is
    read from the run's persisted `status.json`, which the engine writes
    before it emits the terminal event. A source that cannot be read at all
    reports no verdict rather than raising. Only when neither source reports
    a verdict is there nothing to read: that exits 1 naming the run
    directory, never 0, and never as a traceback."""
    status = None
    try:
        status = api(run_id, "GET", "/status")
    except (SystemExit, Exception):  # noqa: BLE001 -- any failed read is "no verdict"
        pass
    if _final_verdict(status) is not None:
        return 0
    if _persisted_verdict(rdir) is not None:
        return 0
    try:
        _report_dead_container_before_bind(container, rdir)
    except Exception:  # noqa: BLE001 -- a diagnostic never replaces the message below
        pass
    die(1, f"run {run_id}: neither the API nor a readable status.json in "
           f"{rdir} reports the job's verdict")


# Recorded states that mean the job is over, so `stop`/`rm --force` may take
# its containers and directories away. Defined ONCE in engine/state.py beside
# `LOADABLE_NONTERMINAL_STATES` (task 030) because the hub's delete endpoint gates on
# exactly the same tuple; re-exported here under its historical name.


def _has_later_state_event(run_id: str, ev_id) -> bool:
    """True when the run dir's `events.jsonl` holds a `state` event with a
    higher id than `ev_id` -- i.e. the log itself already proves the run
    moved on after that marker. False when the log cannot be read or the id
    is unusable, in which case the caller falls back to the liveness probe."""
    if not isinstance(ev_id, int):
        return False
    try:
        with io.TextIOWrapper(open_in_run_dir(run_root(run_id), _EVENTS_FILE),
                              errors="replace") as f:
            for line in f:
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if (ev.get("type") == "state" and isinstance(ev.get("id"), int)
                        and ev["id"] > ev_id):
                    return True
    except OSError:
        return False
    return False


def _engine_is_live(run_id: str) -> bool:
    """True only when the run's API answers *and* reports a non-terminal
    state, i.e. an engine is still working on this run right now.

    An unreachable API (container gone, or torn down moments after the
    terminal event) and an API that reports a terminal state both count as
    not live. Deliberately does not go through api(): a failed probe here is
    an expected outcome, not a fatal CLI error, and must not print to stderr
    in the middle of a --json event stream."""
    try:
        with _open_engine(run_id, "/status", timeout=5) as resp:
            status = json.loads(resp.read() or b"{}")
    except (_NoEndpoint, urllib.error.URLError, TimeoutError, ConnectionError, OSError,
            json.JSONDecodeError):
        return False
    return isinstance(status, dict) and status.get("state") in LOADABLE_NONTERMINAL_STATES


def _terminal_event_ends_stream(run_id: str, ev: dict) -> bool:
    """Task 031 (#13): decide whether a `state` event naming a terminal
    state is really the end of the stream.

    A run dir's `events.jsonl` is append-only *across resumes*, and the
    follower replays it from id 0 -- so the first terminal state event it
    sees may be a historical marker from an earlier episode that
    `ralphctl resume` has since continued past. Closing on it makes
    `ralphctl watch` (and the completion-wait idiom in docs/cli.md) report a
    resumed job as finished while it is still working.

    The stream therefore ends only when BOTH hold: nothing in the log
    supersedes the marker (no later `state` event -- the marker is the log's
    last word on the run's state), and the engine is not live (reconciled
    against the live /status, never against the replayed marker). An idling
    finished run -- API up, state terminal -- still ends the stream, so this
    never turns a completed job into a hang.

    Only later *state* events count as superseding: the engine emits
    `on_complete_cmd` log events strictly after the terminal state event
    (engine/main.py), and those must not hold the stream open past a real
    completion."""
    if _has_later_state_event(run_id, ev.get("id")):
        return False
    return not _engine_is_live(run_id)


def _follow_events(args, run_id: str, fatal: bool = True):
    why = None
    connected = False
    post_connect_failures = 0
    # fatal=False callers (the --no-detach post-completion fall-through in
    # cmd_start/cmd_resume) always have a status.json fallback right after
    # this call, so a never-connected retry there only needs to cover a
    # normal container/API startup window, not the generous backoff a truly
    # fatal `ralphctl watch`/`logs -f` needs while waiting on an operator's
    # possibly-slow image pull. Without this bound, a job that finishes (and
    # tears its API down) before the CLI's very first connection attempt —
    # e.g. a near-instant stub job, observed for real against a docker
    # sibling — burns tens of seconds retrying a connection that will never
    # succeed, instead of falling straight through to the already-correct
    # status.json fallback.
    #
    # That short window must not end the wait for a job that is still
    # starting, though: an engine that takes longer than ~4 s to bind its API
    # (a slow host) left the CLI falling through to a status.json that holds
    # no verdict yet, so `--no-detach` exited 1 for a job that went on to
    # verify. Past the short window the non-fatal follower keeps retrying,
    # on a growing backoff and up to the fatal attempt budget, for as long as the
    # run's container is still running; a container that is gone or exited
    # (the job already finished) still falls straight through.
    short_attempts = 12
    for attempt in range(30):
        try:
            with _open_engine(run_id, "/events?since=0", timeout=3600) as resp:
                connected = True
                for line in resp:
                    line = line.decode().strip()
                    if not line.startswith("data: "):
                        continue
                    ev = json.loads(line[6:])
                    if args.json:
                        print(json.dumps(ev), flush=True)
                    else:
                        detail = {k: v for k, v in ev.items()
                                  if k not in ("id", "ts", "type")}
                        print(f"[{ev['ts']}] {ev['type']} "
                              f"{json.dumps(detail) if detail else ''}", flush=True)
                    if (ev["type"] == "state"
                            and ev.get("state") in TERMINAL_STATES
                            and _terminal_event_ends_stream(run_id, ev)):
                        return
            return
        except _NoEndpoint as e:
            why = str(e)  # nothing to wait for
            break
        except (urllib.error.URLError, TimeoutError, ConnectionError,
                http.client.HTTPException):
            if connected:
                # We were already receiving events — the API almost
                # certainly died right at job completion, most likely after
                # emitting (but not fully delivering) the terminal event.
                # A couple of quick retries is enough; no need for the full
                # container-startup backoff below.
                post_connect_failures += 1
                if post_connect_failures >= 3:
                    break
                time.sleep(0.2)
            elif fatal:
                time.sleep(1 + attempt * 0.5)
            elif attempt + 1 < short_attempts:
                time.sleep(0.3)
            elif (run_container_name(run_id)
                  and (cid := _run_namespace(run_id).container_id)
                  and _container_liveness(cid) == CONTAINER_RUNNING):
                time.sleep(1 + (attempt + 1 - short_attempts) * 0.5)
            else:
                break
    if fatal:
        die(4, "could not connect to event stream" + (f": {why}" if why else ""))


def _read_job_yaml(path: Path) -> dict:
    """A run's `job.yaml` with the values the engine's own loader gets from it:
    `start` writes one `key: <json>` line per setting, but the file may be
    edited by hand and is ordinary YAML. Dies 2 on one that is no mapping."""
    try:
        job = yaml.safe_load(path.read_text())
    except yaml.YAMLError as e:
        # the position alone: the error's text quotes the file, secrets too
        mark = getattr(e, "problem_mark", None)
        die(2, f"{path} is not valid YAML"
               + (f" (line {mark.line + 1})" if mark else ""))
    if job is not None and not isinstance(job, dict):
        die(2, f"{path} must be a mapping")
    return job or {}


def _write_job_yaml(path: Path, job: dict) -> None:
    path.write_text(
        "".join(f"{k}: {json.dumps(v)}\n" for k, v in job.items() if v is not None))


def _record_budget_change(job: dict, via: str, keys: list[str]) -> None:
    """PRD v0.44 D: the entry that says who wrote the budget `keys` of
    `job.yaml`, one per command; without a principal there is none."""
    principal = _principal()
    if principal is not None and keys:
        job["budget_changes"] = [
            *(job.get("budget_changes") or []),
            {"at": utcnow(), "principal": principal, "via": via, "keys": keys}]


def _effective_budget_base(job: dict, rdir: Path) -> int:
    """Task 011 (#51): the base that `resume --iterations +N` tops up.

    This has to be the same number the engine's own `_seed_iteration_budget`
    (task 010, `engine/main.py`) would pick at the *next* startup --
    `max(status.json's recorded iterationsBudget, job.yaml's iterations)` --
    never job.yaml's alone. Before this, a live top-up (`ralphctl budget
    <run-id> +N`) that already raised status.json above job.yaml's value was
    silently discarded by a `+N` resume: `+N` was added to the *smaller*
    job.yaml figure, so an operator watching `status`/`GET /config` for
    `iterationsBudget` saw a number go backwards. job.yaml is still allowed to
    win when an operator raised *it* directly between episodes (the ordinary
    case, and #51's second acceptance direction) -- this is `max()`, not
    "status.json always wins".
    """
    job_budget = int(job.get("iterations", 25))
    status = read_run_json(rdir, "status.json", {}) or {}
    status_budget = status.get("iterationsBudget")
    if isinstance(status_budget, int) and status_budget > job_budget:
        return status_budget
    return job_budget


def _resolve_topup_spec(flag: str, spec: str, base: int) -> int:
    """Resolve a `+N|N` CLI spec against `base` -- the ONE grammar shared by
    every resume-time budget knob: `--iterations` (task 011) and, task
    004/#94 (c), `--approaches`/`--timeout`/`--iteration-timeout`. `+N` bumps
    `base` by N; a bare integer sets the result absolutely (documented as
    `+N` but an absolute value is harmless and occasionally convenient).
    `flag` only names the flag in the error message."""
    spec = spec.strip()
    try:
        if spec.startswith("+"):
            return base + int(spec[1:])
        return int(spec)
    except ValueError:
        die(2, f"{flag}: invalid value {spec!r} (expected e.g. +10 or 30)")


def _apply_iterations_topup(job: dict, spec: str, base: int) -> None:
    """`--iterations +N` bumps `base` (the *effective* budget -- see
    `_effective_budget_base`, task 011) by N; a bare integer sets the
    resulting job.yaml value absolutely."""
    job["iterations"] = _resolve_topup_spec("--iterations", spec, base)


# Task 004 (#94 (c)+(d)): the three process-only knobs (a2's PATCH
# /config/budget docstring and docs/cli.md's budget table state the same
# decision) -- unlike `iterations`, a resume with none of these flags never
# seeds job.yaml from a live-engine value that might have drifted (there is
# no status.json field for them to seed from, on purpose): the base a `+N`
# tops up is always job.yaml's OWN current value, falling back to the
# engine's own JobConfig default when job.yaml has never carried the key.
def _apply_approaches_topup(job: dict, spec: str) -> None:
    current = job.get("max_approaches")
    base = int(current) if current is not None else JobConfig().max_approaches
    job["max_approaches"] = _resolve_topup_spec("--approaches", spec, base)


def _apply_job_timeout_topup(job: dict, spec: str) -> None:
    current = job.get("job_timeout_s")
    base = int(current) if current is not None else JobConfig().job_timeout_s
    job["job_timeout_s"] = _resolve_topup_spec("--timeout", spec, base)


def _apply_rate_limit_wait_topup(job: dict, spec: str) -> None:
    """`resume --rate-limit-wait +N|N` (v0.36 F.4): the rate-limit wait
    ceiling in seconds, written to job.yaml's `rate_limit_max_wait_s`. The
    engine seeds its ceiling from the larger of that and the status.json
    record, so a top-up raises it for the resumed run."""
    current = job.get("rate_limit_max_wait_s")
    base = (int(current) if current is not None
            else JobConfig().rate_limit_max_wait_s)
    job["rate_limit_max_wait_s"] = _resolve_topup_spec(
        "--rate-limit-wait", spec, base)


def _apply_iteration_timeout_topup(job: dict, spec: str) -> None:
    current = job.get("iteration_timeout_s")
    base = int(current) if current is not None else JobConfig().iteration_timeout_s
    job["iteration_timeout_s"] = _resolve_topup_spec(
        "--iteration-timeout", spec, base)


def _resume_job_image(job: dict) -> dict:
    """What a `resume` runs when no recorded image is on this daemon: the
    `base_image` recipe in job.yaml rebuilt, else DEFAULT_IMAGE -- one
    `resolve_job_image` record, same shape as `start`'s.

    A `base_image` recipe may be rebuilt: its inputs are job.yaml, which the
    job cannot write, and ralphd's own image source. A `dockerfile` recipe is
    never rebuilt by `resume` (PRD v0.44 H.3), since its Dockerfile and build
    context may lie where a job could write: `_image_refusal` refused it
    before anything was changed. On unchanged sources the rebuild is a pure
    tag lookup: same base, same source, same tag. A run with no recipe and no
    record keeps the pre-035 behaviour exactly (DEFAULT_IMAGE).
    """
    base = job.get("base_image") or None
    if not base:
        return {"image": DEFAULT_IMAGE, "imageSource": IMAGE_SOURCE_DEFAULT,
                "imageHash": None, "imageBase": None, "imageDockerfile": None}
    return resolve_job_image(None, base=base)


def _resume_image_to_check(found: dict | None, job: dict) -> str | None:
    """PRD A.4: the image of a `resume` to check for the proxy's label, `found`
    being `_resume_image`'s answer. None for a `base_image` derivative that is
    not built yet: it counts as one that runs the proxy, as the generated
    Dockerfile carries the label, and nothing is pulled for it. Asks only."""
    if found is not None:
        return found["image"]
    base = job.get("base_image") or None
    if not base:
        return DEFAULT_IMAGE
    supply = image.find_inputs(None)
    if not supply.buildable:
        die(2, f"{IMAGE_NO_SOURCE_TO_DERIVE.format(base=base)} -- nothing was changed")
    try:
        with _image_inputs_tree(supply) as src:
            tag = image.derive(src, base).tag
    except (image.ImageInputError, OSError) as e:
        die(2, f"cannot derive a job image from base {base}: {e} -- nothing was changed")
    undecided: list[str] = []
    present, _ = inspect_image(tag, undecided)
    if undecided:
        die(2, f"{undecided[0]} -- nothing was changed")
    return tag if present else None


def _resume_image(pinned: str | None, prev_meta: dict,
                  undecided: list[str] | None = None) -> dict | None:
    """The image a `resume` finds on this daemon -- requirement H4's core
    promise (task 036). Asks only; nothing is built.

    Ranked, most-specific-first:

    1. `--image` pins, as everywhere else.
    2. **the image this run started on**, `prev_meta`: the image record of its
       launch record, empty for a run without an intact one, whose choice is
       `--image` or `--default-image` (the reference plus the daemon-observed
       content id). It is
       reproduced exactly -- by reference while that reference still names the
       recorded image, by the recorded *id* once the reference has moved -- and
       on this path **no hash is computed and no build runs**: a resume after
       the sources changed continues on the same engine instead of hashing the
       checkout again and swapping the engine mid-run.

    None when the recorded image is gone from this daemon (pruned, or a
    different machine), or none is recorded: `_image_refusal` says whether the
    resume then goes on, and `_resume_job_image` what it runs.

    Returns a `resolve_job_image`-shaped record (so `cmd_resume` writes the
    same host.json fields `cmd_start` does); provenance recorded at `start`
    (hash/base/dockerfile) is carried forward on path 2, because it is
    literally the same image. Every degradation is announced on stderr.

    An image whose inspection fails is taken as gone. When that, or an answer
    that is not an image id, decided the outcome, `undecided`, when given,
    holds what docker said.
    """
    if pinned:
        return {"image": pinned, "imageSource": IMAGE_SOURCE_PINNED,
                "imageHash": None, "imageBase": None, "imageDockerfile": None}
    rec = image_record_from(prev_meta)
    ref, rec_id = rec["image"], rec["imageId"]

    def recorded(reference: str) -> dict:
        return {"image": reference, "imageSource": IMAGE_SOURCE_RECORDED,
                "imageHash": rec["imageHash"], "imageBase": rec["imageBase"],
                "imageDockerfile": rec["imageDockerfile"]}

    def warn(notice: str) -> None:
        print(f"ralphctl: warning: {notice}", file=sys.stderr)

    if ref:
        present, current_id = inspect_image(ref, undecided)
        if present and (not rec_id or not current_id or current_id == rec_id):
            # the recorded reference still names the recorded image (or nobody
            # can say otherwise) -- the whole promise, for one docker call.
            return recorded(ref)
        short = format_image_id(rec_id)
        of_id: list[str] = []
        id_present = bool(rec_id) and inspect_image(rec_id, of_id)[0]
        if undecided is not None:
            # with the recorded id here, a failed inspection of its reference is
            # no matter; an answer about it that is no image id still is one
            failed_only = id_present and not present
            undecided[:] = of_id if failed_only else [*undecided, *of_id]
        if id_present:
            warn(IMAGE_RECORDED_MOVED_NOTICE.format(ref=ref, short=short))
            return recorded(rec_id)
        if present:
            warn(IMAGE_RECORDED_ID_GONE_NOTICE.format(ref=ref, short=short))
            return recorded(ref)
    return None


def _image_refusal(run_id: str, record: dict | None, job: dict) -> str | None:
    """H.3: why a `resume` that found no image to run cannot rebuild one.
    `record` is the intact launch record, whose image is gone, or None for the
    choice `--default-image`."""
    dockerfile = job.get("dockerfile") or None
    never = ("resume never rebuilds a `dockerfile` recipe: its Dockerfile and "
             "build context may lie where a job could write")
    if record is None:
        if not dockerfile:
            return None
        return (f"ralphctl resume: --default-image cannot be used: job.yaml "
                f"holds the recipe `dockerfile: {dockerfile}`, and {never} -- "
                "nothing was changed. Build the image yourself, then give it "
                "with --image REF in place of --default-image")
    if job.get("base_image") and not dockerfile:
        return None
    why = never if dockerfile else ("job.yaml holds no `base_image` recipe to "
                                    "rebuild it from")
    return (f"ralphctl resume: the image this run's launch record names, "
            f"{record['image']['image']}, is gone from this daemon, and {why} "
            "-- nothing was changed. Build the image yourself, then give it "
            f"with --image: ralphctl resume {run_id} --image REF")


# Task 021 (#31): liveness has THREE states, not two. `docker inspect` can
# answer "no such container", "exists and is running" and "exists and has
# exited", and the third one is the shape every engine death leaves behind
# (`docker run` without `--rm`, a killed engine, an OOM). The old two-valued
# reading (`_container_running` -> bool | None) carried all three, but the
# name invited `is not None` to mean "something is alive there", and
# `_dangling_run_entry` read it exactly that way -- so an exited-but-present
# container was invisible to status, doctor, repair AND auto-resume through
# one line. The vocabulary is named here, once, so the distinction cannot be
# lost again at a call site.
CONTAINER_ABSENT = "absent"     # no container by that name exists
CONTAINER_RUNNING = "running"  # exists, and something is running in it
CONTAINER_EXITED = "exited"    # exists, but nothing is running in it
CONTAINER_LIVENESS_STATES = (CONTAINER_ABSENT, CONTAINER_RUNNING,
                             CONTAINER_EXITED)

# Task 026 (E.4): a fourth READING -- deliberately not a fourth member of the
# tuple above, which is docker's own three answers -- for the case where
# docker was never asked at all because no `docker` client resolves for
# `DOCKER` (the plain-upstream nightly dev-layout image installs none). Tasks
# 080/085 degraded that case to `CONTAINER_ABSENT` on the argument that a
# failed docker call is undecidable in the same way; E.4 rejects exactly that
# reading, because "no such container" is an ANSWER from docker while "no
# docker client here" is the absence of one, and reporting the second as the
# first tells the operator their container vanished when nothing was ever
# looked at. `unknown` says the probe could not decide, and every surface that
# renders liveness words it that way (`_DANGLING_PHRASE` below).
CONTAINER_LIVENESS_UNKNOWN = "unknown"


# E.2: what `docker inspect` prints on stderr, with a non-zero exit, when the
# daemon answered and has no container by that name ("Error response from
# daemon: No such object: x", "Error: no such object: x" from current
# clients, or "No such container: x" from older ones). Matched, without
# regard to case, against the WHOLE stderr and only for the name that was
# asked about: a refusal that merely quotes the phrase (an authorization
# plugin echoing the request, a proxy error page) is not Docker saying the
# container is missing.
_MISSING_CONTAINER_TEMPLATE = (
    r"(?:Error(?: response from daemon)?: )?No such (?:object|container): {name}")


def _is_missing_container_answer(stderr: str, name: str) -> bool:
    """True only when `stderr` is, in full, Docker's missing-container
    answer for `name` (E.2)."""
    pattern = _MISSING_CONTAINER_TEMPLATE.format(name=re.escape(name))
    return re.fullmatch(pattern, (stderr or "").strip(),
                        re.IGNORECASE) is not None


def _container_liveness(name: str, *, strict: bool = False,
                        docker: str | None = None, env: dict | None = None,
                        timeout: float | None = None,
                        started: Callable[[], None] | None = None) -> str:
    """THE liveness question, in its three-valued form (task 021, #31): one
    of `CONTAINER_ABSENT` / `CONTAINER_RUNNING` / `CONTAINER_EXITED`.

    One docker call, same as before -- what changed is that the third state
    has a name, so a caller that means "a live engine holds this run dir"
    cannot accidentally spell it "a container record exists".

    Task 080 (steer 011 defect 3) first caught this at this one call site:
    when no `docker` binary is on `PATH` at all (every plain-upstream nightly
    dev-layout image; this dev container happens to carry one, which is why
    the gap went unnoticed here), a bare `subprocess.run` used to raise
    `FileNotFoundError` here and that propagated straight out of `ralphctl
    status`, `doctor`, `repair` and the `doctor --fix` auto-resume sweep -- a
    viewer command crashing instead of reporting. Task 085 (steer 013
    section 2, #183) moved the catch into `sh()` itself, since `doctor`'s own
    liveness ping and three other call sites in this file raised the exact
    same way and were not covered by a catch here. There is no third
    liveness value for "docker itself is unreachable": it is undecidable in
    exactly the same way a failed docker call already is (a nonexistent
    container also makes `returncode != 0`), so it degrades to the same
    `CONTAINER_ABSENT` a failed invocation already produces, never a new
    state -- `sh()` returning `returncode == 127` for a missing binary makes
    that fall out of the ordinary `returncode != 0` check below with no
    separate catch needed here any more.

    Task 026 (E.4) overturns that last paragraph's conclusion, not its
    mechanism: degrading is still the behaviour (nothing raises), but the
    two failures are no longer reported as the same thing. A non-zero
    `docker inspect` from a docker client that DID run means docker looked
    and found no such container (`CONTAINER_ABSENT`); no resolvable client
    at all means nobody looked, which is `CONTAINER_LIVENESS_UNKNOWN`. The
    two are distinguished by asking `shutil.which(DOCKER)` -- only on the
    failure path, so the ordinary docker-present reading still costs exactly
    one docker call and no `PATH` walk.

    E.2: `strict=True` is the reading `ralphctl rm` and the startup-failure
    report of `status` take before deleting or declaring anything: ABSENT
    needs Docker's explicit missing-container response for this name as the
    whole of stderr (`_is_missing_container_answer`), and any other failed
    or malformed inspect is UNKNOWN. `_dangling_run_entry` takes it too, so
    `status`, `repair` and `doctor` never call a container gone on a refusal.
    The default keeps the older readings above for the other viewers.

    `docker` and `env` are the client and the environment to ask with in place
    of this process's own, and `timeout` a limit in seconds; past it
    `subprocess.TimeoutExpired` is the caller's to read. `started` is `sh`'s."""
    docker = DOCKER if docker is None else docker
    res = sh([docker, "inspect", "--format", "{{.State.Running}}", name],
             env=env, timeout=timeout, started=started)
    if res.returncode != 0:
        client = (shutil.which(docker) if env is None
                  else shutil.which(docker, path=env.get("PATH", os.defpath)))
        if not client:
            return CONTAINER_LIVENESS_UNKNOWN
        if not strict:
            return CONTAINER_ABSENT
        # E.2: Docker's own missing-container answer is the only evidence of
        # absence; an unreachable daemon, a permission refusal or any other
        # failed inspect says nothing about the container.
        return (CONTAINER_ABSENT
                if _is_missing_container_answer(res.stderr, name)
                else CONTAINER_LIVENESS_UNKNOWN)
    answer = res.stdout.strip()
    if strict and answer not in ("true", "false"):
        return CONTAINER_LIVENESS_UNKNOWN  # a malformed response decides nothing
    return CONTAINER_RUNNING if answer == "true" else CONTAINER_EXITED


# How many trailing log lines `start` shows for a container that died before
# binding: asked of `docker logs --tail` and applied again to the merged
# stdout+stderr text below, so both readings agree on one number.
_DEAD_CONTAINER_LOG_LINES = 20


def _report_dead_container_before_bind(container: str, rdir: Path) -> None:
    """E.3 (#183): the unreachable-API line above (`die(4, "API unreachable:
    ...")`, inside `api()`, caught by `cmd_start`'s own try/except right
    before this is called) tells the operator the API never answered but
    not why. When the run's own `status.json` was never written at all --
    the shape an engine that dies before it ever binds the control API
    leaves behind, as opposed to a run that bound, ran a while, and tore
    its own container down normally on completion -- report the
    container's exit code and a tail of its logs right alongside that
    line, so "the image is broken" is distinguishable from "still starting
    up" without a separate `docker inspect`/`docker logs` by hand.

    A run that DID bind and later completed has a status.json full of a
    real verdict by the time this would run, so the `.exists()` check
    alone keeps this silent for the ordinary case -- no new liveness
    lookup is needed to distinguish the two.
    """
    if run_dir_kind(rdir, "status.json") == RUN_DIR_FILE:
        return
    if _container_liveness(container) != CONTAINER_EXITED:
        return
    exit_code, tail_lines = _dead_container_facts(
        container, _DEAD_CONTAINER_LOG_LINES)
    print(f"ralphctl: container exited with code {exit_code} before "
          "binding the control API", file=sys.stderr)
    if tail_lines:
        print("ralphctl: container log tail:", file=sys.stderr)
        for line in tail_lines:
            print(f"  {line}", file=sys.stderr)


def _dead_container_facts(container: str, n_lines: int,
                          scrub=None) -> tuple[str, list[str]]:
    """The exit code (a string, `unknown` when docker would not say) and the
    last `n_lines` merged log lines of an exited container. The one reader
    behind `start`'s die-before-bind report and `status`'s startup-failure
    record (E.2), so the two cannot disagree on what a dead container said.

    `scrub`, when given, maps one reading of the log to the spans of it that
    it masks (`_scrub_merged_streams`), and is applied to the WHOLE log -- all of it, as docker
    keeps it, not docker's own `--tail` selection -- before it is
    split into lines or trimmed to `n_lines` (E.2): a secret value that spans
    a line break -- a multiline credential -- is only recognisable in the
    unsplit text, and scrubbing line by line would leave every one of its
    lines readable."""
    res = sh([DOCKER, "inspect", "--format", "{{.State.ExitCode}}", container])
    exit_code = res.stdout.strip() if res.returncode == 0 else "unknown"
    # With `scrub`, docker is asked for the WHOLE log, never `--tail`: docker
    # would select the last lines before anything here could redact them, and
    # a cut through a multiline secret leaves fragments no whole-value match
    # can find (E.2). The last `n_lines` are selected below, after the scrub.
    # It is also read with its line ends as docker returned them: they are
    # normalised once, on the joined streams (`_scrub_merged_streams`).
    logs = (sh([DOCKER, "logs", container], keep_line_ends=True)
            if scrub is not None
            else sh([DOCKER, "logs", "--tail", str(n_lines), container]))
    # `docker logs` replays the container's OWN two streams onto the matching
    # two streams of its own process: a fatal message the engine wrote to
    # STDERR -- which is where a dying process writes, and the commonest
    # shape of a die-before-bind -- arrives on `logs.stderr`, never on
    # `logs.stdout`. Task 025's first attempt read `logs.stdout` alone and
    # therefore printed the exit code with NO tail at all for exactly that
    # case (proved against a real sibling that wrote `engine-fatal-on-stderr`
    # and exited 17: docker-logs stdout was `''`). Read both streams,
    # stdout-then-stderr, and cap the merged text at the same line count
    # asked of docker so a chatty stdout cannot push the stderr line out.
    # Only when the call itself succeeded: a failed `docker logs` (no such
    # container) and `sh()`'s own 127 fallback both put THEIR error text on
    # stderr, which is not container output and must not be shown as such.
    #
    # With `scrub`, nothing trims a stream's edges before the scrub has seen
    # the text docker returned (E.2): see `_scrub_merged_streams`.
    tail_lines: list[str] = []
    if logs.returncode == 0:
        streams = [(stream or "") for stream in (logs.stdout, logs.stderr)]
        if scrub is not None:
            merged = _scrub_merged_streams(*streams, scrub=scrub)
        else:
            merged = "\n".join(text for text in (stream.strip() for stream in streams)
                               if text)
        tail_lines = merged.splitlines()
    return exit_code, tail_lines[-n_lines:]


def _scrub_merged_streams(out: str, err: str, *, scrub) -> str:
    """A dead container's stdout then stderr as one scrubbed text (E.2).

    Line ends are normalised to LF -- lossless for the `splitlines()` that
    follows -- so a value written with CRLF or bare CR matches its LF
    spelling, and each join is normalised as ONE text, never per stream: a CR
    ending one stream and an LF opening the other are one CRLF line break of
    the join that puts them side by side -- stdout then stderr, or stderr then
    stdout (a value's own CRLF the stream boundary cut in two) -- and
    normalising each stream apart would read two line breaks where the value
    has one. (That two-break reading is scrubbed as well.)
    So `out` and `err` arrive with their line ends untranslated (`sh`'s
    `keep_line_ends`). Nothing trims an edge before the scrub has seen the
    text docker returned: a credential can open stderr (where a die-before-bind
    writes) or run from the end of stdout into the start of stderr, and its
    leading or trailing whitespace is part of the value.

    Which join of the two streams a credential was written across is not
    knowable, so there is no join to choose: EVERY reading is scrubbed on the
    original text -- each stream alone, stdout then stderr as docker returned
    them, the same with a line break between them (when stdout does not end on
    one), and both of those with the streams the other way round (a value a
    process began on stderr and finished on stdout) -- and what each reading
    masked is carried back as SOURCE SPANS: the exact stretches of the original
    stdout and stderr text, mapped through the reading's own offsets, never the
    whole line of the reading that held them. `scrub(text)` is given a reading
    and returns the spans of THAT text it masked, `(start, end, marker)`, as
    the redactor itself reports them (`redact.mask_values_spans`): where each
    mask stood is read off the masking, never worked out afterwards by
    comparing the masked text with the original, which cannot tell where a
    value stood when the text the scrub kept occurs again beside it. The spans of
    all the readings are united on the one text that is displayed, stdout and
    stderr one line apart: a displayed line is hidden when any span of any
    reading touches it, and is shown whole otherwise -- so a line that only
    SITS BESIDE a credential in one reading (stdout's last line, with no final
    line break, running on into the credential that opens stderr) is not
    hidden with it. Each run of hidden lines is replaced by one marker line
    naming what masked it."""
    raw = {"out": out, "err": err}
    norm = {name: _lf_line_ends(text) for name, text in raw.items()}
    # A CR ending one stream and an LF opening the next one in a join are ONE
    # line break of that join, whichever stream comes first: each join is
    # normalised as one text, never as two (`split`).
    def split(first: str, second: str) -> bool:
        return raw[first].endswith("\r") and raw[second].startswith("\n")
    out_n, err_n = norm["out"], norm["err"]
    crlf = split("out", "err")
    err_shown = err_n[1:] if crlf else err_n    # the LF of the CRLF stdout's CR opened
    sep = "\n" if (out_n and err_shown and not out_n.endswith("\n")) else ""
    base = out_n + sep + err_shown
    err_at = len(out_n) + len(sep)
    # Where each stretch of a stream's normalised text sits in `base`:
    # (start, end, base offset of start). An LF opening stderr that closes
    # stdout's CR is the line break stdout's CR already is in `base`.
    maps = {"out": [(0, len(out_n), 0)],
            "err": ([(0, 1, len(out_n) - 1), (1, len(err_n), err_at)] if crlf
                    else [(0, len(err_n), err_at)])}

    def joined(first: str, second: str, rsep: str, drop: int):
        head, tail = norm[first], norm[second][drop:]
        pieces = list(maps[first])
        shift = len(head) + len(rsep) - drop
        for ts, te, off in maps[second]:
            lo = max(ts, drop)
            if lo < te:
                pieces.append((lo + shift, te + shift, off + lo - ts))
        return head + rsep + tail, pieces

    # Each reading: its text, and where each stretch of it sits in `base`.
    readings: list[tuple[str, list[tuple[int, int, int]]]] = [
        (out_n, maps["out"]),
        (err_n, maps["err"]),
    ]
    if out and err:
        for first, second in (("out", "err"), ("err", "out")):
            cut = split(first, second)
            # the two streams as one raw text, normalised as one text
            readings.append(joined(first, second, "", 1 if cut else 0))
            if cut:     # ... and normalised apart (a CR, then an LF, two breaks)
                readings.append(joined(first, second, "", 0))
            if not norm[first].endswith("\n"):
                readings.append(joined(first, second, "\n", 0))
    # Two readings can hold the SAME text at different source locations --
    # stdout and stderr identical, so each join order reads alike -- and each
    # one's spans map back to different stretches of the streams: every
    # reading is projected, and only the scrub of a text already seen is
    # reused, never its mapping.
    spans_of: dict[str, list[tuple[int, int, str]]] = {}
    lines = base.splitlines(keepends=True)
    starts: list[int] = []
    at = 0
    for line in lines:
        starts.append(at)
        at += len(line)
    # The union: every displayed line any reading's masked span touches, with
    # the markers those spans were replaced by.
    hidden: dict[int, list[str]] = {}
    for text, pieces in readings:
        if not text:
            continue
        if text not in spans_of:
            spans_of[text] = scrub(text)
        for start, end, marker in spans_of[text]:
            marks = [marker]
            for ts, te, off in pieces:
                lo, hi = max(start, ts), min(end, te)
                if lo < hi:
                    a, b = lo - ts + off, hi - ts + off
                    # the lines [a, b) overlaps: from the one holding a to the
                    # last one starting before b
                    for i in range(bisect.bisect_right(starts, a) - 1,
                                   bisect.bisect_left(starts, b)):
                        hidden.setdefault(i, []).extend(marks)
    result: list[str] = []
    run: list[str] = []         # the markers of the run of hidden lines being passed
    in_run = False
    for i, line in enumerate(lines):
        if i in hidden:
            in_run = True
            run.extend(hidden[i])
            continue
        if in_run:
            result.append(" ".join(dict.fromkeys(run)) or "[REDACTED]")
            run, in_run = [], False
        result.append(line.rstrip("\r\n") if line.endswith(("\n", "\r")) else line)
    if in_run:
        result.append(" ".join(dict.fromkeys(run)) or "[REDACTED]")
    while result and not result[0].strip():
        result.pop(0)
    while result and not result[-1].strip():
        result.pop()
    return "\n".join(result)


def _container_running(name: str) -> bool | None:
    """True/False if the container exists (running or not); None if no
    container by that name exists at all.

    Kept as the boolean *view* of `_container_liveness` for the callers that
    only ever ask "is a live engine holding this run dir?" (`resume`,
    `repair`) -- and because the docker-tier tests import it. Derived, never
    a second docker call or a second reading of the format string.

    Task 026 (E.4): an undecidable probe (`CONTAINER_LIVENESS_UNKNOWN`, no
    docker client to ask) reads as `None` here, alongside "no such
    container" -- this boolean view's `False` means "a container exists and
    is stopped", which is a positive claim nobody made in that case."""
    live = _container_liveness(name)
    if live in (CONTAINER_ABSENT, CONTAINER_LIVENESS_UNKNOWN):
        return None
    return live == CONTAINER_RUNNING


# Task 021 (#31): the two dangling shapes read differently to an operator --
# "your container is gone" vs "your container is still sitting there, dead" --
# and the second one is also where `docker logs` still works. Both stories are
# worded ONCE here, keyed by liveness, and every surface that reports the
# condition (status's warning, repair's diagnosis and `--set-state` reason,
# doctor's sweep) renders from this table instead of inventing its own text.
_DANGLING_PHRASE = {
    CONTAINER_ABSENT: {
        "status": "appears gone (no such container)",
        "state": "no longer exists",
        "why": "the container died or was removed outside ralphctl",
    },
    CONTAINER_EXITED: {
        "status": "still exists but has exited (nothing is running in it)",
        "state": "exists but has exited",
        "why": "the container exited without the engine recording a "
               "terminal state",
    },
    # Task 026 (E.4): the undecidable shape says so, and says why, instead
    # of borrowing the vanished-container story it used to be folded into.
    CONTAINER_LIVENESS_UNKNOWN: {
        "status": "has unknown liveness (no docker client here to ask)",
        "state": "could not be checked (no docker client here)",
        "why": "no docker client is available here, so whether the "
               "container is still running was never determined",
    },
}


# E.2: an unknown container with a docker client installed is a daemon that
# did not answer (unreachable, refusing, malformed), not a missing client.
_DANGLING_UNANSWERED_PHRASE = {
    "status": "has unknown liveness (docker did not answer the inspect)",
    "state": "could not be checked (docker did not answer)",
    "why": "docker did not answer the container inspect, so whether the "
           "container is still running was never determined",
}


def _unknown_liveness_unanswered() -> bool:
    """True when an unknown liveness came from a docker client that ran
    (E.2's daemon refusal), False when no client resolves at all."""
    return bool(shutil.which(DOCKER))


def _dangling_phrase(entry: dict, key: str) -> str:
    """One wording for a `_dangling_run_entry` shape (task 021). Unknown
    liveness degrades to the absent wording -- the pre-#31 text -- rather
    than raising in a diagnostic path."""
    if (entry.get("liveness") == CONTAINER_LIVENESS_UNKNOWN
            and _unknown_liveness_unanswered()):
        return _DANGLING_UNANSWERED_PHRASE[key]
    return _DANGLING_PHRASE.get(entry.get("liveness"),
                                _DANGLING_PHRASE[CONTAINER_ABSENT])[key]


_EXHAUSTED_TOPUP_FLAG = {"iterations": ("iterations", "--iterations +10"),
                         "time": ("timeout", "--timeout +3600"),
                         "approaches": ("approaches", "--approaches +1")}


def _exhausted_resume_refusal(run_id: str, status: dict, args) -> str | None:
    """v0.36 requirement G.2: the refusal text for a `resume` of an
    `exhausted` run that carries no top-up of the budget that ran out, e.g.
    `exhausted: approaches 3/3 -- ralphctl resume <run> --approaches +1`;
    `None` when the run is not exhausted or the named budget was topped up.
    """
    budget = exhausted_budget_of(status)
    if budget is None:
        return None
    if budget.startswith("spend:"):
        # v0.39 (#321 D.3): a run ended by a spent cap resumes once a top-up
        # (`budget --spend`, `--spend-approach`) lifts every cap above its
        # spend; each cap still spent is named with its spend. Read from the
        # job.yaml the engine will load, so a cap lifted by hand counts too.
        job_path = config_root(run_id) / "job.yaml"
        try:
            caps = spend_caps_mod.normalize_recorded(
                _read_job_yaml(job_path).get("spend_caps")
                if job_path.is_file() else None)
        except (spend_caps_mod.SpendCapError, ValueError):
            caps = {}
        still = spend_caps_mod.spent_caps(
            caps, state_status_spend(
                status, run_root(run_id),
                provider_caps=spend_caps_mod.has_provider_caps(caps)),
            status.get("approach"))
        if not still:
            return None
        lines = []
        for cap in still:
            flag = "--spend-approach" if cap.level == "per_approach" else "--spend"
            where = "per approach" if cap.level == "per_approach" else "overall"
            name = (f"the {cap.hat} provider"
                    if spend_caps_mod.is_provider_key(cap.hat) else cap.hat)
            lines.append(
                f"{where} cap on {name}: ${cap.spend:.2f} spent of "
                f"${cap.cap:.2f} (source {cap.source}); "
                f"ralphctl budget {run_id} {flag} {cap.hat}=+USD")
        return (f"exhausted: {budget} \u2014 {len(still)} spend cap(s) still "
                "spent:\n  " + "\n  ".join(lines)
                + f"\nraise or remove each, then ralphctl resume {run_id}")
    attr, example = _EXHAUSTED_TOPUP_FLAG[budget]
    if getattr(args, attr, None):
        return None
    if budget == "approaches":
        progress = (f"{status.get('approach', '?')}/"
                    f"{status.get('maxApproaches', '?')}")
    elif budget == "iterations":
        progress = (f"{status.get('iterationsUsed', '?')}/"
                    f"{status.get('iterationsBudget', '?')}")
    else:
        progress = "deadline passed"
    return (f"exhausted: {budget} {progress} \u2014 "
            f"ralphctl resume {run_id} {example}")


def cmd_resume(args):
    """PRD req 16: start a fresh container over an *existing* run dir. The
    engine side (task 028, src/ralphd/engine/loop.py:_resume_point) detects
    pre-existing `tasks.json`/iterations and continues instead of
    re-planning; this only has to reproduce cmd_start's docker-run wiring
    for the same mounts (run dir, config dir, workspace-if-any) plus an
    optional `--iterations +N` budget top-up written into the existing
    job.yaml before the container starts.

    PRD v0.44 H: the workspaces, the image and the network come from the run's
    launch record in its config dir. A run without an intact one (a run from
    before 0.44.0, say) is refused unless the options give the whole launch
    choice: `--workspace` or `--no-workspace`, and `--image` or
    `--default-image`. `host.json`, which the job can write, is not read.

    Task 004 (#94 (c)+(d)): `--approaches`/`--timeout`/`--iteration-timeout`
    take the same `+N|N` spec and land in job.yaml's `max_approaches`/
    `job_timeout_s`/`iteration_timeout_s`, right next to `--iterations`'s
    `iterations` write, above. The PERSISTENCE DECISION for all three
    -- deliberately the opposite of `iterations` -- is: they are
    PROCESS-ONLY while a container is live (`PATCH /config/budget`'s
    `maxApproaches`/`iterationTimeoutS`/`jobDeadlineEpochS` are never seeded
    from status.json the way `iterations` is, see engine/api.py's
    `patch_budget` docstring), so a plain `resume` with none of these three
    flags REVERTS them to whatever job.yaml already said (this run's
    `start`-time value, or an earlier `resume --approaches`/`--timeout`/
    `--iteration-timeout` that DID pass a flag and so wrote job.yaml) --
    never to whatever a live `ralphctl budget --approaches`/`--timeout`/
    `--iteration-timeout` last set in the container that just exited. Only
    passing the flag again here carries a live change forward. See
    docs/cli.md's budget table for the same statement in operator-facing
    form, one row per knob.

    Issue #297: docker access is the opposite -- it IS replayed. The run's
    `<cdir>/docker-access.json` record (written by `start`) decides it when
    neither `--allow-docker` nor `--no-allow-docker` is passed; an explicit
    flag wins and is re-recorded once `docker run` succeeds. A recorded grant
    whose socket is missing is refused (exit 2) before anything is mutated,
    never silently dropped. The record lives in the config dir, not host.json,
    because the run dir is agent-writable."""
    run_id = args.run_id
    rdir = run_root(run_id)
    cdir = config_root(run_id)
    # H.2: one launch of a run at a time. A second `resume` waits here and
    # makes every check after it has the lock, "run not found" included: a
    # `start` that fails removes the run directory while it still holds it.
    # Neither lock is held while the run is followed. The callbacks' launch
    # lock (PRD C.2), for a run that has registrations, is taken after this one.
    had_config = cdir.is_dir()
    with _take_launch_lock(run_id) as launch_lock, _launches(run_id) as launches:
        plan = _check_resume(args, launches, launch_lock.held, had_config)
        container, recorded = _resume_container(args, launches, plan)
    if not args.detach:
        if not recorded:
            _cannot_follow(run_id)
        _follow_to_the_end(args, run_id)
        sys.exit(_no_detach_exit_code(run_id, rdir, container))


_CONFIG_DIR_GONE = "the run's config directory is gone"


def _die_not_launched(args, run_id: str, why: str) -> NoReturn:
    """Exit 2 for a run whose `start` is not complete, for the reason `why`: no
    launch choice helps before it is, and the message still names the options."""
    cdir = config_root(run_id)
    record, not_intact = read_launch_record(cdir, run_id)
    if record is None:
        die(2, _launch_refusal(args, run_id, record, not_intact, why))
    die(2, f"ralphctl resume: found no intact launch record at "
           f"{cdir / LAUNCH_FILE} before now (it was only just written): {why} "
           f"-- nothing was changed. Try again: ralphctl resume {run_id}")


_NOT_COMPLETE = "a `ralphctl start` of the run is not complete, or never was"


def _never_launched(run_id: str) -> str | None:
    """Why there is nothing that a launch choice could resume: a run without an
    intact launch record still has its `job.yaml`."""
    if not config_root(run_id).is_dir():
        return _CONFIG_DIR_GONE
    if not (config_root(run_id) / "job.yaml").exists():
        return _NOT_COMPLETE
    return None


def _launch_refusal(args, run_id: str, record: dict | None,
                    not_intact: str | None,
                    not_launched: str | None = None) -> str | None:
    """H.3: why the launch record, with the options given, refuses this resume.
    An intact one fixes the workspaces; without one the options must be the
    whole launch choice, and there must be a run to resume: `not_launched`, or
    `_never_launched`, says why there is none. Nothing is taken from
    `host.json`."""
    path = config_root(run_id) / LAUNCH_FILE
    if record is not None:
        given = [flag for flag, on in (("--workspace", args.workspace),
                                       ("--no-workspace", args.no_workspace),
                                       ("--default-image", args.default_image))
                 if on]
        if not given:
            return None
        return (f"ralphctl resume: {', '.join(given)} cannot be used: this run "
                f"has a launch record at {path}, which keeps the workspaces of "
                "`start` and names the image (--image and --network still "
                "change theirs)")
    missing = []
    if not (args.workspace or args.no_workspace):
        missing.append(("the workspaces",
                        "(--workspace DIR[:NAME] ... | --no-workspace)"))
    if not (args.image or args.default_image):
        missing.append(("the image", "(--image REF | --default-image)"))
    not_launched = not_launched or _never_launched(run_id)
    if not missing and not not_launched:
        return None
    why = not_intact
    if not_launched:
        why = f"{why}; {not_launched}"
    elif not any(run_root(run_id).iterdir()):
        why = (f"{why}; the run directory {run_root(run_id)} is empty: a "
               "`ralphctl start` of the run is not complete, or its files were "
               "removed")
    said = f"ralphctl resume: there is no intact launch record at {path} ({why})"
    if missing:
        what, options = zip(*missing)
        args.resume_options = " ".join(options)
        said += f", and the launch choice lacks {' and '.join(what)}"
        then = f"Add the options: ralphctl resume {run_id} {' '.join(options)}"
    else:
        then = "The options given are the whole launch choice"
    if not_launched:
        then += (". First, whatever the options, the run needs its job.yaml: let "
                 "its `ralphctl start` end, or start the run again if that was "
                 "cut short")
    return (f"{said} -- nothing was changed, and nothing is taken from "
            f"host.json. {then}")


@dataclasses.dataclass(frozen=True)
class ResumePlan:
    """What H.2's step 1 found for a resume that may go ahead."""
    job_container: JobContainer
    record: dict | None            # the intact launch record, else the options choose
    job: dict                      # job.yaml as it is, before any top-up
    image: dict | None             # None: gone or unnamed, rebuilt in step 2
    ws: str | None
    ws_named: dict[str, str]
    wiring: dict
    mount_sources: dict[str, str]
    checked: list[tuple[str, str]]  # what `_path_problem` checks again in step 3
    allow_docker: bool
    docker_src: str
    docker_reap: str
    proxied: bool                  # the image runs the labelling proxy (A.4)


def _check_resume(args, launches, locked: bool, had_config: bool) -> ResumePlan:
    """H.2's step 1, run by `resume` and by automatic resume under the launch
    lock (`locked`; `had_config`: there was a config directory to take it in).
    It changes nothing of the run. A refusal dies with its message and exit
    code, and leaves in `args.resume_options` what the command needs to have
    added."""
    run_id = args.run_id
    cdir = config_root(run_id)
    if had_config and not cdir.is_dir():
        _die_not_launched(args, run_id, _CONFIG_DIR_GONE)
    _require_run(run_id)
    launches.lock_if_registered()
    # One inspection, under the prefix the run keeps: the running container,
    # then F.2's record and F.3's check, before the launch record is read and
    # before anything is changed.
    job_container = inspect_job_container(run_id)
    half_made = _only_made(run_id)
    if (half_made and job_container.prefix != label_prefix()
            and not (job_container.running and job_container.refusal is None)):
        # Such a run keeps no prefix yet, and the container that an earlier
        # launch of a reused id left running has the installation's.
        job_container = inspect_job_container(run_id, half_made=True)
    prefix, name = job_container.prefix, job_container.name
    if job_container.running and job_container.refusal is None:
        die(5, f"container {name} is still running -- a live engine already "
               f"holds this run dir's lock; `abort` or `stop` it first")
    # F.2 and F.3 refuse an established run, also one whose job emptied its run
    # directory. A `start` that has only made its directories, or was killed
    # there, has no prefix record to miss yet.
    if half_made:
        _die_not_launched(args, run_id, _NOT_COMPLETE)
    if job_container.refusal:
        refusal = job_container.refusal
        # H.3: when F.2's record refuses, the launch record is checked too,
        # and one message names both.
        if _run_namespace(run_id).prefix is None:
            also = _launch_refusal(args, run_id,
                                   *read_launch_record(cdir, run_id))
            if also:
                refusal = f"{refusal}\n{also}"
        die(5, refusal)
    # H.1/H.2: what this resume puts on the host comes from the intact launch
    # record, or from the options, never from `host.json`, which the job can
    # write.
    record, not_intact = read_launch_record(cdir, run_id)
    # Without the lock there was no config directory to take it in: one that is
    # there by now is a `start`'s that is under way.
    if not locked:
        _die_not_launched(args, run_id,
                          (record is None and _never_launched(run_id))
                          or "a `ralphctl start` of the run is under way")
    refusal = _launch_refusal(args, run_id, record, not_intact)
    if refusal:
        die(2, refusal)
    # H.2/H.3: the image is found, and one that cannot be had is refused, here,
    # before anything is changed. None: it is rebuilt once the old container is
    # removed.
    job_path = cdir / "job.yaml"
    job = _read_job_yaml(job_path)
    undecided: list[str] = []
    found_image = _resume_image(args.image,
                                record["image"] if record else {}, undecided)
    if found_image is None:
        refusal = _image_refusal(run_id, record, job)
        if refusal:
            args.resume_options = "--image REF"
            die(2, "\n".join([refusal, *undecided]))
    # H.3: the chosen workspaces are checked as `start` checks its own, here,
    # before anything is changed.
    ws: str | None = None
    ws_named: dict[str, str] = {}
    if record is not None:
        ws, ws_named = record["workspace"], record["workspaces"]
    elif args.workspace:
        chosen = _workspace_layout(args.workspace)
        if len(chosen) == 1 and chosen[0][0] is None:
            ws = str(chosen[0][1])
        else:
            ws_named = {name: str(path) for name, path in chosen}
            if len(ws_named) != len(chosen):
                die(2, "every --workspace needs a name of its own")
    # H.4: every host path to be mounted is what was recorded, or, for a launch
    # choice, what it resolves to now; checked here and again before the launch.
    workspaces = [ws] if ws else list(ws_named.values())
    wiring = _read_llm_wiring(cdir)
    mount_sources = (record["mountSources"] if record
                     else _resolved_mount_sources(wiring["mounts"]))
    checked = [(path, path) for path in workspaces]
    checked += [(source, mount_sources[source])
                for source in map(mount_host_source, wiring["mounts"])
                if source and mount_source_is_path(source)]
    wanted = (args.allow_docker if args.allow_docker is not None
              else (read_docker_access(cdir) or {}).get("allow_docker"))
    problem = _path_problem(run_id, checked,
                            [proxy_socket_dir(run_id)] if wanted else [])
    if problem:
        die(2, f"ralphctl resume: {problem} -- nothing was changed")
    docker_reap = _resume_docker_reap(getattr(args, "docker_reap", None), cdir)
    # A.4, last in step 1: with docker access (issue #297: the recorded one
    # unless a flag says otherwise), the socket, then the image
    allow_docker, docker_src = _resolve_resume_docker_access(args, cdir)
    proxied = False
    if allow_docker:
        _validated_docker_sock(docker_src, cdir)
        if undecided:  # whether the recorded image is gone is not known
            die(2, f"{undecided[0]} -- nothing was changed")
        ref = _resume_image_to_check(found_image, job)
        proxied = ref is None or _check_proxy_image(
            run_id, ref, prefix, docker_reap, resuming=args)
    return ResumePlan(
        job_container=job_container, record=record, job=job,
        image=found_image, ws=ws, ws_named=ws_named, wiring=wiring,
        mount_sources=mount_sources, checked=checked,
        allow_docker=allow_docker, docker_src=docker_src,
        docker_reap=docker_reap, proxied=proxied)


def _resume_container(args, launches, plan: ResumePlan) -> tuple[str, bool]:
    """H.2's steps 2 to 4 of a resume that step 1 let through, to its output:
    the new container's id, and whether its endpoint record was written."""
    run_id = args.run_id
    rdir = run_root(run_id)
    cdir = config_root(run_id)
    job_container, record, wiring = plan.job_container, plan.record, plan.wiring
    ws, ws_named, mount_sources = plan.ws, plan.ws_named, plan.mount_sources
    allow_docker, docker_src = plan.allow_docker, plan.docker_src
    prefix, name = job_container.prefix, job_container.name
    workspaces = [ws] if ws else list(ws_named.values())
    job_path, job = cdir / "job.yaml", dict(plan.job)
    docker_reap = plan.docker_reap
    _warn_of_ignored_settings(
        args, configs=(job,), prompt_dirs=(cdir,),
        env=[*_read_extra_env_wiring(cdir), *wiring["env"]])

    if args.iterations:
        _apply_iterations_topup(job, args.iterations,
                                 _effective_budget_base(job, rdir))
    if args.approaches:
        _apply_approaches_topup(job, args.approaches)
    if args.timeout:
        _apply_job_timeout_topup(job, args.timeout)
    if args.iteration_timeout:
        _apply_iteration_timeout_topup(job, args.iteration_timeout)
    if getattr(args, "rate_limit_wait", None):
        _apply_rate_limit_wait_topup(job, args.rate_limit_wait)
    budget_keys = [key for given, key in (
        (args.iterations, "iterations"), (args.approaches, "max_approaches"),
        (args.timeout, "job_timeout_s"),
        (args.iteration_timeout, "iteration_timeout_s"),
        (getattr(args, "rate_limit_wait", None), "rate_limit_max_wait_s"))
        if given]
    _record_budget_change(job, "resume", budget_keys)
    if budget_keys:
        _write_job_yaml(job_path, job)
    # v0.36 requirement G.2: an `exhausted` run resumes only with a top-up
    # of the budget it ran out of. Checked AFTER the write above, so any
    # OTHER top-up passed alongside is still applied (the next resume then
    # needs only the named one).
    refusal = _exhausted_resume_refusal(
        run_id, read_run_json(rdir, "status.json", {}) or {}, args)
    if refusal:
        die(2, f"resume refused -- {refusal}")
    # PRD A.1: the old endpoint record goes before the old container does, and
    # before the next `docker run`: it must not outlive what it names.
    try:
        (cdir / ENDPOINT_FILE).unlink(missing_ok=True)
    except OSError as exc:
        die(2, f"ralphctl resume: the old endpoint record cannot be removed: {exc} "
               "-- no container was started")
    record_adopted_container(run_id, job_container)
    if job_container.id is not None:
        # exited/stopped container occupying the name -- `docker run --name`
        # refuses to reuse a name already in use by any container.
        removal = sh([DOCKER, "rm", "-f", job_container.id])
        if removal.returncode != 0 and not _is_missing_container_answer(
                removal.stderr, job_container.id):
            die(1, f"could not remove the old container {name}: "
                   f"{removal.stderr.strip()} -- no container was started")
    # `--image` on resume pins as always; with no flag, reproduce the image this
    # run started on (task 036, H4). Only when that image is gone, or, without
    # an intact record, when the choice is `--default-image`, is the
    # `base_image` recipe it started with (task 035) rebuilt (H.3).
    resolved_image = plan.image
    if resolved_image is None:
        if record is not None:
            print("ralphctl: warning: " + IMAGE_RECORDED_GONE_NOTICE.format(
                ref=record["image"]["image"]), file=sys.stderr)
        resolved_image = _resume_job_image(job)
    args.image = resolved_image["image"]

    port = args.port or free_port()
    mounts = ["-v", f"{rdir}:/run/ralphd", "-v", f"{cdir}:/config:ro"]
    # Task 020 (E.4): reproduce the same bind on every `resume` -- a run dir
    # created before this task self-heals (the directory is created/mode-
    # fixed unconditionally by `_bind_run_secrets_mount`, never assumed to
    # already exist or be 0700).
    _bind_run_secrets_mount(run_id, mounts)
    # Task 004 (requirement B, #202): reproduce the record mount on every
    # `resume` too -- this is the directory that carries the authoritative
    # task record ACROSS the fresh container, and a run dir predating this
    # task self-heals on its first resume (the mount is created/mode-fixed
    # unconditionally, and `privsep.migrate_task_record()` lifts the old
    # in-run-dir record into it before anything reads tasks.json).
    _bind_task_record_mount(run_id, mounts)
    if ws:
        mounts += ["-v", f"{ws}:/workspace"]
    for ws_name, path in ws_named.items():
        mounts += ["-v", f"{path}:/workspace/{ws_name}"]

    env_args: list[str] = []
    # Task 003 (requirement A.5, #201): heal an older run dir (which wrote
    # `.api-token`/`.control-token` straight into `rdir`, agent-readable)
    # before reading either value back -- so the values below always come
    # from `control_creds_dir`, and the exposed originals never survive a
    # resume onto this build. A run with a launch record never had such files
    # (H.1): what the run directory holds under their names is the job's.
    if record is None:
        _migrate_legacy_control_creds(run_id, rdir)
    ccdir = control_creds_dir(run_id)
    token_file = ccdir / ".api-token"
    if token_file.exists():
        env_args += ["-e", f"RALPHD_API_TOKEN={token_file.read_text().strip()}"]
    # Task 004: `.control-token` was provisioned unconditionally at `start`
    # (or, for a run dir predating task 004, is simply absent -- an older
    # run resumes with the mutating gate open, exactly as it always was;
    # `resume` never retrofits a boundary the run did not start with).
    control_file = ccdir / ".control-token"
    if control_file.exists():
        env_args += ["-e", f"RALPHD_CONTROL_TOKEN={control_file.read_text().strip()}"]

    # Reproduce the exact `--llm` wiring (env vars + extra mounts) resolved
    # at `start` time (task 058, operator steering 018) -- never re-derived
    # from the resuming shell's own (possibly absent/different) environment.
    for k, v in wiring["env"].items():
        env_args += ["-e", f"{k}={v}"]
    for m in wiring["mounts"]:
        mounts += ["-v", m]

    # `--llm-header` on resume (task 045, #177): with no flag, the headers
    # persisted at `start` time are already baked into
    # `<cdir>/pi/models.json` (which `resume` never recreates -- the config
    # dir survives every resume untouched) so they reproduce for free, the
    # same way `<cdir>`'s other host-only files do. A flag here OVERRIDES:
    # resolve it on this resuming host, merge it over the persisted
    # `headers` map (flag wins a same-named header, any other persisted
    # header is kept -- the same rule `merge_headers_into_pi_config` already
    # applies at `start`), re-merge into the persisted `pi/models.json` (if
    # any -- a run started `--llm none` has none to merge into), and
    # re-persist the new effective map so a LATER resume with no flag
    # reproduces THIS resume's headers, not the original start's.
    if args.llm_header:
        new_ref_names: set[str] = set()
        try:
            new_headers = llm_profiles.resolve_header_specs(
                args.llm_header, ref_names=new_ref_names)
        except llm_profiles.HeaderError as e:
            die(2, f"ralphctl resume: {e}")
        models_json_path = cdir / "pi" / "models.json"
        if models_json_path.is_file():
            doc = _read_json(models_json_path)
            if doc:
                llm_profiles.merge_headers_into_pi_config(doc, new_headers)
                models_json_path.write_text(json.dumps(doc, indent=1))
                os.chmod(models_json_path, 0o600)
        effective_headers = {**wiring["headers"], **new_headers}
        # Task 047 (#177): the ref-name set follows the SAME last-one-wins
        # rule the headers themselves do -- a name this resume's flag set
        # literally is no longer ref-derived even if the persisted `start`
        # wiring had it flagged as one, and a name this resume's flag left
        # untouched keeps whatever the persisted wiring already said.
        effective_ref_names = (wiring["headerRefNames"] - set(new_headers)) | new_ref_names
        _write_llm_wiring(cdir, wiring["mode"], wiring["env"], wiring["mounts"],
                          effective_headers, effective_ref_names,
                          wiring["builtinProviders"], wiring["providers"],
                          wiring["models"], wiring["anthropicCompatible"])

    # Reproduce the resolved --forward-env/--llm-env/--env pairs from
    # `start` time (task 001) in the same order/precedence, never re-read
    # from this resuming shell's own (possibly absent/different) env.
    for entry in _without_reserved_env(_read_extra_env_wiring(cdir)):
        env_args += ["-e", entry]

    docker_args: list[str] = []
    _job_identity_args(run_id, prefix, docker_args, env_args)
    # --network on resume overrides; otherwise reuse what start recorded so a
    # resumed job keeps the same connectivity its PRD was written against.
    network = args.network or (record["network"] if record else None)
    port_args = _network_args(network, args.api_bind, port,
                              docker_args, env_args)
    if allow_docker:
        _d, _e = _docker_access_args(rdir, run_id, ws, ws_named,
                                     source=docker_src, cdir=cdir,
                                     proxy=plan.proxied, docker_reap=docker_reap)
        docker_args += _d
        env_args += _e
        if docker_src == "recorded":
            _set_by = (read_docker_access(cdir) or {}).get("setBy") or "start"
            print(f"ralphctl: docker access: on (recorded at {_set_by}; pass "
                  "--no-allow-docker to drop it)", file=sys.stderr)
    elif docker_src == "flag" and (read_docker_access(cdir) or {}).get("allow_docker"):
        print("ralphctl: docker access dropped (--no-allow-docker); recorded, "
              "later resumes keep it dropped", file=sys.stderr)
    if ws_named:
        env_args += ["-e", f"RALPHD_WORKSPACES={','.join(ws_named)}"]

    cmd = [DOCKER, "run", "-d", "--name", name, "--init", "--ulimit", "core=0", *port_args,
           *docker_args, *mounts, *env_args, args.image]
    # H.2: what this resume runs, written once the container is up. A record
    # that could not be read back is refused before `docker run`. Without one
    # before (H.4), the wiring's sources are recorded anew, as step 1 resolved
    # them.
    launch = _launch_record(
        run_id, workspace=ws, workspaces=ws_named,
        image={**resolved_image, "imageId": None}, network=network,
        mount_sources=mount_sources)
    try:
        check_launch_record(cdir, run_id, launch)
    except LaunchRecordError as exc:
        die(2, f"the launch record cannot be written: {exc}")
    if plan.proxied:
        _replace_proxy_socket_dir(run_id, True)
    # H.2 step 3: the paths once more. What step 2 did stays.
    problem = _path_problem(run_id, plan.checked,
                            [proxy_socket_dir(run_id)] if plan.proxied else [])
    if problem:
        die(2, f"ralphctl resume: {problem} -- no container was started and the "
               "launch record was not written")
    _warn_of_reachable_records(run_id, workspaces, wiring["mounts"])
    # read before the engine starts and writes: where this launch's part of
    # the record begins, kept for a callback registered later
    record_offset = callbacks_reader.record_size(rdir)
    launches.add(record_offset)
    res, port, cid = _run_job_container(cmd, port, args.api_bind,
                                        bool(args.port))
    if res.returncode != 0:
        launches.take_back()
        die(1, f"docker run failed: {res.stderr.strip()}")
    _end_operator_stop(run_id)
    # H.2 step 4: the callbacks' container and release before the id goes into
    # `namespace.json`; then the prefix before `docker_reap`, as at `start`.
    launches.container(res.stdout.strip())
    launches.release()
    write_run_namespace(cdir, prefix, cid)
    recorded = _record_endpoint(cdir, run_id, cid, args.api_bind, port)
    write_docker_reap(cdir, docker_reap, "resume")
    # Only an explicit flag re-records (and only once the container is up,
    # so a failed resume never flips it); a bare resume leaves the record --
    # or a legacy run's absence of one -- exactly as it was.
    if getattr(args, "allow_docker", None) is not None:
        _write_docker_access_setting(cdir, args.allow_docker, "resume")
    container = res.stdout.strip()
    meta = {"runId": run_id, "container": container, "port": port,
            "apiUrl": f"http://{args.api_bind}:{port}",
            "image": args.image,
            **_image_record_fields(resolved_image, container),
            "startedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    if network:
        meta["network"] = network
    if ws:
        meta["workspace"] = ws
    elif ws_named:
        meta["workspaces"] = ws_named
    launch["image"]["imageId"] = meta.get("imageId")
    _write_observed_launch_record(cdir, run_id, launch,
                                  "the launch record was not updated")
    # not part of what the command prints
    write_in_run_dir(rdir, "host.json",
                     json.dumps({**meta, "recordOffset": record_offset}, indent=2))
    _say_callbacks_down(launches.ensure_process())
    out(args, meta,
        f"{run_id} resumed\n  container: {container[:12]}\n  api: {meta['apiUrl']}")
    return container, recorded


# ---------------------------------------------------------------- observation
# Task 055 (#9): `ralphctl runs` sorting, kept deliberately in lockstep with
# the hub run list's `RUN_COLUMNS` / `sortRuns` (cli/web/app.js, task 054) --
# same key names, same lifecycle orders, same missing-value and tie-break
# rules -- so an operator who sorts the table in the browser and then types
# `ralphctl runs --sort <key>` gets the same order, not a second dialect.
RUN_STATE_ORDER = ["starting", "running", "paused", "finishing", "exhausted", "awaiting_input",
                  "succeeded", "failed", "aborted"]
RUN_VERDICT_ORDER = ["", "unverified", "verified", "verified-with-residuals"]
# Keys whose *natural* first direction is descending (biggest/newest first),
# mirroring app.js `toggleRunSort`'s first-click rule. `--reverse` flips
# whichever direction the key starts with.
RUN_SORT_DESC_KEYS = ("startedAt", "iterationsUsed", "approach")


def _lifecycle_rank(order: list[str], value) -> int:
    """Position of a state/verdict in lifecycle order; an unrecognised value
    sorts after every known one instead of scrambling the order (mirrors
    app.js `lifecycleRank`)."""
    v = "" if value is None else str(value).lower()
    return order.index(v) if v in order else len(order)


def _num_or_none(v):
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _epoch_or_none(ts):
    if not ts:
        return None
    try:
        return parse_utc(str(ts))
    except (ValueError, TypeError):
        return None


def _task_ratio(row: dict):
    """Task 014 (#21): a run row's task progress as a fraction of one
    (`tasksCompleted / tasksTotal`), or None when there is no plan to have
    progress through -- mirrors app.js `taskRatio`.

    Sorting on the ratio (not on the rendered `5/7`, not on the bare
    numerator) is what makes `5/7` outrank `100/250`; `None` means "no plan",
    which `_cmp_run_values` puts after every run that has one instead of
    treating it as 0% done.
    """
    total = _num_or_none(row.get("tasksTotal"))
    completed = _num_or_none(row.get("tasksCompleted"))
    if total is None or total <= 0:
        return None
    return (0.0 if completed is None else completed) / total


# key -> sort value extracted from the RAW row values, never the rendered
# cell text (`iterationsUsed`, not the "17/250" string; the epoch instant,
# not the ISO characters).
RUN_SORT_KEYS: dict = {
    "runId": lambda r: str(r.get("runId") or ""),
    "state": lambda r: _lifecycle_rank(RUN_STATE_ORDER, r.get("state")),
    "verdict": lambda r: _lifecycle_rank(RUN_VERDICT_ORDER, r.get("verdict")),
    "phase": lambda r: str(r.get("phase") or ""),
    "approach": lambda r: _num_or_none(r.get("approach")),
    # Task 014 (#21): the hub's TASKS column sorts on the completion RATIO
    # (`5/7` outranks `100/250`; a plan-less run has no ratio at all, so it
    # sorts last ascending) -- and the sort dialect is shared, so the key
    # exists here too, computed the same way. `cmd_runs` starts carrying the
    # raw counts in task 015; until then every row's value is None, which the
    # missing-value rule below already handles.
    "tasks": lambda r: _task_ratio(r),
    # Task 011 (#296): the hub's COST column sorts on the raw number; a run
    # whose cost is unknown has None, which sorts last ascending.
    "cost": lambda r: _num_or_none(r.get("costUSD")),
    "iterationsUsed": lambda r: _num_or_none(r.get("iterationsUsed")),
    "startedAt": lambda r: _epoch_or_none(r.get("startedAt")),
}
RUN_SORT_DEFAULT = "startedAt"


def _cmp_run_values(a, b) -> int:
    """app.js `cmpValues`: missing values (no startedAt, no approach yet)
    compare *after* present ones rather than pretending to be 0/""."""
    a_missing = a is None or a == ""
    b_missing = b is None or b == ""
    if a_missing or b_missing:
        return 0 if a_missing and b_missing else (1 if a_missing else -1)
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return -1 if a < b else (1 if a > b else 0)
    a, b = str(a), str(b)
    return -1 if a < b else (1 if a > b else 0)


def sort_run_rows(rows: list[dict], key: str | None = None,
                  reverse: bool = False) -> list[dict]:
    """Order run rows exactly the way the hub table does for the same key.

    Default `startedAt` descending -- newest first, which is what an operator
    coming back to a machine wants, not run-id alphabetical.
    """
    key = key or RUN_SORT_DEFAULT
    value = RUN_SORT_KEYS.get(key, RUN_SORT_KEYS[RUN_SORT_DEFAULT])
    direction = -1 if key in RUN_SORT_DESC_KEYS else 1
    if reverse:
        direction = -direction

    def compare(x, y):
        r = _cmp_run_values(value(x), value(y))
        if r:
            return r * direction
        # Deterministic tie-break (app.js does the same) so repeated calls
        # never reshuffle equal rows.
        return _cmp_run_values(str(x.get("runId") or ""), str(y.get("runId") or ""))

    return sorted(rows, key=functools.cmp_to_key(compare))


def cmd_runs(args):
    rows = []
    runs_dir = registry() / "runs"
    if runs_dir.is_dir():
        for d in sorted(runs_dir.iterdir()):
            status = read_run_json(d, "status.json", {})
            if args.state and status.get("state") != args.state:
                continue
            used = status.get("iterationsUsed", 0)
            waits = _waiting_list(d.name, status)
            rows.append({"runId": d.name, "state": status.get("state"),
                         # PRD v0.46 R4.6: how much waits for the supervisor,
                         # and why; `ralphctl status <run>` has the entries
                         "waiting": len(waits),
                         "waitingReasons": list(dict.fromkeys(
                             e["reason"] for e in waits)),
                         "verdict": status.get("verdict"),
                         "phase": status.get("phase"),
                         # Task 017 (PRD requirement A.7, #224): the SAME
                         # marker text the hub run list renders
                         # (`ui_server.run_list`/`app.js`) for a run parked
                         # with `pauseReason: "operator_input_needed"` --
                         # the one `pauseReason` an operator cannot resolve
                         # by waiting or editing `tasks.json` alone; it
                         # needs a ruling read in. `pauseReason` itself
                         # rides along raw for a machine consumer;
                         # `pauseMarker` is `""` for every other reason
                         # (including every OTHER `paused` run).
                         "pauseReason": status.get("pauseReason"),
                         # v0.36 requirement G: the budget an `exhausted`
                         # hold ran out of (null for every other state) and
                         # the `exhausted (<budget>)` text both surfaces show.
                         "exhaustedBudget": exhausted_budget_of(status),
                         "stateDisplay": format_state_display(status),
                         # Task 005 (#269): the in-memory
                         # `rejected_incurable` hold gets its own marker
                         # too (`state.escalation_pause_markers`), the same
                         # spelling the hub row carries.
                         "pauseMarker": escalation_pause_markers(
                             d, status)["pauseMarker"],
                         "approach": status.get("approach"),
                         # Task 007 (#16): BOTH numbers in --json (raw, for
                         # sorting and machine consumers) next to the human
                         # `n/m` string; an absent field is an explicit null
                         # ("limit unknown"), never the live config guessed in.
                         "maxApproaches": status.get("maxApproaches"),
                         "approachDisplay": format_approach(
                             status.get("approach"),
                             status.get("maxApproaches")),
                         "iterationsUsed": used,
                         "iterationsBudget": status.get("iterationsBudget"),
                         "iterations": f"{used}"
                                       f"/{status.get('iterationsBudget', '?')}",
                         "startedAt": status.get("startedAt"),
                         # Task 011 (#296): `costDisplay` (the run header's
                         # total string) and the raw `costUSD` that
                         # `--sort cost` compares, from status.json alone.
                         **run_cost_fields(status),
                         # Task 015 (#21): the same TASKS fields the hub's run
                         # list carries, built by the same
                         # `TasksRead.row_fields` -- raw counts (what `--sort
                         # tasks` compares and what a machine consumer wants),
                         # `tasksDisplay`/`tasksColumn` rendered by the
                         # engine's formatters, `tasksTrouble` in `ralphctl
                         # status`' exact wording, plus task 002's
                         # `tasksStale`/`tasksSource`.
                         #
                         # ONE local hardened read per listed row -- after the
                         # `--state` filter, so a filtered-out run costs
                         # nothing -- with `persist=False`, because the CLI is
                         # a viewer and must not leave a last-good cache in
                         # somebody else's run dir (`ui_server._row_tasks`
                         # reads exactly the same way).
                         **read_tasks_doc(d, persist=False).row_fields})
    # One ordering for both surfaces: --json is the human table's rows in the
    # same sequence, so a script and a reader never disagree about "first".
    rows = sort_run_rows(rows, getattr(args, "sort", None),
                         bool(getattr(args, "reverse", False)))
    for row in rows:
        _say_prefix_problem(row["runId"])
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        fmt = ("{runId:<24} {state:<10} {verdict:<10} {phase:<9} {approach:<8} "
               "{tasks:<12} {iterations:<7} {startedAt:<25} {cost}{waiting}")
        print(fmt.format(runId="RUN", state="STATE", verdict="VERDICT",
                         phase="PHASE", approach="APPROACH", tasks="TASKS",
                         iterations="ITER", startedAt="STARTED",
                         cost="COST", waiting=" WAITING" if any(
                             r["waiting"] for r in rows) else ""))
        for r in rows:
            state_display = str(r["stateDisplay"])
            if r.get("pauseMarker"):
                state_display = f"{state_display} {r['pauseMarker']}"
            print(fmt.format(
                runId=str(r["runId"]), state=state_display,
                verdict=str(r["verdict"]), phase=str(r["phase"]),
                # Task 007 (#16): the rendered `n/m` (blank for a run with no
                # approach yet) -- the raw number stays in --json and is what
                # `--sort approach` compares, exactly like `iterationsUsed`
                # vs the "7/250" string.
                approach=str(r["approachDisplay"]),
                # Task 015 (#21): `5/7`, blank for a run with no plan (never
                # `0/0`), plus the trouble marker when a task is
                # validation-failed/in-progress and `stale` when the fraction
                # came from the last-good payload -- the hub cell's text,
                # flattened by `format_task_column`. The flag SENTENCES do not
                # fit a column: they are in `--json`'s `tasksTrouble` and in
                # `ralphctl status <run>`'s summary, verbatim.
                tasks=str(r["tasksColumn"]),
                iterations=str(r["iterations"]),
                # Task 048 (#4)'s shared absolute formatter for the human
                # column; --json keeps the raw ISO value for sorting/consumers.
                startedAt=format_local_time(r["startedAt"]),
                # Task 011 (#296): the run header's total string, blank for
                # a run with no usage.
                cost=str(r["costDisplay"]),
                waiting=f" {r['waiting']} ({', '.join(r['waitingReasons'])})"
                if r["waiting"] else ""))


def _format_reason_lines(reason) -> list[str]:
    """Task 003: human `reason:` line(s) for status.json's `reason` field --
    wrapped readably across a few lines rather than one giant line, and
    simply omitted (empty list) when there is no reason to show (still
    running, or a terminal state that never set one)."""
    if not reason:
        return []
    text = str(reason)
    wrapped = textwrap.wrap(text, width=76) or [text]
    lines = [f"reason:    {wrapped[0]}"]
    lines.extend(f"           {extra}" for extra in wrapped[1:])
    return lines


def _format_deadline_beat_verdict_lines(deadline_beat_verdict) -> list[str]:
    """Task 007 (#72): the `deadline:` line for the one terminal write task
    006's `_deadline_beat_verdict_patch()` produces -- every task in the
    record was completed, the worker's own `COMPLETE` was already honoured,
    and the deadline took the last review attempt before it could ever
    render a verdict. `state`/`verdict` above still print the ordinary
    `failed` / `unverified` (that ruling stays the review hat's alone to
    grant -- this task does not touch it), so without a line naming the
    marker this run reads on screen exactly like any other failure. This is
    the line that tells a human reader apart: it names the deadline, the
    moment `COMPLETE` was honoured, and says in so many words that the
    ending is not a judgement on the work.

    Nothing at all unless status.json actually carries the
    `deadlineBeatVerdict` object -- absent for every other terminal shape,
    including an ordinary failed run and a genuinely rejected approach that
    happens to look similar on disk (task 006's own docstring names why that
    one is deliberately excluded upstream).
    """
    if not deadline_beat_verdict or not isinstance(deadline_beat_verdict, dict):
        return []
    deadline = deadline_beat_verdict.get("deadline")
    honoured = deadline_beat_verdict.get("completeHonouredAt")
    text = (
        "the clock beat the verdict, not the work (#72): every task was "
        f"completed and COMPLETE was honoured at {honoured}, but the "
        f"deadline ({deadline}) took the last review attempt before it "
        "could ever render one -- this is not a failure judgement."
    )
    wrapped = textwrap.wrap(text, width=76) or [text]
    lines = [f"deadline:  {wrapped[0]}"]
    lines.extend(f"           {extra}" for extra in wrapped[1:])
    return lines


def _format_provisional_verdict_lines(provisional_verdict) -> list[str]:
    """Task 026 (PRD requirement H.2/H.3, #264): the `provisional:` line
    for status.json's `provisionalVerdict` object -- the run concluded
    decisively on review's early-verdict checkpoint (task 025) instead of
    holding with a null verdict, because `iteration_timeout_s` took every
    remaining chance to ask review again. `state`/`verdict` above already
    print the checkpoint's own verdict (`succeeded`/`verified` or
    `failed`/`rejected`) -- this line is what tells an operator apart, on
    screen, that the verdict never got its refinement pass, and names what
    that refinement would have covered, reading the explicit
    `provisional` field directly rather than making them compare
    `recordedAt` against `ended` by hand.

    Nothing at all unless status.json actually carries the
    `provisionalVerdict` object with `provisional` true -- absent for
    every ordinary, fully-refined terminal verdict.
    """
    if not provisional_verdict or not isinstance(provisional_verdict, dict):
        return []
    if not provisional_verdict.get("provisional"):
        return []
    verdict = provisional_verdict.get("verdict")
    recorded_at = provisional_verdict.get("recordedAt")
    scope = provisional_verdict.get("refinementScope") or "further refinement"
    text = (
        f"the recorded verdict ({verdict}) is PROVISIONAL (#264): review "
        f"recorded it early (at {recorded_at}) and never got to refine it "
        f"-- {scope}."
    )
    wrapped = textwrap.wrap(text, width=76) or [text]
    lines = [f"provisional: {wrapped[0]}"]
    lines.extend(f"             {extra}" for extra in wrapped[1:])
    return lines


_GATE_REJECTION_ENDING_WORDING = {
    GATE_REJECTION_ENDING_MERITS:
        "rejected on the merits (no curable path)",
    GATE_REJECTION_ENDING_CURE_TAKEN:
        "rejected, cure path taken",
    GATE_REJECTION_ENDING_CURE_UNAVAILABLE:
        "rejected, cure path unavailable (cure-pass budget exhausted)",
    GATE_REJECTION_ENDING_NO_VERDICT:
        "no verdict (output truncated)",
}


def _format_gate_rejection_ending_lines(ending) -> list[str]:
    """Task 004 (PRD requirement A.4, #192): the `gate:` line naming which
    of the three endings the peer verdict gate's most recent rejection was
    -- `state.GATE_REJECTION_ENDING_*`, written to status.json's
    `gateRejectionEnding` by `LoopSupervisor._step_verdict_gate`
    (`_gate_rejection_ending`). A.1-A.3 gave the engine a cure path for a
    curable gate rejection and a bounded budget for it; without this line
    an operator staring at `ralphctl status` still could not tell 'rejected
    on the merits' (no curable path existed), 'rejected, cure path taken'
    (the run is mid-cure, or was cured before ending some other way) and
    'rejected, cure path unavailable (budget exhausted)' (curable, but the
    run's own cure-pass ceiling was already spent) apart -- the exact
    ambiguity v0.20's #192 left unresolved.

    Nothing at all for a run whose status.json carries no
    `gateRejectionEnding` at all (every run before this task, any run that
    never took the peer gate to a rejection, and any run with the gate
    disabled) -- their rendered output is byte-identical to before this
    task, the same discipline `_format_deadline_beat_verdict_lines` and
    `_format_termination_lines` already keep for their own markers. An
    unrecognised value (a hand-edited or future-schema status.json) also
    renders nothing, rather than a line that might mislabel it.
    """
    wording = _GATE_REJECTION_ENDING_WORDING.get(ending)
    if not wording:
        return []
    return [f"gate:      {wording}"]


def _format_termination_lines(termination) -> list[str]:
    """Task 015 (#46): the `termination:` line(s) for a run a signal ended with
    no operator behind it -- the class, and the last tool call before the
    signal as evidence.

    Nothing at all for every other run, so their human output is byte-identical
    to before: an *operator* abort needs no line here (its `reason:` already
    says `aborted by operator` and the operator is the one who asked), and a
    run with no `termination` record was never told to stop. The one case this
    exists for is the one `reason: signal 15` used to answer with nothing.
    """
    if not isinstance(termination, dict):
        return []
    if termination.get("class") != TERMINATION_CLASS_SELF:
        return []
    sig = termination.get("signal")
    head = (f"self-inflicted (signal {sig})" if sig else "self-inflicted")
    lines = [(f"termination: {head} — no operator abort was recorded; "
              "eligible for auto-resume")]
    detail = format_last_tool_call(termination.get("evidence"))
    if detail:
        wrapped = textwrap.wrap(detail, width=64) or [detail]
        lines.extend(f"             {part}" for part in wrapped)
    return lines


def _format_reflect_lines(reflect) -> list[str]:
    """Task 020 (#5): the `reflection:` line(s) for a run whose post-terminal
    `reflect` iteration failed -- e.g.
    `reflection: failed (Connection error.)`.

    Returns an empty list unless status.json's `reflect` verdict (task 019,
    see docs/api.md) actually records a failure: a successful reflection is
    already visible as `artifacts/reflection/report.md`, and `reflect: null`
    (reflect disabled, or the phase has not ended yet) has nothing to say --
    so every run that is not a *failed* reflection keeps the exact output it
    had before this line existed.

    A failed reflection never changes the run's state/verdict/reason (the job
    is over by the time reflect runs), which is precisely why it needs its own
    line: otherwise the only trace is artifacts/reflection/FAILED.md, and from
    the outside the run dir looks like reflect had never been enabled.

    Task 016 (#47) adds the third shape: `ok: null` with a `skipped` reason --
    the engine was signalled, so the phase was never attempted (or was cut
    short by the teardown) and no failure was manufactured for it. That prints
    `reflection: not attempted (<why>)` / `not completed (<why>)`; `ok: false`
    still prints `failed (...)`, and `ok: true` / null-without-a-reason still
    print nothing at all.
    """
    if not isinstance(reflect, dict):
        return []
    # Task 016 (#47): the engine was signalled, so there is no verdict and the
    # reflection is not to blame -- `ok: null` with a `skipped` reason. Without
    # a line of its own this run looks exactly like `reflect: false` (the
    # failure mode the failed-reflection line above exists to fix), because
    # every other trace of the phase is a FAILED.md the engine correctly did
    # not write.
    if reflect.get("ok") is None and str(reflect.get("skipped") or "").strip():
        head = "not completed" if reflect.get("attempted") else "not attempted"
        return _reflect_wrapped(f"{head} ({str(reflect['skipped']).strip()})")
    if reflect.get("ok") is not False:
        return []
    error = str(reflect.get("error") or "").strip() or "reason not recorded"
    return _reflect_wrapped(f"failed ({error})")


def _reflect_wrapped(text: str) -> list[str]:
    """`reflection: <text>`, wrapped and hanging-indented (task 020, #5)."""
    wrapped = textwrap.wrap(text, width=76) or [text]
    lines = [f"reflection: {wrapped[0]}"]
    lines.extend(f"            {extra}" for extra in wrapped[1:])
    return lines


def _format_auto_resume_lines(auto_resume) -> list[str]:
    """Task 028 (#8): the `auto-resume:` line(s) for a run whose automatic
    recovery gave up -- a crash loop that `doctor --fix` has stopped trying
    to fix is otherwise completely invisible (the run just sits there
    recorded `running` with no container and nothing ever happens again).

    Nothing at all unless the guard actually gave up: a run with a couple of
    recorded attempts is still being recovered, and a run that never needed
    recovery has no record, so every other run's human output is unchanged.
    """
    if not isinstance(auto_resume, dict) or not auto_resume.get("gaveUp"):
        return []
    reason = str(auto_resume.get("reason") or "").strip() or (
        f"gave up after {auto_resume.get('attempts')} attempts")
    wrapped = textwrap.wrap(reason, width=64) or [reason]
    lines = [f"auto-resume: {wrapped[0]}"]
    lines.extend(f"             {extra}" for extra in wrapped[1:])
    return lines


def _countdown_to(ts) -> str:
    """Human countdown to a published wall-clock timestamp (task 013, #5):
    'in 58s (2026-08-18T09:15:02Z)'. Degrades gracefully -- 'due now' once
    the moment has passed (or when it is missing), and a bare 'at <ts>' for a
    timestamp that is not in the engine's utcnow() format -- a status line
    must never be the thing that crashes `ralphctl status`."""
    if not ts:
        return "due now"
    try:
        remaining = parse_utc(str(ts)) - time.time()
    except (ValueError, TypeError):
        return f"at {ts}"
    if remaining <= 0:
        return "due now"
    return f"in {format_duration(remaining)} (at {ts})"


def _format_rate_limit_wait_lines(status: dict) -> list[str]:
    """v0.30 F.2: the `waiting:` line for a run sitting in a rate-limit wait
    (status.json `rateLimitWait`), worded by
    `state.format_rate_limit_wait_line`. Empty when there is no such wait."""
    line = format_rate_limit_wait_line(status.get("rateLimitWait"))
    return [line] if line else []


def _format_degraded_lines(status: dict) -> list[str]:
    """Task 013 (#5): the `degraded:` line(s) for a run sitting out an infra
    outage, so `ralphctl status` says *why nothing is happening* instead of
    showing a run that merely looks stuck at `state: running`.

    Returns an empty list for a healthy run (`health` absent or "ok"), which
    keeps the human output of every non-degraded run byte-identical to what
    it was before this line existed.

    Two degraded shapes exist (see docs/api.md's `health`/`infraWait`):
    `infraWait` is populated only while a backoff wait is actually pending;
    between two waits the retry attempt itself is running, `infraWait` is
    back to `null` and `health` is still "degraded" (the outage episode is
    not over until an iteration reaches the model again). Both are reported.
    """
    if (status.get("health") or "ok") != "degraded":
        return []
    wait = status.get("infraWait")
    if not isinstance(wait, dict):
        # Task 050 (requirement J.1, #136/#134): a run that reached this
        # state because it TERMINATED on the repeated-ingestion-signature
        # path (task 007, requirement B.3) also carries `health: degraded`
        # -- set once, at replan time, and never cleared, because the run
        # never ran another iteration to clear it -- but it is not "between
        # retry attempts" at all; it is over. `state` in `TERMINAL_STATES`
        # is the distinguishing signal (a genuine infra-outage episode
        # between waits is always `running`/`starting`/`finishing`, never
        # terminal), and `reason` is the terminal note `_finish` already
        # wrote (the ingestion-repeat branch's own `_terminal_reason_note`,
        # quoted verbatim) -- so a terminal degraded run quotes ITS OWN
        # terminal reason instead of the generic outage sentence that would
        # otherwise misreport a finished run as still stuck in an episode.
        if status.get("state") in TERMINAL_STATES:
            reason = str(status.get("reason") or "").strip()
            if reason:
                wrapped = textwrap.wrap(reason, width=64) or [reason]
                lines = [f"degraded:  {wrapped[0]}"]
                lines.extend(f"           {extra}" for extra in wrapped[1:])
                return lines
            return ["degraded:  run ended degraded (no reason recorded)"]
        # Cure-01-02-2 (v0.24 requirement B.1, #169): `exhausted` is the
        # budget HOLD (v0.36 requirement G) -- resume-eligible, nothing in
        # flight, no retry attempt actually running and no backoff wait
        # pending. It is not in TERMINAL_STATES above (a hold is not an
        # outcome, `exhausted` never joins that tuple) but it must not fall
        # into the generic "a retry attempt is running" sentence below
        # either -- that is exactly the still-working misreading B.1
        # forbids (the same bug cure-01-05 already fixed in app.js's
        # `renderInfraWait`). `reason` is the hold's own note
        # (`_finish_exhausted`, docs/api.md), quoted the same way the
        # terminal branch above quotes its own reason.
        if status.get("state") in (EXHAUSTED_STATE, LEGACY_TIMED_OUT_STATE):
            reason = str(status.get("reason") or "").strip()
            held = format_state_display(status)
            note = (f"held: {held} ({reason})" if reason
                    else f"held: {held} (no reason recorded)")
            wrapped = textwrap.wrap(note, width=64) or [note]
            lines = [f"degraded:  {wrapped[0]}"]
            lines.extend(f"           {extra}" for extra in wrapped[1:])
            return lines
        return [("degraded:  infra outage episode in progress "
                 "(a retry attempt is running, no backoff wait pending)")]
    lines = [(f"degraded:  infra outage: attempt {wait.get('attempt')} "
              f"(phase {wait.get('phase') or '?'}), "
              f"next attempt {_countdown_to(wait.get('nextAttemptAt'))}, "
              f"waited {format_duration(wait.get('waitedS'))} of "
              f"{format_duration(wait.get('budgetS'))} outage budget")]
    error = str(wait.get("error") or "").strip()
    if error:
        wrapped = textwrap.wrap(error, width=69) or [error]
        lines.append(f"           error: {wrapped[0]}")
        lines.extend(f"           {extra}" for extra in wrapped[1:])
    return lines


def _format_container_gone_lines(run_id: str, status: dict, entry: dict,
                                 tty: bool) -> list[str]:
    """Task 022 (#8): the dedicated warning for a run whose recorded state is
    non-terminal but which has no running container -- the zombie condition
    `_dangling_run_entry` owns (the same one doctor and repair report).

    Before this line existed the operator had to join two facts printed lines
    apart -- `state: running` and `(live api: False)` -- and know that the
    combination means "this run died without ever recording a terminal
    state", which reads exactly like a briefly-unreachable healthy run. Said
    once, explicitly, naming the container and the command that diagnoses it
    (`repair` names both the `--set-state` and the `resume` remedy, so status
    does not fork that story).

    Task 021 (#31): the first line words the two dangling shapes apart (gone
    vs exited-but-present, via `_dangling_phrase`) -- an exited container is
    one `docker logs` away from the reason it died, so calling it "gone" would
    send the operator looking for something that is still right there.

    Task 026 (E.4): a third shape reaches here now -- liveness the probe
    could not decide at all, because no docker client is installed. The
    "so this run stopped without recording a terminal state" conclusion
    below is not available for it (nothing was learned about the
    container), so that shape gets its own three lines, in warning yellow
    rather than the alarm red of a diagnosed zombie.
    """
    state = status.get("state")
    if entry.get("liveness") == CONTAINER_LIVENESS_UNKNOWN:
        return [_ansi(tty, "1;33",
                      f"container: {entry['container']} "
                      f"{_dangling_phrase(entry, 'status')}, and"),
                _ansi(tty, "1;33",
                      f"           status.json records state {state!r}: this "
                      f"run may still be going"),
                _ansi(tty, "1;33",
                      "           or may have died -- fix docker access to "
                      "tell which" if _unknown_liveness_unanswered() else
                      "           or may have died -- install a docker "
                      "client to tell which")]
    return [_ansi(tty, "1;31",
                  f"container: {entry['container']} "
                  f"{_dangling_phrase(entry, 'status')} -- status.json still"),
            _ansi(tty, "1;31",
                  f"           records state {state!r}, so this run stopped "
                  f"without recording a terminal"),
            _ansi(tty, "1;31",
                  f"           state; diagnose with `ralphctl repair "
                  f"{run_id}`")]


_TASK_STATUS_LABELS = TASK_STATUS_LABELS  # task 013 (#21): the labels moved to engine/state.py


def _summarize_tasks(tasks: dict) -> str:
    """Task 003: render the /status `tasks` counts dict (e.g.
    {"total": 7, "completed": 7, "pending": 0, ...}, see api.py's
    GET /status) as a short human summary like '7/7 completed' or, when
    not everything is done, '5/7 completed (1 in-progress, 1 pending)' --
    instead of dumping the raw counts dict as JSON.

    Task 013 (#21) moved the renderer itself into `engine/state.py`
    (`format_task_counts`) so the hub's TASKS column and `ralphctl runs` word
    the same counts identically; this stays as the name `cmd_status` and its
    tests already use."""
    return format_task_counts(tasks)


def _format_progress_budget_lines(progress_budget) -> list[str]:
    """Task 014 (#156, requirement A.4): `ralphctl status`'s own rendering
    of status.json's `progressBudget` key (`{taskId, used, budget}`, task
    013) -- a pure formatting helper in the same shape as
    `_format_reason_lines` above, so it is unit-testable without a live
    engine or a run dir.

    Nothing at all for a run that has never recorded a corroborated
    progress claim (the key absent, or not a dict) -- the same "absent,
    not a crash" discipline every other optional status.json field in
    this command follows."""
    if not isinstance(progress_budget, dict) or not progress_budget.get("taskId"):
        return []
    return [f"progress budget: task {progress_budget.get('taskId')}  "
            f"{progress_budget.get('used')}/{progress_budget.get('budget')} "
            "iterations used"]


def _format_token_count(n) -> str:
    n = n or 0
    if n >= 10_000:
        return f"{n / 1000:.0f}k tokens"
    if n >= 1_000:
        return f"{n / 1000:.1f}k tokens"
    return f"{n} tokens"


def _summarize_usage(usage: dict) -> str:
    """Task 003: render the /status `usage` dict (costUSD/totalTokens plus
    a byPhase breakdown, see loop.py's `_accumulate_usage`) as a short
    human summary like '$0.56, 625k tokens (planning $0.10 / worker $0.40
    / review $0.06)' -- instead of dumping the raw usage dict as JSON."""
    if not usage:
        return "(none)"
    # Task 051 (#10): rendered through the one shared `format_cost`, so an
    # unpriced/mixed bucket says `unavailable` instead of claiming `$0.00`.
    # `or "$0.00"` preserves the pre-0.5 rendering for a usage dict that
    # simply has no `costUSD` key (old run dirs) -- unknown-vs-free is a
    # distinction only the markers can make, and they win above.
    summary = (f"{format_cost(usage) or '$0.00'}, "
               f"{_format_token_count(usage.get('totalTokens'))}")
    by_phase = usage.get("byPhase") or {}
    phase_bits = [f"{phase} {format_cost(by_phase[phase]) or '$0.00'}"
                 for phase in ("planning", "worker", "review") if phase in by_phase]
    if phase_bits:
        summary += " (" + " / ".join(phase_bits) + ")"
    return summary


# v0.38 E.2: the run states in which `ralphctl status` looks for containers
# that should no longer be there (terminal outcomes and the exhausted hold).
_SIBLING_WARNING_STATES = (*TERMINAL_STATES, EXHAUSTED_STATE,
                           LEGACY_TIMED_OUT_STATE)


# E.2: where `status` records what a container that died at startup said, the
# first time it sees it, and how much of the log it keeps.
STARTUP_FAILURE_FILE = "startup-failure.json"
_STARTUP_LOG_LINES = 50


def _startup_log_scrubber(run_id: str):
    """The scrub `_startup_status` applies to a dead container's whole log
    text (E.2): the run's own secret map (`job_yaml_secrets` over the run's
    config dir) through the existing `scrub_text`, on the unsplit text so a
    multiline value is matched across its line breaks.

    The text it gets is LF-normalised, so each multiline value is also
    registered in its LF spelling. Then, as a backstop, each line of a
    multiline value (at least `MIN_SECRET_LEN` long) is masked on its own: the
    log docker kept may itself begin inside such a value (its log rotation
    drops the oldest part), or the container may have written it with other
    line endings, and neither leaves the whole value to match. What it
    returns for a text is the exact stretches of it those two maskings
    replaced, from the redactor itself (`scrub_text_spans`). The log is
    never cut by `docker logs --tail` first: `_dead_container_facts` asks for
    all of it when it scrubs."""
    secrets_map = job_yaml_secrets(config_root(run_id))
    pieces: dict[str, str] = {}
    for value, label in list(secrets_map.items()):
        if "\n" in value or "\r" in value:
            # The log text is LF-normalised before it is scrubbed
            # (`_dead_container_facts`), so a CRLF value is matched by its LF form.
            secrets_map.setdefault(
                value.replace("\r\n", "\n").replace("\r", "\n"), label)
            for piece in value.splitlines():
                piece = piece.strip()
                if len(piece) >= MIN_SECRET_LEN:
                    pieces.setdefault(piece, f"[REDACTED:{label}]")

    def scrub(text: str) -> list[tuple[int, int, str]]:
        """The stretches of `text` the two scrubs mask, as exact offsets into it
        (`scrub_text_spans`)."""
        return scrub_text_spans(text, extra=secrets_map, then=pieces)[1]
    return scrub


def _startup_status(run_id: str) -> dict:
    """The status document of a run dir that has no status.json (E.2),
    decided from the job container's four states (`container_state`):

    * exited -> `startup_failed` with the container's exit code and the last
      `_STARTUP_LOG_LINES` log lines, scrubbed as one text (`_startup_log_scrubber`,
      before the split, so a multiline secret is caught) with the run's own secret map
      and recorded in `STARTUP_FAILURE_FILE` the first time they are seen --
      later calls reuse the record and do not ask docker for logs again;
    * absent -> `startup_failed` with no log (or the one already recorded);
    * running -> `starting` (the engine has not written its state yet);
    * unknown -> `unknown`: docker could not say, and nothing is claimed.
    """
    rdir = run_root(run_id)
    liveness = container_state(run_id)
    status: dict = {"runId": run_id, "startupContainer": liveness,
                    "state": "unknown"}
    recorded = read_run_json(rdir, STARTUP_FAILURE_FILE)
    if not isinstance(recorded, dict):
        recorded = None
    if liveness == CONTAINER_RUNNING:
        status["state"] = "starting"
    elif liveness in (CONTAINER_EXITED, CONTAINER_ABSENT):
        status["state"] = "startup_failed"
        if recorded is None and liveness == CONTAINER_EXITED:
            exit_code, tail = _dead_container_facts(
                run_container_name(run_id), _STARTUP_LOG_LINES,
                scrub=_startup_log_scrubber(run_id))
            recorded = {
                "exitCode": exit_code,
                "logTail": tail,
                "recordedAt": utcnow(),
            }
            write_in_run_dir(rdir, STARTUP_FAILURE_FILE, json.dumps(recorded, indent=2))
        status["startupFailure"] = recorded or {"exitCode": None,
                                                "logTail": []}
    return status


def _format_startup_failure_lines(status: dict) -> list[str]:
    failure = status["startupFailure"]
    if status.get("startupContainer") == CONTAINER_ABSENT and \
            not failure.get("logTail") and failure.get("exitCode") is None:
        lines = ["startup:   the engine never wrote status.json and the job "
                 "container no longer exists (no log)"]
    else:
        lines = ["startup:   the engine never wrote status.json; container "
                 f"exited with code {failure.get('exitCode')}"]
    tail = failure.get("logTail") or []
    if tail:
        lines.append(f"log tail (last {len(tail)} lines):")
        lines.extend(f"  {line}" for line in tail)
    return lines


def _on_event_run(args, *, registered: callbacks_store.Store | None = None
                  ) -> callbacks_store.Run:
    """The run `on-event` names, exit 3 when there is none or its directory
    cannot be read. With `registered`, a run whose directory is gone is still
    known by its registrations there, and to `--remove` by its run file. No
    message here names an argument: one can be part of a command that was not
    quoted."""
    run_id = args.run_id
    if run_id in ("", ".", "..") or "/" in run_id:
        die(3, "no such run")
    run = callbacks_store.Run.at(registry(), run_id)
    if callbacks_reader.run_gone(run):
        with _callbacks_stored("the callbacks cannot be read"):
            known = registered is not None and (
                registered.registrations(run)
                or args.remove is not None and registered.has_run_file(run))
        if not known:
            die(3, "no such run")
        return run
    try:
        callbacks_reader.check_readable(run)
    except OSError as exc:
        die(3, f"the run directory cannot be read: {exc.strerror}")
    return run


@contextlib.contextmanager
def _callbacks_stored(doing: str):
    """Exit 1 when the callbacks directory cannot be used."""
    try:
        yield
    except (OSError, callbacks_store.StoreError) as exc:
        die(1, f"{doing}: {getattr(exc, 'strerror', None) or exc}")


def _process_line(state) -> str:
    return f"process: {state.state}" + (f" ({state.error})" if state.error else "")


def _failing_text(failing: dict) -> str:
    return (f"failing: {failing.get('last')}, {failing.get('tries')} tries "
            f"since {failing.get('since')}, next {failing.get('nextTryAt')}")


def _say_down(state) -> None:
    if state.state == "down":
        print(f"ralphctl: {state.error}", file=sys.stderr)


def _on_event_register(args, store: callbacks_store.Store) -> None:
    from . import callbacks_process, callbacks_register

    problem = callbacks_register.command_problem(args.exec_command)
    if problem:
        die(2, problem)
    run = _on_event_run(args)
    left: list[Exception] = []
    with _callbacks_stored("the callback cannot be stored"):
        try:
            registration_id, created = callbacks_register.register(
                store, run, args.exec_command, os.environ, left)
        except callbacks_store.RunGone:
            die(3, "no such run")
        finally:
            for exc in left:
                _leave_callbacks_to_process(store, run.run_id, exc)
        live = any(row["state"] == "live"
                   for row in callbacks_register.listing(store, run))
    state = callbacks_process.process_state(store, live=live,
                                            found=args.callbacks_process)
    obj = {"id": registration_id, "run": run.run_id,
           "stateDir": callbacks_register.shown_state_dir(run),
           "created": created, "process": state.state}
    if state.error:
        obj["error"] = state.error
    what = "registered" if created else "is already registered"
    out(args, obj, f"{registration_id} {what} for {run.run_id}\n{_process_line(state)}")
    _say_down(state)


def _on_event_remove(args, store: callbacks_store.Store) -> None:
    from . import callbacks_register

    run = _on_event_run(args, registered=store)
    wanted = None if args.remove is True else args.remove
    with _callbacks_stored("the callback cannot be removed"):
        removed = callbacks_register.remove(store, run, wanted)
    if wanted is not None and not removed:
        die(3, "the run has no registration with that id")
    out(args, {"removed": removed},
        "\n".join(f"removed {key}" for key in removed) or "nothing to remove")


def _on_event_list(args, store: callbacks_store.Store) -> None:
    from . import callbacks_process, callbacks_register

    run = None if args.run_id is None else _on_event_run(args, registered=store)
    with _callbacks_stored("the callbacks cannot be read"):
        rows = callbacks_register.listing(store, run)
    state = callbacks_process.process_state(
        store, live=any(row["state"] == "live" for row in rows),
        found=args.callbacks_process)
    obj = {"process": state.state, "callbacks": rows}
    if state.error:
        obj["error"] = state.error
    lines = [_process_line(state)]
    for row in rows:
        line = (f"{row['id']}  {row['run']}  {row['state']}  waiting {row['waiting']}  "
                f"created {row['createdAt']}  in {row['stateDir']}")
        if row["failing"]:
            line += "  " + _failing_text(row["failing"])
        lines.append(line)
    if not rows:
        lines.append("no callbacks registered")
    out(args, obj, "\n".join(lines))
    _say_down(state)
    if run is None:
        _refuse_unreadable_runs(store)


def _refuse_unreadable_runs(store: callbacks_store.Store) -> None:
    """After the listing of all runs: exit 3 when the directory of one cannot
    be read, since how many of its events wait is then not known."""
    from . import callbacks_register

    unreadable = callbacks_register.unreadable_runs(store)
    for run, reason in unreadable[:-1]:
        print(f"ralphctl: {_unreadable_run(run, reason)}", file=sys.stderr)
    if unreadable:
        die(3, _unreadable_run(*unreadable[-1]))


def _unreadable_run(run: callbacks_store.Run, reason: str | None) -> str:
    return (f"the directory of run {run.run_id} cannot be read: {reason}; "
            "its waiting events are not counted")


@contextlib.contextmanager
def _service_managed(doing: str):
    """Exit 1 when the service of the callback process cannot be changed."""
    from . import callbacks_service

    try:
        yield callbacks_service
    except callbacks_service.ServiceError as exc:
        die(1, str(exc))
    except OSError as exc:
        die(1, f"{doing}: {exc.strerror}")


def _on_event_install(args) -> None:
    with _service_managed("the service cannot be installed") as service:
        manager, path = service.install()
    obj = {"manager": manager, "installed": str(path)}
    lines = [f"installed and started: {path}"]
    if manager == service.SYSTEMD:
        obj["note"] = service.LINGERING
        lines.append(f"note: {service.LINGERING}")
    out(args, obj, "\n".join(lines))


def _on_event_uninstall(args) -> None:
    with _service_managed("the service cannot be uninstalled") as service:
        path = service.uninstall()
    out(args, {"removed": [] if path is None else [str(path)]},
        "nothing to uninstall" if path is None else f"removed {path}")


# what `on-event <word>` does instead of listing the registrations of a run <word>
_ON_EVENT_VERBS = {"install": _on_event_install, "uninstall": _on_event_uninstall}


def cmd_on_event(args):
    registering, removing = args.exec_command is not None, args.remove is not None
    if (registering or removing) and args.run_id is None:
        die(2, "on-event --exec and --remove need a run")
    store = callbacks_store.Store()
    if registering:
        _on_event_register(args, store)
    elif removing:
        _on_event_remove(args, store)
    elif args.run_id in _ON_EVENT_VERBS:  # the verbs only without either option
        _ON_EVENT_VERBS[args.run_id](args)
    else:
        _on_event_list(args, store)


def _status_callbacks(args) -> dict | None:
    """PRD E.3: what `status` says of the run's callbacks, None for a run
    without a registration, whose output so stays as it is."""
    store = callbacks_store.Store()
    if not store.any_registrations():
        return None
    from . import callbacks_process, callbacks_register

    try:
        rows = callbacks_register.listing(
            store, callbacks_store.Run.at(registry(), args.run_id))
    except OSError as exc:
        print(f"ralphctl: the callbacks cannot be read: {exc.strerror}", file=sys.stderr)
        return None
    if not rows:
        return None
    state = callbacks_process.process_state(
        store, live=any(row["state"] == "live" for row in rows),
        found=getattr(args, "callbacks_process", None))
    said = {"registered": len(rows), "process": state.state,
            "failing": [row["failing"] for row in rows if row["failing"]]}
    if state.error:
        said["error"] = state.error
    return said


def _status_callbacks_line(said: dict) -> str:
    line = f"callbacks: {said['registered']} registered, process {said['process']}"
    if "error" in said:
        line += f" ({said['error']})"
    return "; ".join([line, *map(_failing_text, said["failing"])])


def _format_waiting_lines(entries: list[dict],
                          question_shown: bool = False) -> list[str]:
    """PRD v0.46 R4.6: a `waiting:` line for each entry of the run's waiting
    list, with the commands that answer it. `question_shown` where the park's
    question stands below, with what it says and its commands."""
    lines = []
    for entry in entries:
        since = entry["since"]
        try:
            # some times carry a fraction of a second
            since = datetime.fromisoformat(since).astimezone(UTC).strftime(
                "%Y-%m-%dT%H:%M:%SZ")
        except (TypeError, ValueError):
            pass
        said = waiting_mod.described({**entry, "text": ""})
        line = f"waiting:   {said} since {format_local_time(since)}"
        if question_shown and entry["kind"] == waiting_mod.PARK:
            lines.append(line)
            continue
        lines.append(line + waiting_mod.described(entry)[len(said):])
        lines += [f"           {command}" for command in entry["commands"]]
    return lines


def _waiting_list(run_id: str, status: dict) -> list[dict]:
    """What waits for the supervisor of a run, read from its records on this
    host, with or without an engine."""
    return waiting_mod.waiting_in(run_root(run_id), config_root(run_id),
                                  run_id, status)


def _format_question_lines(status: dict) -> list[str]:
    """What a parked run asks, and the commands that answer it, as the engine
    wrote them on `inputQuestion`; none for a question without `commands`."""
    question = status.get("inputQuestion")
    if (status.get("state") != AWAITING_INPUT_STATE
            or not isinstance(question, dict)
            or not isinstance(question.get("commands"), list)):
        return []
    kind = question.get("deadEndKind")
    lines = [f"question:  {question.get('kind')}"
             f"{f' ({kind})' if kind else ''}: {question.get('saw')}"]
    findings = question.get("planFindings")
    lines += [f"  finding: {finding}"
              for finding in (findings if isinstance(findings, list) else [])]
    held = question.get("heldTasks")
    for entry in held if isinstance(held, list) else []:
        petition = entry.get("petition") if isinstance(entry, dict) else None
        if isinstance(petition, dict):
            lines.append(
                f"  petition: {petition.get('id')} on task "
                f"{entry.get('taskId')} [{petition.get('type')}] "
                f"{petition.get('obligation')}: {petition.get('evidence')}")
    for entry in question["commands"]:
        if isinstance(entry, dict):
            lines += [f"  answer:  {entry.get('command')}",
                      f"           {entry.get('effect')}"]
    return lines


def cmd_status(args):
    _say_prefix_problem(args.run_id)
    live = True
    try:
        status = api(args.run_id, "GET", "/status")
        if names_another_run(status, args.run_id):
            # F.5: a dead run's port can be reused; as when nothing answers.
            die(4, "API unreachable: the recorded port answers for another run")
    except SystemExit:
        live = False
        kind, status = _status_json_kind(run_root(args.run_id))
        if kind == "missing" and run_root(args.run_id).is_dir():
            # E.2: the run dir exists but its engine never wrote a status.json.
            status = _startup_status(args.run_id)
        elif kind == "corrupt":
            die(3, f"status.json of {args.run_id} is unreadable or malformed "
                   "(not the same as missing — `repair` can rebuild it)")
        elif status is None:
            die(3, f"run {args.run_id} not found")
        # Task 013 (#5): the on-disk fallback publishes the same
        # health/infraWait contract GET /status guarantees (api.py setdefaults
        # them too), so `--json` passes both through even for a pre-0.5 run
        # dir whose status.json predates the fields.
        status.setdefault("health", "ok")
        status.setdefault("infraWait", None)
        # v0.30 F.2: same for the rate-limit wait.
        status.setdefault("rateLimitWait", None)
        # v0.30 G.2: and for the pause's sub-reason.
        status.setdefault("pauseDetail", None)
        # Task 020 (#5): same for the reflect verdict -- null means "no
        # reflect iteration has finished" (reflect off, or not there yet).
        status.setdefault("reflect", None)
        # Task 007 (#16): same for the approach denominator -- a pre-v0.6 run
        # dir has no `maxApproaches`, and `GET /status` publishes an explicit
        # null for it, so the on-disk fallback's `--json` says the same thing
        # (limit unknown) rather than omitting the key.
        status.setdefault("maxApproaches", None)
        # Task 012 (#14): same for the resolved model id and the raw gateway id
        # -- `GET /status` publishes explicit nulls for a run dir that never
        # observed one, so the on-disk fallback's `--json` says the same thing.
        status.setdefault("model", None)
        status.setdefault("modelRaw", None)
        # Task 023 (#8): status.json itself carries no task counts -- the
        # engine synthesises them in GET /status from tasks.json, so the
        # on-disk fallback used to print `tasks: (none)` for a run dir with
        # a perfectly readable plan (exactly the case an operator hits when
        # the container is gone and they want to know how far it got).
        # Computed here from the same tasks.json with the engine's own
        # `task_counts()`, so both surfaces agree key-for-key. Kept behind
        # `not status.get("tasks")` so a future engine that persists real
        # counts into status.json wins over this reconstruction.
        #
        # Task 004 (#15): read through the hardened reader, so a plan caught
        # mid-rewrite reconstructs from the last-good payload (and says so via
        # the same `tasksStale`/`tasksSource` fields a live GET /status
        # carries) instead of collapsing to `tasks: (none)`. `persist=False`:
        # the CLI is a viewer, it does not write caches into a run dir.
        plan = read_tasks_doc(run_root(args.run_id), persist=False)
        status.update(plan.contract)
        # v0.37 F.3: the on-disk fallback publishes the same `planPhase`
        # `GET /status` does, read from the plan itself.
        status["planPhase"] = plan.plan_phase
        if not status.get("tasks") and plan.tasks:
            status["tasks"] = plan.counts
    status["live"] = live

    # Task 010 (#79, PRD requirement O): the resolved hat -> model mapping,
    # computed from THIS run's own job.yaml on disk -- available whether or
    # not the run is live, and before any iteration has run, unlike the
    # per-iteration `model`/`modelRaw` fields above which only exist once
    # something has actually dispatched. Same `JobConfig.provisioning_table`
    # + `state.format_provisioning_lines` pair the hub's `run_detail` calls
    # (`ui_server._with_provisioning`), so the two surfaces cannot drift.
    _cfg_path = config_root(args.run_id) / "job.yaml"
    _provisioning = (JobConfig.load(_cfg_path).provisioning_table()
                     if _cfg_path.is_file() else [])
    status["provisioning"] = _provisioning
    status["provisioningLines"] = format_provisioning_lines(_provisioning)

    # #321: spend against each cap. A live engine answered `spendCaps` in
    # GET /status; the on-disk fallback derives the same entries from this
    # run's job.yaml and status.json. No caps, no key, no lines.
    if "spendCaps" not in status and not live and _cfg_path.is_file():
        _spend_entries = spend_caps_mod.run_entries(
            JobConfig.load(_cfg_path), status,
            run_root=run_root(args.run_id))
        if _spend_entries:
            status["spendCaps"] = _spend_entries

    # Task 047 (#177): this run's own `--llm-header` map, live from
    # `<cdir>/llm-wiring.json` (never job.yaml's own static `llm_headers`
    # snapshot -- the wiring file is the one a header-changing `resume`
    # actually rewrites, so this stays fresh across resumes the way
    # `provisioning` above already is) -- the ONE reader `ralphctl status`,
    # the hub run header and the redacted `job.yaml` view all share
    # (`llm_profiles.read_llm_wiring_headers`), ref-derived values already
    # masked. Empty dict (never omitted) for a run with no header wiring at
    # all, the same discipline `provisioning` above follows.
    status["llmHeaders"] = llm_profiles.read_llm_wiring_headers(config_root(args.run_id))

    # Issue #297: whether this run's containers get the host docker socket,
    # from the host-side record in its config dir -- always present (null
    # `enabled` for a run predating the record), and always computed here,
    # never taken from the engine's answer, so a lost mount is visible.
    _dcdir = config_root(args.run_id)
    _dview = docker_access_view(read_docker_access(_dcdir),
                                unreadable=docker_access_unreadable(_dcdir))
    status["dockerAccess"] = {**_dview, "line": format_docker_access(_dview)}

    # Task 020 (E.4): whether this run's per-run MAC-key host directory is
    # bound (created by `start`/`resume`, see `run_secrets_dir`) -- known
    # from the host alone, live or not, unlike `model`/`provisioning`
    # above.
    #
    # `bound` is about the MOUNT (did `start`/`resume` create and bind the
    # directory); `keyAvailable` is the separate, weaker condition that
    # decides whether cross-episode authentication can work at all -- is
    # there a key FILE in there (`run_secrets_key_files`). A bound but
    # empty directory is the ordinary single-uid shape: `key_store_dir()`
    # returns None, no key is ever written, and the run's only handle is
    # the `events.jsonl` `petition_adjudications_recorded` MAC witness.
    # So the fallback check is reported whenever no key is available, not
    # merely when the directory is missing (the first attempt at this task
    # used directory-exists as a proxy for key-exists and was rejected for
    # exactly that).
    _secrets_dir = run_secrets_dir(args.run_id)
    _secrets_keys = run_secrets_key_files(args.run_id)
    status["runSecretsMount"] = {
        "path": str(_secrets_dir),
        "target": str(petitions.DEFAULT_RUN_SECRETS_DIR),
        "bound": _secrets_dir.is_dir(),
        "keyAvailable": bool(_secrets_keys),
        "keyFiles": [p.name for p in _secrets_keys],
        "fallbackCheck": (None if _secrets_keys
                          else RUN_SECRETS_FALLBACK_CHECK),
    }

    # Task 036 (#20 H4): which image this run is running. A live `GET /status`
    # already answers it (the engine reads the same host.json), so this only
    # fills keys the answer did not carry -- the on-disk path, and a live run
    # started by a pre-v0.6 ralphctl/engine -- rather than overwriting what the
    # run's own API said.
    for key, value in image_record(run_root(args.run_id)).items():
        if status.get(key) is None:
            status[key] = value

    # Task 028 (#8): the auto-resume crash-loop guard's record lives on the
    # host (the engine inside the container knows nothing about it), so it is
    # merged in here for both the live and the on-disk path -- `null` for a
    # run that never needed recovery.
    status["autoResume"] = (
        _read_auto_resume_state(args.run_id)
        if run_dir_kind(run_root(args.run_id),
                        _auto_resume_state_path(args.run_id).name) == RUN_DIR_FILE
        else None)

    # Task 022 (#8): an unreachable run whose recorded state is non-terminal
    # is almost certainly a zombie -- container died/removed outside
    # ralphctl. Only asked once the API is already known to be unreachable,
    # so a live run's output (and its `docker inspect` cost) is unchanged.
    #
    # Task 021 (#31): the condition now also matches an exited-but-present
    # container, so `containerGone` -- documented as the *vanished*-container
    # case -- can no longer carry it alone. `dangling` is the condition
    # (either shape: what repair/doctor/auto-resume act on),
    # `containerLiveness` says which shape it is, and `containerGone` keeps
    # its exact pre-v0.7 meaning rather than quietly widening under a name
    # that would then be a lie for half the runs it covers.
    #
    # Task 026 (E.4): with no docker client installed the liveness probe
    # answers `CONTAINER_LIVENESS_UNKNOWN`, so `containerLiveness` reads
    # `"unknown"` here and `containerGone` -- the vanished-container field --
    # stays False, because nothing established that anything vanished. The
    # condition itself is still reported (`dangling` true, the run's API is
    # unreachable and no live engine could be confirmed); the decision stays
    # in `_dangling_run_entry`, this line only renders what it returned.
    container_gone = None if live else _dangling_run_entry(args.run_id)
    status["dangling"] = container_gone is not None
    status["containerLiveness"] = (container_gone or {}).get("liveness")
    status["containerGone"] = (
        container_gone is not None
        and container_gone["liveness"] == CONTAINER_ABSENT)

    status["refusedRulings"] = [
        {k: ev.get(k) for k in ("file", "taskId", "previous", "status",
                                "reason")}
        for ev in outstanding_refused_rulings(run_root(args.run_id),
                                              config_root(args.run_id))]
    status["waiting"] = _waiting_list(args.run_id, status)

    # v0.38 E.2 (#319 item 3): a run that is not running should have no
    # containers left. Ask docker only then (a running run's own siblings are
    # expected), and say so on the status itself: of the RUNNING
    # `<prefix>.run=<run>` containers under the run's prefix, `liveSiblings`
    # counts those a reap would take (`null` while the run is still going,
    # docker could not answer or the prefix is not known) and `liveKept`, there
    # only when not zero, those `<prefix>.reap=no` keeps.
    prefix = _run_namespace(args.run_id).prefix
    live_counts = (
        siblings_mod.live_containers(
            args.run_id, lambda argv: sh([DOCKER, *argv]), prefix)
        if prefix and status.get("state") in _SIBLING_WARNING_STATES else None)
    status["liveSiblings"] = live_counts[0] if live_counts else None
    if live_counts and live_counts[1]:
        status["liveKept"] = live_counts[1]

    # Duration fields (PRD steering 051): a single `durationSeconds` covers
    # both "elapsed so far" (state still running, no endedAt yet) and "total
    # run time" (terminal state, endedAt set) -- same measurement, the only
    # thing that changes is whether the end bound is `endedAt` or now.
    # Additive: existing timestamp fields (startedAt/endedAt/...) are left
    # untouched, this only adds new numeric-seconds fields alongside them.
    #
    # Task 022 (#8): for a zombie run neither bound is meaningful -- there is
    # no `endedAt` (the engine never got to write one) and nothing is
    # elapsing, so measuring to *now* prints an ever-growing number that
    # reads like a live run making progress. The end bound becomes the last
    # status.json write (`updatedAt`), and what is displayed is the staleness
    # -- time since that write -- under a label saying exactly that.
    stale_since = None
    if container_gone is not None:
        stale_since = status.get("updatedAt") or status.get("startedAt")
    duration_s = elapsed_seconds(status.get("startedAt"),
                                 status.get("endedAt") or stale_since)
    status["durationSeconds"] = duration_s
    since_update_s = elapsed_seconds(stale_since) if stale_since else None
    if stale_since:
        status["sinceLastUpdateSeconds"] = since_update_s
    cur_it = status.get("currentIteration")
    it_duration_s = None
    if isinstance(cur_it, dict):
        it_duration_s = elapsed_seconds(cur_it.get("startedAt"), stale_since)
        cur_it["elapsedSeconds"] = it_duration_s

    # Task 015 (#56): the `finishing` window (task 012) settles `endedAt`
    # before the reflect iteration that still has to run is over -- so an
    # `endedAt` sitting alongside a `currentIteration` dict is not yet a
    # real end; it is the record `_finish()` wrote ahead of time. Treat that
    # combination as "not ended yet" for every HUMAN-readable rendering
    # below (never for `--json`, which passes `status` through untouched --
    # `endedAt`/`durationSeconds` there are exactly what `_finish()` wrote,
    # unaffected by this).
    iteration_in_progress = isinstance(cur_it, dict)
    ended_at_for_display = None if iteration_in_progress else status.get("endedAt")

    if stale_since:
        shown_s, duration_label = since_update_s, "since last update"
    elif iteration_in_progress and status.get("endedAt"):
        # Recomputed against "now" instead of the frozen `endedAt` `_finish()`
        # already wrote -- otherwise the number would say "elapsed" but sit
        # perfectly still while the reflect iteration keeps running.
        shown_s = elapsed_seconds(status.get("startedAt"))
        duration_label = "elapsed"
    else:
        shown_s = duration_s
        duration_label = "total" if ended_at_for_display else "elapsed"
    tty = sys.stdout.isatty()
    # Task 005 (PRD requirement A.5, #269): the pause marker (task 017,
    # previously only rendered by `ralphctl runs`/the hub run list) now
    # renders here too, on the SAME `state:` line, so the undelivered-
    # escalation marker (added right after it) has a marker to sit next
    # to -- `state.escalation_pause_markers` reads `events.jsonl` straight
    # off this run's own dir, live or dead, exactly like the on-disk
    # fallback above already does for `tasks`/`provisioning`. `--json`
    # carries the same three facts the hub's run payloads do
    # (`ui_server._with_pause_markers`), under the same key names.
    state_display = format_state_display(status)
    if exhausted_budget_of(status) is not None:
        status["exhaustedBudget"] = exhausted_budget_of(status)
    _markers = escalation_pause_markers(run_root(args.run_id), status)
    status.update(_markers)
    for _marker in (_markers["pauseMarker"],
                    _markers["escalationUndeliveredMarker"]):
        if _marker:
            state_display = f"{state_display} {_marker}"
    lines = [
        f"run:       {status.get('runId')}",
        f"state:     {state_display}  (live api: {live})",
    ]
    if container_gone is not None:
        lines.extend(_format_container_gone_lines(
            args.run_id, status, container_gone, tty))
    if status.get("startupFailure") is not None:
        lines.extend(_format_startup_failure_lines(status))
    elif status.get("state") in ("starting", "unknown") \
            and status.get("startupContainer") is not None:
        lines.append("note:      no status.json yet; job container is "
                     f"{status['startupContainer']}")
    lines += [
        f"verdict:   {status.get('verdict')}",
        f"duration:  {format_duration(shown_s)}  ({duration_label})",
        # Task 048 (#4): a relative duration alone cannot be correlated with
        # anything outside the run (an upstream outage window, another run's
        # log, a host reboot). The absolute local-time instants go alongside
        # -- not instead of -- the durations, through the one shared
        # `format_local_time` formatter; `--json` keeps the raw ISO
        # `startedAt`/`endedAt` fields untouched for machine consumers.
    ]
    # #291: `started` is the run's ORIGINAL start; `resumed` (multi-episode
    # runs only), `wall` and `active` come from the ONE helper the hub's run
    # header also renders (`engine/state.run_timing`).
    _timing = run_timing(status, run_root(args.run_id),
                         end_ts=ended_at_for_display or stale_since)
    status["timing"] = _timing
    if not _timing.get("startedAt"):
        lines.append(f"started:   {format_local_time(status.get('startedAt'))}")
    for _label, _text in format_run_timing_lines(_timing):
        lines.append(f"{_label + ':':<10} {_text}")
    if ended_at_for_display:
        lines.append(f"ended:     {format_local_time(ended_at_for_display)}")
    elif stale_since:
        lines.append(f"last update: {format_local_time(stale_since)}")
    approach_text = format_approach(status.get("approach"),
                                    status.get("maxApproaches"))
    phase_line = f"phase:     {status.get('phase')}"
    if approach_text:
        # Task 007 (#16): `approach 2/3` when the limit is known, `approach 2`
        # when it is not, and no approach segment at all for a run that has
        # not entered the ladder (it used to read `approach None`).
        phase_line += f"  approach {approach_text}"
    lines += [
        phase_line,
        f"iteration: {status.get('iterationsUsed')}/{status.get('iterationsBudget')}",
    ]
    # v0.37 F.3: the plan phase the run is in, only on a phased plan.
    _plan_phase = status.get("planPhase")
    if isinstance(_plan_phase, dict):
        lines.append(
            f"plan:      phase {_plan_phase.get('index')}/"
            f"{_plan_phase.get('count')} {_plan_phase.get('title')} "
            f"\u00b7 gate {_plan_phase.get('gate')}")
    # Task 012 (#14): name the model the run is actually talking to, as pi
    # resolved it -- omitted entirely (never `model: None`) when no iteration
    # has observed one yet, the same discipline as the approach segment above.
    # The raw gateway id is only shown when it differs from the resolved ref.
    if status.get("model"):
        model_line = f"model:     {status.get('model')}"
        if status.get("modelRaw"):
            model_line += f"  (gateway id: {status.get('modelRaw')})"
        lines.append(model_line)
    # Task 047 (#177): this run's own LLM request headers, right under the
    # model line -- header names always visible, a value that came from a
    # `${env:}`/`${file:}`/`${cmd:}` reference already replaced by
    # `llm_profiles.MASK` (contains "***") by `read_llm_wiring_headers`
    # above. Printed unconditionally when non-empty, unlike the `model:`
    # line above -- these are known from `<cdir>/llm-wiring.json` alone,
    # the same "known before iteration 1" property `provisioning:` below
    # has, not from anything an iteration observed.
    if status.get("llmHeaders"):
        lines.append("llm headers:")
        for _hname, _hvalue in status["llmHeaders"].items():
            lines.append(f"  {_hname}: {_hvalue}")
    # Issue #297: docker access, printed unconditionally (known from the
    # config dir alone) so a run that lost its socket says so.
    if isinstance(status.get("dockerAccess"), dict):
        lines.append(f"docker:    {status['dockerAccess'].get('line')}")
    # v0.38 E.2: containers still running for a run that is not running.
    if status.get("liveSiblings"):
        lines.append(
            f"warning:   {status['liveSiblings']} container(s) labelled "
            f"{siblings_mod.label_key('run', prefix)}={args.run_id} "
            "still running although the run is "
            f"{state_display}; `ralphctl stop {args.run_id}` removes them")
    if status.get("liveKept"):
        lines.append(
            f"kept:      {status['liveKept']} running container(s) labelled "
            f"{siblings_mod.label_key('run', prefix)}={args.run_id} and "
            f"{siblings_mod.label_key('reap', prefix)}=no; no reap removes them")
    # Task 010 (#79, PRD requirement O): the resolved hat -> model mapping
    # (`provisioningLines`, computed above from job.yaml through the ONE
    # shared `state.format_provisioning_lines` formatter) -- printed
    # unconditionally, unlike the per-iteration `model:` line above, because
    # it is known from job.yaml alone and reads the same before iteration 1
    # as it does at iteration 100.
    if status.get("provisioningLines"):
        lines.append("provisioning:")
        for prov_line in status["provisioningLines"]:
            lines.append(f"  {prov_line}")
    _dead_end_now = status.get("deadEnd")
    if isinstance(_dead_end_now, dict):
        lines.append(f"at a dead end: {_dead_end_now.get('kind')} "
                     f"({_dead_end_now.get('state')}; tasks "
                     f"{', '.join(_dead_end_now.get('tasks') or []) or 'none'})")
    # #321: one line per capped hat, spend against its caps.
    if status.get("spendCaps"):
        lines.append("spend caps:")
        for _cap in status["spendCaps"]:
            lines.append(f"  {_cap.get('line')}")
    # Task 036 (#20 H4): and which job image it is running it on -- the
    # reference plus the daemon's short id for the image the container actually
    # got, so "is this the engine I think it is?" and "what will a resume run?"
    # are answerable without `docker inspect`. Omitted entirely when run state
    # records no image (a pre-v0.6 run dir), never `image: None`.
    #
    # Task 032 (F.6): `status` here is the full `GET /status` document, so it
    # already carries `engineVersion` (task 030) alongside the image-record
    # keys -- `format_image` renders it right beside the content-hash tag on
    # this same line, tag spelling unchanged, rather than adding a new line.
    image_line = format_image(status)
    if image_line:
        lines.append(f"image:     {image_line}")
    if isinstance(cur_it, dict):
        at_update = ", at last update" if stale_since else ""
        lines.append(f"iteration elapsed: {format_duration(it_duration_s)} "
                     f"(iteration {cur_it.get('number')}, "
                     f"phase={cur_it.get('phase')}{at_update})")
        # Task 001a criterion 4: while an infra-fault retry is backing off,
        # currentIteration.note carries a human-readable
        # "retrying after infra fault (attempt N/max, next in Xs): <error>"
        # message -- surface it here so plain `ralphctl status` (not just
        # --json) shows it, matching docs/architecture.md's claim.
        note = cur_it.get("note")
        if note:
            lines.append(f"           note: {note}")
    # Task 013 (#5): a degraded run (sitting out an infra outage) says so
    # here, with the countdown to the next attempt; nothing at all for a
    # healthy run, whose output stays byte-identical.
    lines.extend(_format_degraded_lines(status))
    # v0.30 F.2: a run waiting for a rate-limit window to reset says so.
    lines.extend(_format_rate_limit_wait_lines(status))
    # v0.30 G.2: a run paused on a provider refusal says what was refused.
    _pause_line = format_pause_detail_line(status.get("pauseDetail"))
    if _pause_line:
        lines.append(_pause_line)
    # Task 003: a `reason:` line whenever status.json carries a non-empty
    # `reason` (set by the engine on terminal failed/aborted states, or the
    # engine-error path) -- previously only visible via --json.
    lines.extend(_format_reason_lines(status.get("reason")))
    # Task 007 (#72): ... and when the reason the record reads failed is that
    # the deadline beat the verdict rather than the work having failed, a
    # `deadline:` line names the marker task 006 added -- otherwise this run
    # is indistinguishable on screen from an ordinary failure.
    lines.extend(_format_deadline_beat_verdict_lines(
        status.get("deadlineBeatVerdict")))
    # Task 026 (PRD requirement H.2/H.3, #264): ... and when the run
    # concluded on review's early-verdict checkpoint instead of a fully
    # refined pass, a `provisional:` line names that plainly -- otherwise
    # this run is indistinguishable on screen from an ordinary verdict.
    lines.extend(_format_provisional_verdict_lines(
        status.get("provisionalVerdict")))
    # Task 015 (#46): ... and when a signal nobody claimed ended the run, the
    # class and the evidence, because `reason: signal 15` on its own told an
    # operator nothing they could act on.
    lines.extend(_format_termination_lines(status.get("termination")))
    # Task 004 (PRD requirement A.4, #192): ... and when the peer verdict
    # gate has rejected at least once, which of the three endings that
    # rejection was -- rejected on the merits, cured, or curable-but-
    # budget-exhausted -- otherwise indistinguishable on screen from an
    # ordinary rejection.
    lines.extend(_format_gate_rejection_ending_lines(
        status.get("gateRejectionEnding")))
    _question_lines = _format_question_lines(status)
    lines.extend(_format_waiting_lines(
        status["waiting"], question_shown=bool(_question_lines)))
    if status["waiting"] and status.get("state") == EXHAUSTED_STATE:
        lines.append("           a ruling made now is applied when the run is "
                     "resumed")
    lines.extend(_question_lines)
    lines.append(f"tasks:     {_summarize_tasks(status.get('tasks') or {})}")
    # Task 014 (#156, requirement A.4): the per-task progress budget task
    # 013 persists on status.json -- named here so a corroborated
    # no_verdict's own usage is visible without `--json`.
    lines.extend(_format_progress_budget_lines(status.get("progressBudget")))
    lines.append(f"usage:     {_summarize_usage(status.get('usage') or {})}")
    # The subscription list price (claude-code hats), apart from the cost.
    # Lazy import (#298): keeps main's module import independent of the payer
    # view; a run without byPayer gets today's output byte for byte.
    from ..engine import state as _st
    _pv = _st.payer_view(status.get("usage") or {})
    _listed = (status.get("usage") or {}).get("listEquivalentUSD")
    if isinstance(_listed, (int, float)) and not isinstance(_listed, bool) and _listed:
        lines.append(f"list-equiv: {format_money(_listed, 4)}"
                     + (_st.COST_LIST_EQUIV_ZERO_PRICED_NOTE if _pv else
                        "  (subscription list price, not billed)"))
    if _pv:
        if _pv.get("headline"):
            lines.append(_pv["headline"])
        lines.extend(f"!! {n}" for n in _pv.get("notices") or [])
    # Task 020 (E.4): name the run-secrets MAC-key mount, and name the
    # documented fallback check in the same line whenever NO KEY is
    # available -- whether because the directory is not bound at all (a
    # pre-task-020 run dir that has not resumed yet, or a registry whose
    # `configs/<run>/` was removed out from under a live run) or because
    # it is bound and empty (no uid boundary, so `key_store_dir()`
    # returned None and nothing was ever persisted). Reporting the mount
    # alone would tell the operator the key survived when it never
    # existed.
    _rsm = status.get("runSecretsMount") or {}
    _mount = (f"{_rsm.get('path')} -> {_rsm.get('target')}")
    _state = "bound" if _rsm.get("bound") else "not bound"
    if _rsm.get("keyAvailable"):
        lines.append(f"run-secrets: {_state} ({_mount}); MAC key present: "
                     f"{', '.join(_rsm.get('keyFiles') or [])}")
    else:
        lines.append(
            f"run-secrets: {_state} ({_mount}); no MAC key available "
            "(cross-episode authentication fails closed); fallback check: "
            + (_rsm.get("fallbackCheck") or RUN_SECRETS_FALLBACK_CHECK))
    # Task 020 (#5): a failed post-terminal reflection is otherwise invisible
    # here -- it deliberately leaves state/verdict/reason untouched, so
    # without this line the operator cannot tell "reflect ran and died" from
    # "reflect was never enabled".
    lines.extend(_format_reflect_lines(status.get("reflect")))
    # Task 028 (#8): ... and a run automatic recovery has given up on says so,
    # naming the crash loop, instead of looking merely forgotten.
    lines.extend(_format_auto_resume_lines(status.get("autoResume")))
    callbacks = _status_callbacks(args)
    if callbacks is not None:
        status["callbacks"] = callbacks
        lines.append(_status_callbacks_line(callbacks))
    # Task 006: a terminal run (failed/aborted/succeeded) that still has
    # unconsumed steering files is a silent-drop hazard -- a terminal run
    # never reads pending steering again, so this is the operator's only
    # remaining chance to notice and act (e.g. re-steer a resumed run).
    # Surfaced loudly (not buried in --json) rather than left to be spotted
    # by combing steering/.consumed.json by hand.
    unconsumed = status.get("unconsumedSteering") or []
    if unconsumed:
        names = ", ".join(unconsumed)
        lines.append(_ansi(tty, "1;31",
                            f"!! UNCONSUMED STEERING: {names} "
                            "(run ended without acting on this steering)"))
    out(args, status, "\n".join(lines))


# Task 004 (#15): what `ralphctl tasks` says on stderr when it read the plan
# from the run dir instead of the run's API -- the `tasks` twin of
# `_LOGS_SNAPSHOT_NOTICE`, worded the same way so an operator learns one
# phrase. On stderr, never stdout, so `--json` stays a clean document.
_TASKS_SNAPSHOT_NOTICE = (
    "on-disk snapshot: the run's API is not reachable, showing the plan "
    "recorded in the run dir")


def _progress_budget_doc(run_id: str) -> dict | None:
    """`ralphctl tasks`'s cross-reference into status.json for task 014
    (#156, requirement A.4): `progressBudget` (`{taskId, used, budget}`,
    task 013) lives on status.json, not tasks.json, so annotating a task
    row with it means one more read alongside `_tasks_doc`'s own -- same
    live-with-on-disk-fallback shape as `cmd_status` uses for the exact
    same key. Best-effort: a run dir this run cannot read at all yields
    `None` (no suffix printed) rather than raising -- absent/unreadable
    budget data must never make `ralphctl tasks` itself fail.
    """
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            status = api(run_id, "GET", "/status")
        if isinstance(status, dict):
            return status.get("progressBudget")
    except SystemExit as e:
        if e.code != 4:
            return None
    status = read_run_json(run_root(run_id), "status.json") or {}
    return status.get("progressBudget")


def _tasks_doc(run_id: str) -> tuple[bool, dict]:
    """Fetch a run's task document live, falling back to the run dir on disk
    (task 004, #15).

    Two independent failure modes used to print NOTHING here:
      * the container is gone -- `api()` exited 4 on connection-refused, even
        though the plan is sitting in the run dir (the case an operator most
        needs it: how far did the run get before it died?);
      * `tasks.json` was caught mid-rewrite -- the reader defaulted to an
        empty plan, so the command printed zero task lines and looked like a
        run with no plan at all.

    Both are fixed by the same two moves: fall back like `cmd_logs` does, and
    read through the engine's hardened reader, which serves the last plan
    that parsed and labels it (`tasksStale`/`tasksSource`, the exact fields a
    live `GET /tasks` carries -- so `--json` has one shape either way).

    Returns `(live, doc)`. Exit 3 ("run not found") is still an error: no run
    dir means there is nothing to fall back to.
    """
    _require_run(run_id)
    # `api()` reports unreachability by printing to stderr and exiting 4;
    # here that is a fallback, not an error, so its message is buffered and
    # only replayed for failures we still propagate (e.g. a 404).
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            doc = api(run_id, "GET", "/tasks")
        if isinstance(doc, dict):
            return True, doc
    except SystemExit as e:
        if e.code != 4:
            sys.stderr.write(err.getvalue())
            raise
        if isinstance(e, _NoEndpointExit):
            sys.stderr.write(err.getvalue())
    res = read_tasks_doc(run_root(run_id), persist=False)
    # Task 025 (#33): `TasksRead.payload`, the same shaping `GET /tasks` serves
    # -- so the on-disk answer carries the derived `taskFailureKinds` too and
    # `--json` reads the same either way. v0.38 (#306): and the same settled
    # rule, so a waived or CONFIRMED petitioned dependency is not shown as a
    # blocker here while the engine has already scheduled past it.
    res = dataclasses.replace(res, settled=settled_petitioned_task_ids_on_disk(
        run_root(run_id), res.tasks, config_root=config_root(run_id)))
    return False, res.payload


# Task 025 (#33): a `ralphctl tasks` status cell is as wide as its widest
# entry, never narrower than this. `failed (validation-exhausted)` does not fit
# the historical 17 columns, and a plan with no failed task must still print
# byte-identically to before -- so the width is measured per plan rather than
# frozen at either number.
_TASK_STATUS_MIN_WIDTH = 17


def _task_status_width(tasks: list, blocked_by: dict | None = None,
                       progress_budget: dict | None = None) -> int:
    widths = []
    for t in tasks:
        if not isinstance(t, dict):
            continue
        tid = str(t.get("id")) if t.get("id") is not None else None
        by = (blocked_by or {}).get(tid) if tid else None
        widths.append(len(format_task_status(t, by, progress_budget)))
    return max([_TASK_STATUS_MIN_WIDTH, *widths])


def _task_status_cell(task: dict, width: int, blocked_by: list | None = None,
                      progress_budget: dict | None = None) -> str:
    """The status column of one `ralphctl tasks` line: the shared
    `format_task_status` wording (so a failed task says WHICH kind of failed it
    is, derived for a plan written before task 024; task 021 (#60 pillar 3)
    adds the ` (blocked by ...)` suffix when `blocked_by` -- this task's own
    entry in the harness-derived `taskBlockedBy` map -- is non-empty;
    task 014 (#156, requirement A.4) adds the ` (progress budget N/M)`
    suffix for the in-progress task named by `progress_budget`), padded
    to `width`."""
    return f"{format_task_status(task, blocked_by, progress_budget):<{width}}"


def _archived_approaches_dir(run_id: str) -> Path:
    return archived_approaches_dir(run_root(run_id))


def _archived_approach_dir(run_id: str, approach: int) -> Path:
    """Where `LoopSupervisor._archive_approach()` (`engine/loop.py`) copies a
    finished approach's `tasks.json`/`notes.md`/`review-findings.md`: task
    019 (#24) reads through the SAME `NN` zero-padding, never a second
    resolver -- `engine.state.archived_approach_dir`, moved there by task
    020 (#24) so the hub's approach routes read through this identical
    resolver."""
    return archived_approach_dir(run_root(run_id), approach)


def _print_task_lines(tasks: list, blocked_by: dict | None = None,
                      progress_budget: dict | None = None) -> None:
    """Task 021 (#60 pillar 3): `blocked_by` is the harness-derived
    `{task id: [dead/doomed ancestor ids]}` map (`taskBlockedBy` on the wire,
    `TasksRead.blocked_by` on disk) -- optional, so a caller with no such map
    handy (or an older engine's payload with no such key) prints exactly as
    it always did.

    Task 014 (#156, requirement A.4): `progress_budget`, when given, is
    this run's `progressBudget` status.json record (`{taskId, used,
    budget}`, task 013) -- optional the same way, so a caller with no
    budget handy (an archived approach's own task table, which has none)
    prints exactly as before.

    Task 028 (#157, requirement D.4): every line ALSO carries an
    ` (est N)` suffix -- `state.task_progress_budget_estimate(t)`,
    `estimatedIterations + 2` defaulting to 3 -- for every task
    regardless of status, unconditional on `progress_budget` being
    supplied at all. This is the plan's static per-task figure, distinct
    from `format_task_status`'s ` (progress budget N/M)` LIVE usage
    suffix (which only ever names whichever one task is in-progress)."""
    width = _task_status_width(tasks, blocked_by, progress_budget)
    for t in tasks:
        tid = str(t.get("id")) if t.get("id") is not None else None
        by = (blocked_by or {}).get(tid) if tid else None
        est = task_progress_budget_estimate(t if isinstance(t, dict) else None)
        print(f"[{_task_status_cell(t, width, by, progress_budget)}] "
              f"{t.get('id')} {t.get('title')} (est {est})")


def _cmd_tasks_approach(args, approach: int) -> None:
    """`ralphctl tasks <run> --approach N` (task 019, #24): that approach's
    OWN task table, read from `approaches/NN/tasks.json` through the same
    hardened reader every other surface uses -- never recomputed from the
    live plan, which may be several approaches further on by the time this
    is read."""
    _require_run(args.run_id)
    res = read_archived_tasks(run_root(args.run_id), approach)
    if res is None:
        adir = _archived_approach_dir(args.run_id, approach)
        die(1, f"approach {approach} was never archived for run "
               f"{args.run_id} (no {adir / 'tasks.json'})")
    payload = {**res.payload, "approach": approach}
    if args.json:
        print(json.dumps(payload, indent=2))
        return
    notice = res.notice
    if notice:
        print(f"!! {notice}", file=sys.stderr)
    print(f"approach {approach} (archived): "
          f"{format_task_counts(res.counts)}")
    _print_task_lines(res.tasks, res.blocked_by)


def _cmd_tasks_all(args) -> None:
    """`ralphctl tasks <run> --all` (task 019, #24): every archived approach
    with its OWN completed/total counts, each taken from that approach's own
    archived `tasks.json` -- never the live plan's counts repeated under a
    different label. The rows are the hub's (`archived_approaches_list`)."""
    _require_run(args.run_id)
    rows = archived_approaches_list(run_root(args.run_id))["approaches"]
    if args.json:
        print(json.dumps({"approaches": rows}, indent=2))
        return
    if not rows:
        print(f"no archived approaches for run {args.run_id} yet",
              file=sys.stderr)
        return
    for row in rows:
        print(f"approach {row['approach']:02d}: {row['summary']}")


def cmd_tasks(args):
    approach = getattr(args, "approach", None)
    if approach is not None:
        _cmd_tasks_approach(args, approach)
        return
    if getattr(args, "all", False):
        _cmd_tasks_all(args)
        return
    live, tasks = _tasks_doc(args.run_id)
    if not live:
        print(_TASKS_SNAPSHOT_NOTICE, file=sys.stderr)
    # The stale/unreadable wording lives in `engine/state.py` next to the
    # reader (like `log_merge.NO_TRANSCRIPT`), so the live path -- where the
    # engine flagged the read -- and the on-disk path say the same sentence.
    notice = tasks_read_notice(tasks.get("tasksSource"), bool(tasks.get("tasksStale")))
    if notice:
        print(f"!! {notice}", file=sys.stderr)
    if args.json:
        print(json.dumps({**tasks, "live": live}, indent=2))
        return
    # Task 014 (#156, requirement A.4): the in-progress task's own progress
    # budget (status.json's `progressBudget`, task 013), fetched the same
    # live-with-on-disk-fallback way as everything else in this command.
    budget = _progress_budget_doc(args.run_id)
    _print_task_lines(tasks.get("tasks", []), tasks.get(TASK_BLOCKED_FIELD) or {}, budget)


# Task 040 (#6): what `ralphctl logs` says on stderr when it served the
# transcript from the run dir instead of the run's API. On stderr, never
# stdout, so `--raw` keeps its 1:1 wire contract and a pipe into jq/tee is
# unaffected; the wording matches the hub's own snapshot label (app.js
# `.lg-snapshot`) so both surfaces call the same thing by the same name.
_LOGS_SNAPSHOT_NOTICE = (
    "on-disk snapshot: the run's API is not reachable, showing the "
    "transcript recorded in the run dir")
_LOGS_SNAPSHOT_FOLLOW_NOTICE = _LOGS_SNAPSHOT_NOTICE + " (nothing to follow)"


def _snapshot_raw_text(run_id: str, iteration: int | None, tail: int) -> str:
    """The raw NDJSON `GET /logs` (or `GET /iterations/{n}/output`) would
    have served for this run dir, read straight off disk via the shared
    merge module -- i.e. byte-identical to what the engine serves from the
    inside (task 038)."""
    if iteration is not None:
        return "".join(_iteration_lines(run_root(run_id), iteration, tail=tail))
    return "".join(_merged_lines(run_root(run_id), tail=tail))


def _pretty_log_lines(text: str, tty: bool, tail: int) -> list[str]:
    """Render a raw NDJSON transcript to the lines pretty-mode `ralphctl
    logs` prints, trimmed to the last `tail` RENDERED lines (task 057).

    Task 041 (#6): when the render is empty the operator gets the explicit
    `log_merge.NO_TRANSCRIPT` marker instead of zero bytes of output, which
    is indistinguishable from a broken command. That happens for a run
    whose `iterations/` dir is empty (just started, or died before its
    first iteration was recorded) -- the single most likely moment for
    someone to run `logs` on it. The wording lives in `log_merge` so this
    surface and the hub's log tail (`ui_server.rendered_log_lines`) say the
    exact same thing. `--raw` deliberately does NOT get this line: it is a
    1:1 wire-format contract for machines, and an empty transcript is
    honestly zero events.
    """
    lines = _render_to_lines(text, tty, _new_render_state())
    if tail:
        lines = lines[-tail:]
    return lines or [NO_TRANSCRIPT]


def _logs_text(args, path: str, tail: int) -> tuple[bool, str]:
    """Fetch a log snapshot for `cmd_logs`, falling back to the on-disk
    merge when the run's API is unreachable (task 040, #6).

    A dead run is the case an operator most needs the transcript for (the
    container crashed -- what did the agent do last?), and the bytes are
    all right there in the run dir, so `logs` no longer dies with exit 4 on
    connection-refused. Returns `(live, raw_text)`; `live=False` callers
    must print `_LOGS_SNAPSHOT_NOTICE` on stderr. Exit 3 ("run not found")
    is still an error: no run dir means nothing to fall back to.
    """
    _require_run(args.run_id)
    # `api()` reports unreachability by printing to stderr and exiting 4;
    # here that is not an error but a fallback, so its message is buffered
    # and only replayed for the failures we still propagate (e.g. a 404
    # from `--iteration` on a live run, which exits 1).
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            return True, api(args.run_id, "GET", path, raw=True, timeout=30)
    except SystemExit as e:
        if e.code != 4:
            sys.stderr.write(err.getvalue())
            raise
        if isinstance(e, _NoEndpointExit):
            sys.stderr.write(err.getvalue())
        return False, _snapshot_raw_text(args.run_id, args.iteration, tail)


def _run_is_over(run_id: str) -> bool:
    """Whether the run's `status.json` has a terminal state."""
    try:
        status = read_run_json(run_root(run_id), "status.json", {})
    except (OSError, ValueError):
        return False
    return isinstance(status, dict) and status.get("state") in TERMINAL_STATES


def _api_reachable(run_id: str, timeout: int = 5) -> bool:
    """Whether `logs --follow` follows the run's API or prints the on-disk
    snapshot (task 040, #6).

    Needed by the *follow* paths only: a follow cannot discover
    unreachability the way a snapshot fetch does (`_logs_text`), because
    `_stream_logs` would have to fail mid-stream. `GET /status` is the
    smallest reply the engine serves, so a live run pays one tiny extra
    request. An HTTP *error* still counts as reachable -- something answered,
    so the real follow should run and report that error itself.

    The snapshot ends the command with exit 0, so it is chosen only when
    nothing listens (connection refused), there is no endpoint to ask (which
    is said on stderr) or the run is over: the slow engine of a run that goes
    on is followed.
    """
    try:
        with _open_engine(run_id, "/status", timeout=timeout):
            return True
    except _NoEndpoint as e:
        print(f"ralphctl: {e}", file=sys.stderr)
        return False
    except urllib.error.HTTPError:
        return True
    except (OSError, http.client.HTTPException) as e:
        # `URLError` and `TimeoutError` are both `OSError`s
        if isinstance(getattr(e, "reason", e), ConnectionRefusedError):
            return False
        return not _run_is_over(run_id)


def _print_log_snapshot(args, tail: int, tty: bool, following: bool) -> None:
    """Print the on-disk transcript for an unreachable run and say so on
    stderr (task 040, #6). `--raw` gets the merge verbatim (1:1 with the
    wire format `GET /logs` would have served); pretty mode renders it and
    trims to `tail` RENDERED lines exactly like the live path does."""
    if args.raw:
        text = _snapshot_raw_text(args.run_id, args.iteration, tail or 0)
        sys.stdout.write(text)
        if text and not text.endswith("\n"):
            print()
    else:
        text = _snapshot_raw_text(args.run_id, args.iteration, 0)
        for line in _pretty_log_lines(text, tty, tail or 0):
            print(line)
    print(f"ralphctl: {_LOGS_SNAPSHOT_FOLLOW_NOTICE if following else _LOGS_SNAPSHOT_NOTICE}",
          file=sys.stderr)


def cmd_logs(args):
    tty = sys.stdout.isatty()
    _require_run(args.run_id)
    _say_prefix_problem(args.run_id)
    # `--tail` has no default: bare `logs <id>` (no --follow) falls back to
    # tail 50; bare `-f`/`--follow` with no explicit count follows the
    # unbounded log from now on (no fixed snapshot size).
    tail = args.tail
    if tail is None and not args.follow:
        tail = 50
    base_path = (f"/iterations/{args.iteration}/output" if args.iteration is not None
                 else "/logs")

    if args.raw:
        # --raw semantics are unchanged from before task 057: 1 raw NDJSON
        # event == 1 line, and `tail`/`follow` are applied engine-side to
        # raw events exactly as `GET /logs?tail=N` already does -- this is
        # the machine-facing contract and must stay 1:1 with the wire
        # format, so there is nothing to trim CLI-side here.
        qs = []
        if tail:
            qs.append(f"tail={tail}")
        if args.follow:
            qs.append("follow=true")
        query = ("?" + "&".join(qs)) if qs else ""
        path = base_path + query
        if args.follow:
            # Task 040 (#6): nothing to follow on a dead run -- print the
            # on-disk snapshot and exit 0 with a notice, rather than dying
            # on connection-refused (exit 4) or, worse, hanging.
            if not _api_reachable(args.run_id):
                _print_log_snapshot(args, tail or 0, tty, following=True)
                return
            # Task 002: Ctrl+C during a follow is a normal user-requested
            # stop, not a crash -- caught here (rather than left to
            # Python's default handler) so it exits with no traceback at
            # the single documented code (docs/cli.md), instead of a
            # traceback + implicit exit code 1.
            #
            # Task 016: `_TerminalModeGuard` owns termios save/restore for
            # the whole follow, in this (main) thread, so restoration
            # happens on every exit path -- including this very
            # `KeyboardInterrupt` -- not just the ones a background
            # thread's `finally` might have gotten to run before the
            # process died.
            try:
                with _TerminalModeGuard():
                    _stream_logs(args, path, tty)
            except KeyboardInterrupt:
                sys.exit(_SIGINT_EXIT_CODE)
            return
        live, text = _logs_text(args, path, tail or 0)
        sys.stdout.write(text)
        if text and not text.endswith("\n"):
            print()
        if not live:
            print(f"ralphctl: {_LOGS_SNAPSHOT_NOTICE}", file=sys.stderr)
        return

    # Pretty mode: `-N`/`--tail N` means N RENDERED lines -- what the
    # operator actually sees -- not N raw NDJSON events (task 057). The
    # renderer collapses/skips many raw event types (e.g. a burst of
    # `toolcall_delta` events becomes one one-liner), so trimming raw
    # events BEFORE rendering (as the engine's own `tail=` query param
    # does) yields a wildly variable, much-smaller-than-N visible line
    # count. Fix: always fetch the FULL raw transcript from the engine
    # (no tail param), render every line, THEN trim to exactly N rendered
    # lines. Iteration/phase boundary headers count toward N like any
    # other rendered line (see docs/cli.md).
    if not args.follow:
        # tail=0 for the on-disk fallback too: in pretty mode the trim is
        # applied to RENDERED lines below, never to raw events.
        live, full_text = _logs_text(args, base_path, 0)
        for line in _pretty_log_lines(full_text, tty, tail or 0):
            print(line)
        if not live:
            print(f"ralphctl: {_LOGS_SNAPSHOT_NOTICE}", file=sys.stderr)
        return

    if not _api_reachable(args.run_id):  # task 040 (#6), see the --raw branch
        _print_log_snapshot(args, tail or 0, tty, following=True)
        return

    try:
        with _TerminalModeGuard():
            _stream_logs_pretty_tailed(args, base_path, tty, tail)
    except KeyboardInterrupt:
        sys.exit(_SIGINT_EXIT_CODE)


# Task 019 (#18.1): what `ralphctl iteration` says when the asked-for
# iteration is not in the run dir. Exit 1 (generic error), the same code the
# live `logs --iteration <n>` path already exits with when the engine answers
# 404 for it -- "run not found" (3) is a different fact and stays reserved for
# a run dir that does not exist at all.
def _iteration_span(numbers: list[int]) -> str:
    if not numbers:
        return "none recorded yet"
    if len(numbers) == 1:
        return str(numbers[0])
    return f"1..{numbers[-1]}" if numbers == list(range(1, numbers[-1] + 1)) \
        else ", ".join(str(n) for n in numbers)


def cmd_iteration(args):
    """One iteration's own story, in three LABELLED regions (task 020, #81):
    outcome (`meta.json`) FIRST -- phase, model, timestamps, duration, exit
    reason, tokens and cost -- then input (`prompt.md`) then logs (the full
    transcript). The hub's iteration dialog renders
    the very same `state.iteration_detail_text` block (task 020, #18.1/#81).

    Purely on-disk: `iterations/NNNN/meta.json`, `prompt.md` and that
    iteration's transcript are written by the engine into the run dir, so
    this works identically for a running job and for one whose container is
    long gone -- there is nothing to fall back from, hence no `--live`-style
    notice (see `state.iteration_detail`).
    """
    _require_run(args.run_id)
    root = run_root(args.run_id)
    detail = iteration_detail(root, args.number)
    if detail is None:
        die(1, f"run {args.run_id} has no iteration {args.number} "
               f"(iterations on disk: {_iteration_span(iteration_numbers(root))})")
    tty = sys.stdout.isatty()
    log_lines = None
    if not args.no_log:
        # The transcript goes through the same merge + renderer `ralphctl logs
        # --iteration N` uses, so the two commands cannot render the same
        # events differently; `--json` never gets ANSI (tty=False).
        raw = _snapshot_raw_text(args.run_id, args.number, 0)
        log_lines = _pretty_log_lines(raw, tty and not args.json, 0)
    prompt_text = read_iteration_prompt(root, args.number)

    if args.json:
        doc = {"runId": args.run_id, **detail, "promptText": prompt_text}
        # `log` is absent (not empty) with --no-log: an empty list would claim
        # the iteration produced no transcript.
        if log_lines is not None:
            doc["log"] = log_lines
        print(json.dumps(doc, indent=2))
        return

    it_line = f"run:       {args.run_id}"
    # Task 020/#81: the labelled three-region block is worded ONCE, in
    # `state.iteration_detail_text`, and shown verbatim by the hub's
    # iteration dialog too -- only this `run:` line (the id the operator
    # typed) belongs to the CLI.
    lines = [it_line] + iteration_detail_text(
        detail, prompt_text=prompt_text, log_lines=log_lines)
    print("\n".join(lines))


def cmd_fault(args):
    """Why this run is (or last was) in trouble (task 025, #18.4).

    `faultClass: "infra"` on its own is a verdict without an argument: it says
    the engine blamed the endpoint, not WHICH signature from
    `engine/faults.py`' table fired, how far up the retry ladder the run has
    climbed, or how much of the outage budget is already spent. Reading those
    three facts used to mean knowing the signature table by heart, grepping
    `events.jsonl` for `infra_retry` and doing the budget arithmetic by hand.

    The join and its wording live in `state.fault_explanation` /
    `state.fault_summary_lines`, so the hub's fault dialog (task 026) explains
    the same fault in the same words.

    Purely on-disk, like `ralphctl iteration`/`docs`/`artifacts`: status.json,
    events.jsonl and the iteration metas are the engine's own writes, so a live
    run and one whose container is long gone read identically -- there is
    nothing to fall back from, hence no snapshot notice.
    """
    _require_run(args.run_id)
    exp = fault_explanation(run_root(args.run_id))
    if args.json:
        # `text` is the same complete rendering the human output prints (and
        # the hub dialog shows), `summaryLines` its lines -- the `docs`/
        # `artifacts` shape.
        print(json.dumps({"runId": args.run_id, **exp,
                          "text": fault_text(exp)}, indent=2))
        return
    print("\n".join([f"run:       {args.run_id}", *exp["summaryLines"]]))


def _cost_spend_caps(job_path: Path, root: Path) -> list[dict]:
    """The cost entries of a run's spend caps (#321), `[]` for a run with no
    caps or no job.yaml."""
    if not job_path.is_file():
        return []
    status = read_run_json(root, "status.json")
    return spend_caps_mod.run_entries(JobConfig.load(job_path), status, cost=True,
                                      run_root=root)


def cmd_cost(args):
    """What this run spent, per phase and per approach (task 027, #18.5).

    `ralphctl status` prints one headline number and (historically) a
    three-phase parenthetical; status.json's `usage` has carried `byPhase` and
    `byApproach` buckets all along, so "which phase burned the tokens" and
    "how much of this figure is actually known" only ever needed joining up and
    wording. Both live in `state.cost_breakdown` / `cost_breakdown_lines`, so
    task 028's hub dialog shows the same block in the same words, and the
    headline stays the very `costDisplay` string `status` and the hub's usage
    card print -- a breakdown can never disagree with the number beside it.

    Purely on-disk, like `ralphctl iteration`/`docs`/`artifacts`/`fault`:
    status.json is the engine's own atomic write, so a live run and one whose
    container is long gone read identically -- nothing to fall back from, hence
    no snapshot notice.
    """
    _require_run(args.run_id)
    bd = cost_breakdown(run_root(args.run_id),
                        _cost_spend_caps(config_root(args.run_id) / "job.yaml",
                                         run_root(args.run_id)))
    if args.json:
        # `text` is the same complete rendering the human output prints (and
        # the hub dialog shows), `summaryLines` its lines -- the `fault`/
        # `docs`/`artifacts` shape.
        print(json.dumps({"runId": args.run_id, **bd,
                          "text": cost_breakdown_text(bd)}, indent=2))
        return
    print("\n".join([f"run:       {args.run_id}", *bd["summaryLines"]]))

class _TerminalModeGuard:
    """Task 016: owns termios save/restore for `ralphctl logs -f` on a
    TTY, in the MAIN thread, for the entire duration of the follow loop.

    Before this existed, save/restore lived inside `_QuitWatcher`, a
    background daemon thread -- but a main-thread `KeyboardInterrupt` (or
    `SystemExit`) can unwind and terminate the process before that
    thread's own `finally` ever gets scheduled to run, stranding the
    terminal in cbreak/no-echo mode after Ctrl+C. Termios state is a
    property of the terminal, not of any one thread, so ownership belongs
    to whichever code path is guaranteed to run to completion around the
    whole follow -- that is the main thread's `with` block here, entered
    once before `_QuitWatcher` (or anything else) touches stdin and
    exited via `finally` semantics on ANY exit path: normal return,
    `KeyboardInterrupt`, `SystemExit`, or an arbitrary exception.

    SIGTERM (e.g. a plain `kill <pid>`) is also handled: a handler is
    installed for the guard's lifetime that raises `SystemExit` so the
    signal turns into an ordinary Python exception unwinding through this
    `with` block's `__exit__`, instead of the default SIGTERM action
    (immediate process termination with zero Python-level cleanup, which
    would strand the terminal exactly like the old thread-owned design).

    `restore()` is idempotent -- safe to call more than once (guarded by
    `_active`) -- because an `atexit` hook is ALSO registered as a
    belt-and-braces last resort in case some future exit path manages to
    skip `__exit__` entirely (e.g. `os._exit`); calling both `__exit__`
    and the atexit hook in the ordinary case must not double-apply or
    error.

    Never activates on a non-TTY stdin: `sys.stdin.isatty()` is checked
    once up front, matching `_QuitWatcher`'s own longstanding rule that a
    piped/redirected follow never touches stdin at all."""

    def __init__(self) -> None:
        self._fd: int | None = None
        self._old_attrs = None
        self._active = False
        self._prev_sigterm = None

    @property
    def active(self) -> bool:
        return self._active

    def __enter__(self) -> Self:
        if not sys.stdin.isatty():
            return self
        fd = sys.stdin.fileno()
        try:
            old_attrs = termios.tcgetattr(fd)
        except (termios.error, OSError):
            return self
        self._fd = fd
        self._old_attrs = old_attrs
        self._active = True
        atexit.register(self.restore)
        with contextlib.suppress(termios.error, OSError):
            tty_module.setcbreak(fd)
        with contextlib.suppress(ValueError):
            # ValueError: signal only works in the main thread -- if this
            # is ever entered off-thread, skip SIGTERM handling rather
            # than crash; termios restore below still applies.
            self._prev_sigterm = signal.signal(signal.SIGTERM, self._on_sigterm)
        return self

    @staticmethod
    def _on_sigterm(signum, frame) -> None:
        raise SystemExit(128 + signal.SIGTERM)

    def restore(self) -> None:
        """Idempotent: a second call (e.g. from the belt-and-braces
        `atexit` hook after `__exit__` already ran) is a safe no-op."""
        if not self._active:
            return
        self._active = False
        with contextlib.suppress(termios.error, OSError):
            termios.tcsetattr(self._fd, termios.TCSADRAIN, self._old_attrs)

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.restore()
        if self._prev_sigterm is not None:
            with contextlib.suppress(ValueError):
                signal.signal(signal.SIGTERM, self._prev_sigterm)
            self._prev_sigterm = None
        return False


class _QuitWatcher:
    """Task 002: while `ralphctl logs -f` follows on a TTY, watch stdin in
    a background thread for a single 'q' keypress and, on seeing one,
    close the open HTTP response to unblock the main thread's blocking
    line-iteration loop -- a clean, user-requested stop, not an error.

    Deliberately never started on a non-TTY stdin (piped/redirected): the
    caller only constructs/starts this when `sys.stdin.isatty()`, so a
    piped `logs -f` never touches stdin and can never block waiting for a
    key that will never come.

    Task 016: this thread no longer owns or restores termios state at
    all -- cbreak mode is entered once, up front, by `_TerminalModeGuard`
    in the main thread (which also owns restoring it on every exit path),
    so this watcher's only job is reading keys. Leaving signal generation
    (Ctrl+C -> SIGINT) to the terminal driver exactly as normal, this
    watcher does not need to handle Ctrl+C itself -- the ordinary
    KeyboardInterrupt path (see `cmd_logs`) does."""

    def __init__(self, resp):
        self.resp = resp
        self.quit = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                ch = sys.stdin.read(1)
                if not ch:
                    return
                if ch in ("q", "Q"):
                    self.quit = True
                    with contextlib.suppress(Exception):
                        self.resp.close()
                    return
        except Exception:
            return


class _StreamCut(Exception):
    """A followed stream broke off before the engine ended it."""


def _body_is_whole(resp) -> bool:
    """Whether the framing of a response that has been read to its end says
    that all of its body arrived.

    Reading raises for a chunked body that stops before its last chunk, but
    `read1` ends silently on one shorter than its `Content-Length`, which
    leaves `length` above 0. A response with neither framing cannot tell a cut
    from its end, so it is not known to be whole.
    """
    return resp.chunked or resp.length == 0


def _die_if_cut(run_id: str) -> None:
    """A follow's response was not whole: exit 4 with the one line that says
    so, unless the run is over."""
    if not _run_is_over(run_id):
        die(4, "output is incomplete: the connection to the run's API ended")


def _read_backlog(run_id: str, resp) -> tuple[list[bytes], bool]:
    """The lines of the backlog of a follow, and whether all of it arrived.

    A response that is not whole exits 4 while the run is not over. Of one for
    a run that is over, every complete line is returned and an unfinished last
    one is not. Not `resp.read()`, which keeps no line of a chunk that never
    ends.
    """
    lines: list[bytes] = []
    try:
        for line in _follow_lines(resp):
            lines.append(line)
    except _StreamCut:
        _die_if_cut(run_id)
        return lines, False
    return lines, True


def _follow_lines(resp):
    """The lines of a followed response, each as soon as it has arrived.

    Not `for line in resp`: that ends silently on a chunked stream cut between
    two chunks, as if the engine had ended it. `read1` raises for every
    chunked stream that stops before its last chunk. Raises `_StreamCut` also
    when the reading ends and the body is not whole (`_body_is_whole`); an
    unfinished last line is then not handed out.
    """
    pending = bytearray()
    while True:
        try:
            data = resp.read1(65536)
        except (OSError, ValueError, AttributeError,
                http.client.HTTPException) as e:
            raise _StreamCut from e
        if not data:
            break
        pending += data
        if b"\n" in data:
            *lines, pending = pending.split(b"\n")
            yield from lines
    if not _body_is_whole(resp):
        raise _StreamCut
    if pending:
        yield pending


def _stream_logs(args, path: str, tty: bool, state: dict | None = None,
                  skip_lines: int = 0) -> None:
    """Open `path` (a `/logs...follow=true...` or
    `/iterations/N/output...follow=true...` URL) and render/print each
    NDJSON line as it arrives off the open connection, instead of waiting
    for the response body to finish (which -- for follow=true -- only
    happens once the job itself terminates). Reading what has arrived
    (`_follow_lines`, rather than calling `.read()`) is what makes this
    genuinely live: each `yield` on the engine's StreamingResponse side is
    delivered as its own HTTP chunk, and a line is returned as soon as it is
    complete, not only at EOF.

    A stream the engine ends returns. One that is cut, or whose framing does
    not say that it is whole, while the run is not over exits 4 with one line
    on stderr; nothing is reconnected.

    `skip_lines`, if given, discards that many raw lines off the front of
    the stream before rendering/printing anything -- used by
    `_stream_logs_pretty_tailed` (task 057) to resume a live follow right
    after a backlog that was already fetched/rendered/printed separately,
    without re-showing (or losing) a single line: the transcript only
    ever grows, so a fresh snapshot's first `skip_lines` raw lines are
    always identical to the ones already consumed.

    Task 002: on a TTY, a background `_QuitWatcher` lets 'q' end the
    follow cleanly (return, no error) by closing `resp`; on a non-TTY
    stdin no watcher is ever started, so piped/redirected follows never
    touch stdin. Ctrl+C (KeyboardInterrupt) is deliberately NOT caught
    here -- it propagates to `cmd_logs`, which turns it into a clean,
    traceback-free exit at the documented `_SIGINT_EXIT_CODE`."""
    if state is None:
        state = _new_render_state()
    skipped = 0
    watcher: _QuitWatcher | None = None
    try:
        with _open_engine(args.run_id, path, timeout=3600) as resp:
            if sys.stdin.isatty():
                watcher = _QuitWatcher(resp)
                watcher.start()
            try:
                for raw_bytes in _follow_lines(resp):
                    if skipped < skip_lines:
                        skipped += 1
                        continue
                    line = raw_bytes.decode().rstrip("\n")
                    if not line:
                        continue
                    if args.raw:
                        print(line, flush=True)
                    else:
                        _render_log_line(line, tty, state, live=True)
                        sys.stdout.flush()
            finally:
                if watcher is not None:
                    watcher.stop()
    except _NoEndpoint as e:
        die(4, str(e))
    except _StreamCut:
        if watcher is not None and watcher.quit:
            return  # our own close, see below
        _die_if_cut(args.run_id)
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError,
            ValueError, AttributeError, http.client.HTTPException) as e:
        if watcher is not None and watcher.quit:
            return  # 'q' pressed -- closing resp to unblock the loop
                    # above is expected to surface as exactly this kind
                    # of "connection/file closed" exception -- including,
                    # per Python's chunked-transfer decoder, a bare
                    # AttributeError (`self.fp` -- the underlying socket
                    # file object -- can already be None by the time the
                    # main thread's blocking `read1` notices the
                    # close, if the watcher thread's
                    # `resp.close()` lands mid-chunk-read) -- not an
                    # error. AttributeError is only ever swallowed here
                    # when `watcher.quit` is set, i.e. genuinely caused by
                    # OUR OWN 'q'-triggered close; any other AttributeError
                    # still surfaces below via `die`.
        die(4, f"API unreachable: {e}")


def _stream_logs_pretty_tailed(args, base_path: str, tty: bool, tail: int | None) -> None:
    """Follow+pretty (task 057): show exactly `tail` RENDERED backlog lines
    -- computed by fetching the FULL raw transcript, rendering it, and
    trimming AFTER rendering, same as the bounded path -- then keep the
    SAME render state and continue live from a fresh follow=true
    connection, skipping the raw lines already consumed by the backlog
    fetch so nothing is double-rendered or dropped (see `_stream_logs`).
    A backlog that was cut, of a run that is over, is shown and not followed.

    The follow connection is opened with an explicit huge `tail=` value
    (`_FULL_BACKLOG_TAIL`) rather than no `tail` param at all: `GET /logs`
    replays its full untailed snapshot either way, but `GET
    /iterations/{n}/output` has the OPPOSITE default -- no `tail` param
    there means "seek straight to EOF, replay nothing" -- so a bare
    `follow=true` would silently skip straight to only-new-lines and the
    `skip_lines` accounting above would eat genuinely-new content. A tail
    value far larger than any real transcript forces both endpoints to
    replay their full current backlog uniformly before continuing live."""
    lines, whole = api(args.run_id, "GET", base_path, binary=True, timeout=30,
                       read=functools.partial(_read_backlog, args.run_id))
    full_text = b"".join(line + b"\n" for line in lines).decode()
    state = _new_render_state()
    backlog = _render_to_lines(full_text, tty, state)
    if tail:
        backlog = backlog[-tail:]
    for line in backlog:
        print(line)
    # Approach-4 task 010: the backlog above is rendered BUFFERED
    # (`live=False`), which prints nothing for a tool call that has
    # started but not finished, and the live continuation below skips
    # every raw line the backlog already consumed -- so a call in flight
    # at attach time used to lose its invocation line in the gap between
    # the two. Print those pending invocations here, once, before the
    # live stream resumes.
    _render_pending_tool_invocations(state, tty)
    sys.stdout.flush()
    if not whole:
        return  # the run is over, and its engine may be gone: nothing to follow
    _stream_logs(args, f"{base_path}?follow=true&tail={_FULL_BACKLOG_TAIL}", tty,
                 state=state, skip_lines=len(lines))


def cmd_watch(args):
    _say_prefix_problem(args.run_id)
    if not args.json:       # each line there is one event
        status = read_run_json(run_root(args.run_id), "status.json", {})
        for line in _format_waiting_lines(_waiting_list(args.run_id, status)):
            print(line, flush=True)
    _follow_events(args, args.run_id)


# ---------------------------------------------------------------- skills
#
# `ralphctl skills install` (task 022, requirement R, #88) is the ONE action
# under this verb that takes no run id -- it installs the shipped operator
# skill (`skills/ralphd/SKILL.md`, this repo's own guide for a coding agent
# to *drive* ralphctl) onto the local machine, rather than managing a run's
# skill inventory over the API. `run_id` is `nargs="?"` on the parser for
# exactly this reason: `ralphctl skills install ...` and `ralphctl skills
# <run-id> ls|get|add|rm` share one subparsers tree and argparse resolves
# which positional the single leading token fills correctly on its own (a
# bare `install` satisfies the required subparsers action, leaving run_id
# unset) -- see the parser construction below for the two-line proof.

_SKILL_INSTALL_NAME = "ralphd"
_SKILL_INSTALL_STAMP = ".ralphd-skill-stamp.json"


def _skill_discoverable(path: Path) -> bool:
    """The agent's own discoverability rule (#83's lesson, restated for R):
    a directory containing `SKILL.md`. `install` calls this AFTER placing
    the copy and reports what it found, rather than reporting success
    because the copy call returned; `doctor` (task 023) calls the same
    function so the two surfaces can never disagree about what
    'discoverable' means."""
    return path.is_dir() and (path / "SKILL.md").is_file()


def _skills_install_source_dir() -> Path:
    """Locate this install's copy of `skills/ralphd` on disk.

    A checkout wins (same precedence `find_inputs` uses for the image
    inputs): if this is a checkout, its `skills/ralphd` is the live source.
    Otherwise (task 023) fall back to the packaged copy the wheel ships at
    `ralphd/_image/skills/ralphd` (`image.packaged_skill_dir`) -- so a real
    `pipx install ralphd` now has a real source instead of the refusal this
    used to be the only wheel behaviour.
    """
    root = image.source_root()
    if root is not None:
        src = root / "skills" / _SKILL_INSTALL_NAME
        if not (src / "SKILL.md").is_file():
            die(2, f"skills install: {src} has no SKILL.md")
        return src
    packaged = image.packaged_skill_dir(_SKILL_INSTALL_NAME)
    if packaged is not None:
        return packaged
    die(2, "skills install: no source checkout and no packaged skills/ralphd "
           "found in this install -- reinstall ralphd to get its skill data")


def _auto_detect_skills_install_target(home: Path) -> Path:
    """Pick an install target when `--target` is not given.

    Preference order: an agent's skills/ dir that already has content wins
    (don't create a second home for the same agent); then an agent whose
    config dir exists but has no skills/ yet; and only when NEITHER agent
    has ever been set up on this machine does this default to
    `~/.pi/agent/skills` -- ralphd's own skill
    (`skills/ralphd/SKILL.md`) is written for a pi-driven agent first, so
    that is the sane default when there is nothing on disk to detect at
    all. pi is checked before claude at every tier so the two agents never
    race for a default; a caller who wants the other one uses `--target`.
    """
    pi_skills = home / ".pi" / "agent" / "skills"
    claude_skills = home / ".claude" / "skills"
    if pi_skills.is_dir():
        return pi_skills
    if claude_skills.is_dir():
        return claude_skills
    if (home / ".pi" / "agent").is_dir():
        return pi_skills
    if (home / ".claude").is_dir():
        return claude_skills
    return pi_skills


def _skill_tree_hash(d: Path, *, exclude: str | None = None) -> str:
    """A deterministic content hash of every file under `d`, in sorted
    relative-path order, skipping a top-level file named `exclude` (the
    stamp file itself so hashing the destination doesn't hash its own
    record of the last hash). Used both to stamp what `install` placed and
    to tell, on a later `install`, whether the target still matches that
    stamp -- i.e. whether it was locally modified since."""
    h = hashlib.sha256()
    for p in sorted(d.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(d).as_posix()
        if exclude is not None and rel == exclude:
            continue
        h.update(rel.encode())
        h.update(b"\0")
        h.update(p.read_bytes())
    return h.hexdigest()


def _read_skill_install_stamp(dest: Path) -> dict | None:
    p = dest / _SKILL_INSTALL_STAMP
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text())
    except (json.JSONDecodeError, OSError):
        return None


# The three states `ralphctl doctor` reports for the operator skill (task
# 023, requirement R). Vocabulary, so doctor and its test agree on the exact
# words rather than each spelling "not installed" its own way.
OPERATOR_SKILL_INSTALLED = "installed"
OPERATOR_SKILL_MISSING = "missing"
OPERATOR_SKILL_STALE = "stale"


def _operator_skill_status(home: Path) -> dict:
    """installed / missing / stale for `ralphctl doctor`'s operator-skill
    line (task 023, requirement R).

    Checks the same two agent layouts `install` auto-detects, pi first --
    the same order, so doctor and install can never disagree about where the
    skill lives -- and reports on whichever one is actually discoverable
    (`_skill_discoverable`, the same rule `install` verifies its own copy
    against) rather than only the one `install` would default to. `missing`
    when neither is discoverable; otherwise `stale` when the install stamp's
    recorded version differs from this `ralphctl`'s own `__version__`
    (`installedVersion` names it, for the "(built from 0.x.y)" line), and
    `installed` when it matches -- or when there is no stamp at all (a skill
    placed some other way than `ralphctl skills install`; there is no
    version to call stale against, so this does not guess one).
    """
    for dest in (home / ".pi" / "agent" / "skills" / _SKILL_INSTALL_NAME,
                home / ".claude" / "skills" / _SKILL_INSTALL_NAME):
        if _skill_discoverable(dest):
            stamp = _read_skill_install_stamp(dest)
            installed_version = stamp.get("version") if stamp else None
            if installed_version is not None and installed_version != __version__:
                status = OPERATOR_SKILL_STALE
            else:
                status = OPERATOR_SKILL_INSTALLED
            return {"status": status, "path": str(dest),
                    "installedVersion": installed_version}
    return {"status": OPERATOR_SKILL_MISSING, "path": None,
            "installedVersion": None}


def cmd_skills_install(args):
    """Copy `skills/ralphd` to a local agent skills dir; refuse a local
    edit unless `--force`; verify discoverability rather than trusting the
    copy returned (task 022, requirement R)."""
    home = Path(os.environ.get("HOME") or os.path.expanduser("~"))
    src = _skills_install_source_dir()
    target_dir = (Path(args.target).expanduser().resolve() if args.target
                  else _auto_detect_skills_install_target(home))
    dest = target_dir / _SKILL_INSTALL_NAME

    source_hash = _skill_tree_hash(src)
    if dest.exists():
        stamp = _read_skill_install_stamp(dest)
        installed_hash = _skill_tree_hash(dest, exclude=_SKILL_INSTALL_STAMP)
        if (stamp is None or stamp.get("sourceHash") != installed_hash) \
                and not args.force:
            die(2, f"skills install: {dest} differs from what was last "
                   f"installed by ralphctl (local modification) -- rerun "
                   f"with --force to overwrite")

    target_dir.mkdir(parents=True, exist_ok=True)
    staging = dest.with_name(dest.name + ".installing")
    if staging.exists():
        shutil.rmtree(staging)
    shutil.copytree(src, staging)
    if dest.exists():
        shutil.rmtree(dest)
    staging.rename(dest)
    (dest / _SKILL_INSTALL_STAMP).write_text(
        json.dumps({"version": __version__, "sourceHash": source_hash},
                   indent=2) + "\n")

    verified = _skill_discoverable(dest)
    if not verified:
        die(1, f"skills install: placed at {dest} but it is not "
               f"discoverable (no SKILL.md there) -- the copy did not land "
               f"cleanly")
    out(args, {"target": str(dest), "verified": True},
        f"installed '{_SKILL_INSTALL_NAME}' to {dest} -- verified "
        f"discoverable (directory contains SKILL.md)")


def cmd_skills(args):
    if args.action == "install":
        cmd_skills_install(args)
        return
    if not args.run_id:
        die(2, "skills: a run id is required for ls|get|add|rm "
               "(only 'install' takes none)")
    _require_run(args.run_id)
    if args.action == "ls":
        skills = api(args.run_id, "GET", "/config/skills")
        if args.json:
            print(json.dumps(skills, indent=2))
        else:
            for s in skills:
                print(f"{s.get('name'):<24} {s.get('origin'):<8} "
                     f"{s.get('fileCount', '?')} file(s)")
            if not skills:
                print("(no skills)")
    elif args.action == "get":
        body = api(args.run_id, "GET", f"/config/skills/{args.name}", binary=True)
        dest = Path(args.dest)
        try:
            with tarfile.open(fileobj=io.BytesIO(body), mode="r:*") as tf:
                check_skill_members(tf, dest)
                dest.mkdir(parents=True, exist_ok=True)
                tf.extractall(dest, filter="data")
        except (InvalidSkillTar, tarfile.TarError) as exc:
            die(1, f"skills get: the archive of skill {args.name!r} is refused: {exc}")
        out(args, {"name": args.name, "dest": str(dest)},
            f"skill '{args.name}' written to {dest}")
    elif args.action == "add":
        src = Path(args.dir).expanduser().resolve()
        if not (src / "SKILL.md").is_file():
            die(2, f"skills add: {src} has no SKILL.md")
        body = _tar_skill_dir(src)
        api(args.run_id, "PUT", f"/config/skills/{src.name}", data=body,
           content_type="application/x-tar")
        out(args, {"added": src.name}, f"skill '{src.name}' uploaded")
    elif args.action == "rm":
        api(args.run_id, "DELETE", f"/config/skills/{args.name}")
        out(args, {"removed": args.name}, f"skill '{args.name}' removed")


# ---------------------------------------------------------------- creds
def _creds_kind_path(name: str, kind: str) -> str:
    """`/config/creds/<name>` plus `?kind=vars` for a `.vars` entry (the env
    kind is the engine's default, so its URL is unchanged)."""
    return f"/config/creds/{name}" + ("" if kind == "env" else f"?kind={kind}")


def cmd_creds(args):
    _require_run(args.run_id)
    kind = getattr(args, "kind", None)
    if args.action == "add":
        src = Path(args.file).expanduser().resolve()
        suffix_kind = src.suffix[1:] if src.suffix in (".env", ".vars") else None
        if suffix_kind is None:
            die(2, f"creds add: {src} is not a *.env or *.vars file")
        if kind and kind != suffix_kind:
            die(2, f"creds add: --kind {kind} does not match {src.name}")
        kind = suffix_kind
    kind = kind or "env"
    if args.action == "ls":
        creds = api(args.run_id, "GET",
                    "/config/creds" + ("" if kind == "env" else f"?kind={kind}"))
        if args.json:
            print(json.dumps(creds, indent=2))
        else:
            for c in creds:
                print(f"{c.get('name'):<24} {c.get('size', '?')} byte(s)")
            if not creds:
                print("(no creds)")
    elif args.action == "get":
        body = api(args.run_id, "GET", _creds_kind_path(args.name, kind), raw=True)
        print(body, end="" if body.endswith("\n") else "\n")
    elif args.action == "add":
        if not src.is_file():
            die(2, f"creds add: {src} does not exist")
        name = src.stem
        api(args.run_id, "PUT", _creds_kind_path(name, kind), data=src.read_bytes(),
           content_type="text/plain")
        out(args, {"added": name, "kind": kind},
            f"credential '{name}' ({kind}) uploaded")
    elif args.action == "rm":
        api(args.run_id, "DELETE", _creds_kind_path(args.name, kind))
        out(args, {"removed": args.name, "kind": kind},
            f"credential '{args.name}' ({kind}) removed")


# ---------------------------------------------------------------- prompts
# Kept in sync with `PROMPT_NAMES` in `src/ralphd/engine/config.py` -- the
# CLI validates client-side *before* any HTTP call (exit 2, mirrors the
# skills/creds local-validation style), while the engine also enforces the
# same set server-side (422). Deliberately not importing the engine package
# here: ralphctl runs on the host, the engine runs inside the job container.
PROMPT_NAMES = ("planning", "worker", "review", "task-verify")


def cmd_prompts(args):
    _require_run(args.run_id)
    if args.action == "ls":
        prompts = api(args.run_id, "GET", "/config/prompts")
        if args.json:
            print(json.dumps(prompts, indent=2))
        else:
            for p in prompts:
                print(f"{p.get('name'):<12} {p.get('source')}")
    elif args.action == "set":
        if args.phase not in PROMPT_NAMES:
            die(2, f"prompts set: invalid phase '{args.phase}' -- must be one "
                   f"of: {', '.join(PROMPT_NAMES)}")
        src = Path(args.file).expanduser().resolve()
        if not src.is_file():
            die(2, f"prompts set: {src} does not exist")
        text = src.read_bytes()
        if not text.strip():
            die(2, f"prompts set: {src} is empty")
        api(args.run_id, "PUT", f"/config/prompts/{args.phase}", data=text,
           content_type="text/plain")
        out(args, {"phase": args.phase}, f"prompt '{args.phase}' overridden")


# ---------------------------------------------------------------- llm
def cmd_llm(args):
    if args.llm_action == "profiles":
        names = ["host", "none", *llm_profiles.list_profile_names(registry())]
        if args.json:
            print(json.dumps(
                [{"name": n, "builtin": n in ("host", "none")} for n in names],
                indent=2))
        else:
            for n in names:
                print(f"{n}{' (builtin)' if n in ('host', 'none') else ''}")
    elif args.llm_action == "show":
        if args.name in ("host", "none"):
            doc = {"name": args.name, "builtin": True}
            out(args, doc,
                f"'{args.name}' is a built-in profile (see docs/llm-profiles.md) "
                f"-- nothing to resolve.")
            return
        path = llm_profiles.profile_path(registry(), args.name)
        if not path.is_file():
            die(3, f"llm profile '{args.name}' not found (looked for {path})")
        try:
            resolved = llm_profiles.resolve_profile(args.name, registry(), redact=True)
        except llm_profiles.ProfileError as e:
            die(1, str(e))
        doc = {"name": args.name, "builtin": False, **resolved}
        if args.json:
            print(json.dumps(doc, indent=2))
        else:
            print(f"profile: {args.name}")
            print(f"description: {doc.get('description') or '(none)'}")
            print(f"model: {doc.get('model') or '(unset)'}")
            print(f"fast_model: {doc.get('fast_model') or '(unset)'}")
            print(f"price_strategy: {doc.get('price_strategy') or '(unset)'}")
            _b = doc.get("billing") or {}
            print(f"billing: {_b.get('payer')} ({_b.get('basis')})")
            print(f"harness: {doc.get('harness') or 'pi'}")
            print(f"builtin_providers: "
                  f"{', '.join(doc.get('builtin_providers') or []) or '(none)'}")
            print("env:")
            for k, v in doc["env"].items():
                print(f"  {k} = {v}")
            if not doc["env"]:
                print("  (none)")
            print("mounts:")
            for m in doc["mounts"]:
                print(f"  {m}")
            if not doc["mounts"]:
                print("  (none)")
            print("pi:")
            print(json.dumps(doc["pi"], indent=2) if doc["pi"] else "  (none)")
    elif args.llm_action == "test":
        _cmd_llm_test(args)


def _llm_test_resolve(name: str) -> dict:
    """Resolve profile `name` for `ralphctl llm test`, unredacted (this runs
    entirely on the host, same trust level as `start`). Returns
    ``{"model", "env", "mounts", "pi", "pi_dir", "harness",
    "builtin_providers"}``: `pi` is a named profile's `pi:` fragment and
    `pi_dir` the host's `~/.pi/agent` for `host` (staged like `start --llm
    host` stages it, `_llm_test_stage_pi`). Built-ins never fail to resolve
    (nothing to read); a named profile dies exactly like `start`/`show`
    (exit 3 unknown name, exit 1 unresolvable reference) with the same
    diagnostic."""
    resolved = {"model": None, "env": {}, "mounts": [], "pi": None,
                "pi_dir": None, "harness": DEFAULT_HARNESS,
                "builtin_providers": [], "provider_decls": {},
                "anthropic_compatible": {}}
    if name == "none":
        return resolved
    if name == "host":
        env = {var: os.environ[var] for var in HOST_LLM_ENV if os.environ.get(var)}
        mounts = []
        aws = Path.home() / ".aws"
        if aws.is_dir():
            mounts.append(f"{aws}:/home/agent/.aws:ro")
        pi_dir = Path.home() / ".pi" / "agent"
        return {**resolved, "env": env, "mounts": mounts, "pi_dir": pi_dir}
    path = llm_profiles.profile_path(registry(), name)
    if not path.is_file():
        die(3, f"llm profile '{name}' not found (looked for {path})")
    try:
        profile = llm_profiles.resolve_profile(name, registry())
    except llm_profiles.ProfileError as e:
        die(1, str(e))
    return {**resolved, "model": profile["model"], "env": profile["env"],
            "mounts": profile["mounts"], "pi": profile["pi"],
            "harness": profile.get("harness") or DEFAULT_HARNESS,
            "builtin_providers": list(profile.get("builtin_providers") or []),
            "provider_decls": dict(profile.get("provider_decls") or {}),
            "anthropic_compatible": dict(profile.get("anthropic_compatible") or {})}


def _llm_test_job(args, resolved: dict, cfg: dict, reg_cfg: dict) -> JobConfig:
    """The job config `llm test --hats` resolves: the profile's harness and
    model under registry `config.yaml` < `--template` job.yaml <
    `--model-for`/`--model-for-tier`/`--harness-for`, merged exactly as
    `start` merges them."""
    model = args.model or cfg.get("model") or reg_cfg.get("model") or resolved["model"]
    try:
        return JobConfig(
            model=model,
            model_overrides=_resolve_model_table(args, cfg, reg_cfg),
            model_tiers=_resolve_model_tiers_table(args, cfg, reg_cfg),
            harnesses=_resolve_harness_table(args, cfg, reg_cfg, resolved["harness"]),
            provider_decls=dict(resolved.get("provider_decls") or {}),
            anthropic_compatible=dict(resolved.get("anthropic_compatible") or {}))
    except (TypeError, ValueError) as e:
        die(2, f"llm test --hats: the merged model tables do not load: {e}")


def _llm_test_check_routes(job: JobConfig, env: dict) -> None:
    """The route check `start` runs before iteration 1 (the engine's own
    `check_hat_routes`), applied to the merged `--hats` job: a claude-code hat
    whose plain or tier ref is neither `anthropic/*` nor a key of the profile's
    `anthropic_compatible` `models` (E.6; a mapped ref needs the block's
    endpoint and token variables set in `env`), or a codex hat whose ref is
    not an OpenAI-family route (E.3: its provider's declared `wire`, else the
    `openai` substring), is refused with the engine's message and exit 1, with
    or without `--no-ping`. E.3's preflight runs over `env` (the profile env
    the ping container gets): a codex ref whose provider declares
    `base_url_env`/`token_env` needs both set. The pi provider-key rule reads
    the staged `~/.pi/agent/models.json`, which `llm test` does not stage until
    it pings -- so the check runs over an empty home with no built-in
    providers."""
    with tempfile.TemporaryDirectory(prefix="ralphd-llm-test-routes-") as home:
        try:
            check_hat_routes(job, home=Path(home), env=env)
        except UnroutableHatModel as e:
            die(1, str(e))


def _llm_test_check_pair_routes(pairs: list[tuple], resolved: dict) -> None:
    """E.3: plain `llm test` (no `--hats`) checks its one (harness, model) pair
    by the same rules a run's route check applies to a hat on that pair --
    `check_ref_route` with the profile's provider declarations, then the
    declared-setting preflight over the profile env -- with or without
    `--no-ping`. A refusal exits 1 and no container runs."""
    decls = resolved.get("provider_decls") or {}
    anthropic = resolved.get("anthropic_compatible") or {}
    for harness, model in pairs:
        try:
            check_ref_route(harness, model, decls, where="the model",
                            anthropic=anthropic)
            check_declared_settings(harness, model, decls, resolved["env"],
                                    where="the model", anthropic=anthropic)
        except UnroutableHatModel as e:
            die(1, str(e))


def _llm_test_pairs(args, resolved: dict, job: JobConfig | None) -> list[tuple]:
    """The distinct (harness, model) pairs `llm test` pings, in first-seen
    order. Without `--hats` (`job` is None): the profile's harness and model
    (`--model` wins). With `--hats`: every hat in `MODEL_HATS` and every
    configured `model_tiers` leaf of `job` (`_llm_test_job`), each on its
    hat's harness. `--harness` replaces the profile's harness for the single
    pair and is refused with `--hats` (use `--harness-for HAT=NAME`)."""
    if job is not None and getattr(args, "harness", None):
        die(2, "llm test: --harness pings one pair and conflicts with --hats "
               "(use --harness-for HAT=NAME)")
    if job is None:
        for flag, value in (("--model-for", args.model_for),
                            ("--model-for-tier", args.model_for_tier),
                            ("--harness-for", args.harness_for)):
            if value:
                die(2, f"llm test: {flag} needs --hats (it names a hat, and only "
                        "--hats pings per hat)")
        return [(getattr(args, "harness", None) or resolved["harness"],
                 args.model or resolved["model"])]
    pairs: list[tuple] = []
    for hat in MODEL_HATS:
        harness = job.harness_for(hat)
        plain = job.model_for(hat)
        pairs.append((harness, plain))
        tiers = job.model_tiers.get(hat) if isinstance(job.model_tiers, dict) else None
        if isinstance(tiers, dict):
            for leaf in tiers.values():
                pairs.append((harness, _tier_leaf_ref(leaf, plain)))
    return list(dict.fromkeys(pairs))


def _llm_test_network(args, cfg: dict, reg_cfg: dict) -> str | None:
    """The docker network the ping runs on: `start`'s precedence --
    registry `config.yaml` `network:` < `--template` job.yaml `network:` <
    `--network` -- the order `_apply_template` settles it in (flag, else the
    template's key, else the registry's)."""
    network = args.network
    if network is None:
        network = cfg.get("network", reg_cfg.get("network"))
    return str(network) if network else None


def _llm_test_image(args, cfg: dict, reg_cfg: dict) -> str:
    """The image `start` would run with the same `--image`, template and
    registry: `_resolve_image_supply` then `resolve_job_image` (which builds
    the content-hashed image on a cache miss, exactly as `start` does)."""
    supply = argparse.Namespace(image=args.image, base_image=None, dockerfile=None)
    _resolve_image_supply(supply, cfg, reg_cfg)
    return resolve_job_image(supply.image, base=supply.base_image,
                             dockerfile=supply.dockerfile)["image"]


def _llm_test_stage_pi(resolved: dict, header_overrides: dict, stage: Path) -> list[str]:
    """Assemble the pi config `start` would place in `/config/pi` under
    `stage` -- the host's `HOST_PI_FILES` with `!command` apiKeys resolved,
    or the profile's `pi:` fragment, `--template` `llm_header`s merged in --
    and return the `-v` args that mount `stage` read-only at `/config`, the
    way a run mounts its config dir. `container/entrypoint.sh` copies
    `/config/pi/*` into an agent-owned, writable `~/.pi/agent` (E.1): pi
    writes `auth.json` there, which a per-file read-only bind mount refused.
    Every staged file is mode 0600, owned by the agent uid when this process
    is root."""
    dest = stage / "pi"
    dest.mkdir()
    if resolved["pi_dir"] is not None:
        for name in HOST_PI_FILES:
            src = resolved["pi_dir"] / name
            if src.exists():
                shutil.copy2(src, dest / name)
        _resolve_pi_apikeys(dest / "models.json")
        if header_overrides:
            doc = _read_json(dest / "models.json")
            if doc:
                llm_profiles.merge_headers_into_pi_config(doc, header_overrides)
                (dest / "models.json").write_text(json.dumps(doc, indent=1))
    elif resolved["pi"]:
        doc = llm_profiles.merge_headers_into_pi_config(
            json.loads(json.dumps(resolved["pi"])), header_overrides)
        (dest / "models.json").write_text(json.dumps(doc, indent=1))
    _ensure_run_dir_agent_owned(stage)
    _ensure_run_dir_agent_owned(dest)
    staged = sorted(dest.iterdir())
    for f in staged:
        os.chmod(f, 0o600)
        _ensure_run_dir_agent_owned(f)
    # E.3: the provider declarations a run persists in `llm-wiring.json`, so
    # the ping's runner routes and names its variables as a run does.
    decls = resolved.get("provider_decls")
    anthropic = resolved.get("anthropic_compatible")
    if decls or anthropic:
        wiring = stage / "llm-wiring.json"
        doc = {"mode": "llm-test"}
        if decls:
            doc["providers"] = decls
        if anthropic:
            doc[providers_mod.ANTHROPIC_COMPATIBLE_KEY] = anthropic
        wiring.write_text(json.dumps(doc))
        os.chmod(wiring, 0o600)
        _ensure_run_dir_agent_owned(wiring)
        staged.append(wiring)
    return ["-v", f"{stage}:/config:ro"] if staged else []


def _llm_test_secrets(env: dict, pi_doc) -> dict[str, str]:
    """Values the ping's message must never show: every profile env value
    and every secret-named or header value in the pi config."""
    out: dict[str, str] = {}
    for k, v in env.items():
        if isinstance(v, str) and len(v) >= 8:
            out.setdefault(v, f"llm-test:{k}")

    def walk(node, key: str = "", under_headers: bool = False) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, str(k), under_headers or str(k) == "headers")
        elif isinstance(node, list):
            for v in node:
                walk(v, key, under_headers)
        elif isinstance(node, str) and len(node) >= 8 and (
                under_headers or is_secret_name(key)):
            out.setdefault(node, f"llm-test:pi:{key}")

    walk(pi_doc)
    return out


def _llm_test_verdict(res: subprocess.CompletedProcess) -> dict | None:
    """The ping's JSON verdict: the last stdout line that parses as one."""
    for line in reversed((res.stdout or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            doc = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(doc, dict) and "ok" in doc:
            return doc
    return None


def _cmd_llm_test(args):
    """`ralphctl llm test <profile>`: resolve on the host exactly as `start`
    does (dies with the exact diagnostic `start`/`show` would on a
    missing/unresolvable profile -- no docker needed for this part). If
    resolution succeeds and docker is reachable (and `--no-ping` wasn't
    given), ping every distinct (harness, model) pair the run would use
    (`_llm_test_pairs`) through the runner itself: `ralphd-engine --llm-ping`
    in a throwaway `--rm`, labeled container from the run image, as the
    agent uid. Each pair is judged by its `IterationResult` and fault class,
    never the container's exit status; any failed pair exits 1."""
    resolved = _llm_test_resolve(args.name)
    _tdir, cfg, reg_cfg = _load_template_and_registry(args.template)
    job = _llm_test_job(args, resolved, cfg, reg_cfg) if args.hats else None
    if job is not None:
        _llm_test_check_routes(job, resolved["env"])
    pairs = _llm_test_pairs(args, resolved, job)
    if job is None:
        _llm_test_check_pair_routes(pairs, resolved)
    network = _llm_test_network(args, cfg, reg_cfg)
    header_overrides: dict[str, str] = {}
    template_headers = cfg.get("llm_header") or []
    if template_headers and not isinstance(template_headers, list):
        die(2, f"template {args.template}: llm_header must be a list of strings")
    if template_headers:
        try:
            header_overrides = llm_profiles.resolve_header_specs(
                [str(h) for h in template_headers])
        except llm_profiles.HeaderError as e:
            die(2, str(e))
    try:
        docker_ok = sh([DOCKER, "version", "--format", "{{.Server.Version}}"]) \
            .returncode == 0
    except OSError:
        docker_ok = False
    if args.no_ping or not docker_ok:
        reason = " (--no-ping)" if args.no_ping else \
            ("" if docker_ok else " (docker unavailable -- skipped ping)")
        out(args, {"profile": args.name, "resolved": True, "pinged": False},
            f"llm profile '{args.name}' resolves OK{reason}")
        return
    image_ref = _llm_test_image(args, cfg, reg_cfg)
    env_args: list[str] = []
    for k, v in resolved["env"].items():
        env_args += ["-e", f"{k}={v}"]
    mount_args: list[str] = []
    for m in resolved["mounts"]:
        mount_args += ["-v", m]
    stage = Path(tempfile.mkdtemp(prefix="ralphd-llm-test-"))
    verdicts: list[dict] = []
    try:
        mount_args += _llm_test_stage_pi(resolved, header_overrides, stage)
        secrets_map = _llm_test_secrets(resolved["env"], _read_json(stage / "pi" / "models.json")
                                        or resolved["pi"])
        for harness, model in pairs:
            cmd = [DOCKER, "run", "--rm", "-i",
                   "--user", str(privsep.DEFAULT_AGENT_UID),
                   "--label",
                   f"{siblings_mod.label_key('llm-test', label_prefix())}={args.name}",
                   *(["--network", network] if network else []),
                   *env_args, *mount_args,
                   image_ref, "--llm-ping", "--harness", harness]
            if model:
                cmd += ["--model", model]
            res = sh(cmd, input="")
            verdict = _llm_test_verdict(res)
            if verdict is None:
                tail = (res.stderr or res.stdout or "").strip()[-400:]
                verdict = {"ok": False, "faultClass": None, "reason": None,
                           "message": f"the ping container printed no verdict "
                                      f"(exit {res.returncode}): {tail}",
                           "exitCode": res.returncode}
            verdicts.append({
                "profile": args.name, "image": image_ref,
                "harness": harness, "model": model,
                "ok": bool(verdict.get("ok")),
                "faultClass": verdict.get("faultClass"),
                "reason": verdict.get("reason"),
                "message": scrub_text(str(verdict.get("message") or ""),
                                      extra=secrets_map)[:400],
                "exitCode": verdict.get("exitCode"),
            })
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    if args.json:
        print(json.dumps(verdicts, indent=2))
    else:
        for v in verdicts:
            shown = v["model"] or "(default model)"
            if v["ok"]:
                print(f"ok  {v['harness']}  {shown}")
            else:
                print(f"FAIL {v['harness']} {shown}  "
                      f"{v['faultClass'] or 'no-verdict'}: {v['message']}")
    failed = sum(1 for v in verdicts if not v["ok"])
    if failed:
        print(f"ralphctl: llm profile '{args.name}': {failed} of {len(verdicts)} "
              f"ping(s) failed", file=sys.stderr)
        sys.exit(1)


# ---------------------------------------------------------------- control
# Task 018 (#17): what `ralphctl steer --list` says on stderr when it read the
# history from the run dir instead of the run's API -- the steering twin of
# `_LOGS_SNAPSHOT_NOTICE`/`_TASKS_SNAPSHOT_NOTICE`, worded the same way so an
# operator learns one phrase. On stderr, never stdout, so `--json` stays a
# clean document.
_STEER_SNAPSHOT_NOTICE = (
    "on-disk snapshot: the run's API is not reachable, showing the steering "
    "messages recorded in the run dir")

# Width of the MESSAGE preview column. A steering message is multi-line prose;
# the table is an index (which messages exist, which the loop already applied),
# so it shows the first words and `--json` carries every body in full -- the
# terminal equivalent of the hub's click-to-open dialog (task 017).
_STEER_PREVIEW_WIDTH = 48


def _steer_preview(body: object, width: int = _STEER_PREVIEW_WIDTH) -> str:
    """One line of a steering body for the table's MESSAGE column.

    Whitespace (including the newlines of a multi-paragraph message) is
    collapsed so an entry can never occupy more than its row, and an
    over-long message is truncated with an ellipsis rather than wrapped --
    the full text is one `--json` away.
    """
    text = " ".join(str(body or "").split())
    if len(text) <= width:
        return text
    return text[:width - 1] + "\u2026"


def _steering_answer(run_id: str):
    """`GET /steering` of the run's engine for `steer --list`, or None when
    there is no answer to show. A run without an endpoint says so."""
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            return api(run_id, "GET", "/steering", timeout=5)
    except SystemExit as e:
        if isinstance(e, _NoEndpointExit):
            sys.stderr.write(err.getvalue())
    except (OSError, ValueError):
        pass
    return None


def cmd_steer_list(args) -> None:
    """`ralphctl steer <run> --list` (task 018, #17): what has been steered.

    Issue #17's complaint is that steering was write-only: an operator could
    post a message and then had no way to see what was queued, what the loop
    already applied, or what the text said. The hub grew that view in tasks
    016/017; this is the same view in a terminal, and deliberately the same
    CODE -- `ui_server.steering_list` -- rather than a second implementation,
    so "the CLI and the hub show the same entries for the same run" is true by
    construction instead of by test discipline alone. That helper is
    live-first (the running engine decides when an entry becomes *applied*)
    with an on-disk fallback through the ONE shared reader
    (`engine.state.steering_entries`), so a finished or killed run's history
    stays readable -- the `logs`/`tasks` pattern.

    Exit 3 ("run not found") is still an error: no run dir means there is
    nothing to fall back to. An unreachable API is not -- it is the snapshot
    path, flagged on stderr.
    """
    _require_run(args.run_id)
    # F.5 compares the run id in `status` and the hub's reads only.
    live, entries = ui_server.steering_list(
        registry(), args.run_id, check_run=False,
        ask=functools.partial(_steering_answer, args.run_id))
    if not live:
        print(_STEER_SNAPSHOT_NOTICE, file=sys.stderr)
    if args.json:
        print(json.dumps({"live": live, "entries": entries}, indent=2))
        return
    if not entries:
        # The wording lives in `ui_server` next to the hub's panel, so both
        # surfaces say the same sentence (like `log_merge.NO_TRANSCRIPT`).
        print(ui_server.NO_STEERING)
        return
    print(f"{'SEQ':>3}  {'STATE':<7}  {'ARRIVED':<25}  {'NAME':<18}  MESSAGE")
    for e in entries:
        seq = e.get("seq")
        # `tsLocal` is absent for an entry the hub/CLI cannot see on disk
        # (a live answer naming a file from another host): print `-`, never a
        # made-up arrival time.
        cells = (str(seq) if isinstance(seq, int) else "-",
                 str(e.get("state") or "-"),
                 str(e.get("tsLocal") or "-"),
                 str(e.get("name") or e.get("file") or "-"),
                 _steer_preview(e.get("body")))
        print(f"{cells[0]:>3}  {cells[1]:<7}  {cells[2]:<25}  "
              f"{cells[3]:<18}  {cells[4]}".rstrip())
        # Task 012 (PRD requirement D.2, #184): the steer hat's own
        # settlement notes for this entry -- most visibly, a `dependsOn`
        # refusal (`state._depends_on_claimed_refusal`) recorded onto the
        # steering ledger regardless of what the hat's own payload said --
        # on an indented line right under the entry's row, so the refusal
        # is readable in the plain-text table and not only in `--json`.
        notes = str(e.get("notes") or "").strip()
        if notes:
            print(f"       note: {_steer_preview(notes, width=500)}")


def _interrupt_report(res: dict) -> str:
    """v0.25 task 028b (PRD requirement K.3/K.4, #267): shared wording for
    `ralphctl interrupt`/`ralphctl steer --now`'s human-readable line,
    keyed off `POST /interrupt`'s own `target` field (`"iteration"` vs
    `"idle"`) so the CLI's report matches which of the two 200 shapes the
    engine actually returned, never a bare "interrupted" that used to be
    printed even when the engine had lied with a 409.

    Task 001 (#277): the actual wording moved into `ui_server.
    interrupt_report` (backed by `web/interrupt-wording.json`) so the
    hub's "apply now" steer form can render the identical phrasing rather
    than carrying a second, drifting copy.
    """
    return ui_server.interrupt_report(res)


def cmd_steer(args):
    if args.list:
        # `--list` is a read: it must not consume stdin, and pairing it with
        # anything that would SEND a message is a mistake worth naming rather
        # than silently doing one of the two.
        if args.message or args.file or args.now or args.name:
            die(2, "--list only shows this run's steering messages; drop the "
                   "message/--file/--name/--now")
        cmd_steer_list(args)
        return
    message = args.message or (Path(args.file).read_text() if args.file
                               else sys.stdin.read())
    if not message.strip():
        die(2, "empty steering message")
    if args.now:
        res = api(args.run_id, "POST", "/interrupt",
                  {"message": message, "name": args.name})
        out(args, res, f"steering accepted and {_interrupt_report(res)}: {res}")
    else:
        res = api(args.run_id, "POST", "/steering",
                  {"message": message, "name": args.name})
        out(args, res, f"steering accepted: {res}")


def cmd_rule(args):
    """`ralphctl rule <run> --file ruling.md --name <slug>` (task 013,
    v0.23 requirement A.2, #224): the operator's ANSWER to a rejection the
    engine is about to spend an approach on -- a distinct command from
    both `steer` (discounted by review by design) and `amend` (binds
    review but not verify, and is orphaned by a replan): a ruling is
    keyed to the finding signature, never a task id, and reaches BOTH
    judging hats.

    **`--file` is the primary path and a bare positional message is
    refused rather than silently dropped** -- issue #224's own incident:
    a positional message slot has previously swallowed a ruling silently
    while `--file` was ignored. There is deliberately no positional
    ruling-text argument on this command at all (unlike `steer`/`amend`),
    so a stray positional is caught here and refused naming `--file`,
    never left to argparse's generic "unrecognized arguments".

    Goes through the live engine's own API (`POST /rule`), exactly like
    `ralphctl steer` goes through `POST /steering` -- never a second,
    host-side writer -- so the CLI, the hub textarea and the container API
    all land the same ruling into the same record
    (`engine.state.write_ruling`/`ruling_entries`).
    """
    if args.message is not None:
        die(2, "ralphctl rule does not accept a bare positional ruling "
               "message (a positional message slot has previously "
               "swallowed a ruling silently); pass the ruling text via "
               "--file <path> instead")
    if not args.file:
        die(2, "ralphctl rule requires --file <path> (the ruling text); "
               "there is no positional or stdin form for this command")
    _require_run(args.run_id)
    text = Path(args.file).read_text()
    if not text.strip():
        die(2, "empty ruling file")
    res = api(args.run_id, "POST", "/rule", {"text": text, "name": args.name})
    out(args, res, f"ruling recorded: {res}")


def _ruling_note(message: str, res: dict) -> str:
    """v0.42 B.5: name the ruling file a park answer's `--note-file` was
    recorded as (`rulingFile` of the engine's answer record)."""
    if res.get("rulingFile"):
        return f"{message}; the note is recorded as ruling {res['rulingFile']}"
    return message


def _replan_reply(res: dict) -> str:
    """What an accepted replan does, as `ralphctl answer` says it."""
    approach, granted = res.get("approach"), res.get("approachesGranted")
    reply = (f"answered: replan (approach {approach} is archived and approach "
             f"{approach + 1} is planned on the same workspace tree; this "
             + answering.closes(res.get("closedFindings") or [],
                                res.get("closedPetitions")))
    if granted:
        reply += f"; it grants {granted} more approach{'es' * (granted > 1)}"
    if res.get("waived"):
        reply += f"; waived {', '.join(res['waived'])}"
    return reply + ")"


def cmd_answer(args):
    """v0.36 C.2: answer the findings question an `awaiting_input` run is
    parked on -- the way to leave that state.

    Goes through the live engine's `POST /answer` (the one writer the hub
    panel uses too): `--waive <fid>...` writes each named finding to the
    clause-bound waiver store, a finding not named is accepted,
    `--cure-rounds K` (default 1) adds K cure rounds to the current approach
    and cures now, `--replan` archives the approach and plans the next one
    (`--cure-rounds 0` means the same), granting an approach when none is left
    (`--approaches +N` grants N), and
    `--note-file` is recorded as a ruling that reaches both judges and
    planning. Every blocking finding waived is a verdict `verified`. On a
    `last_cure_pass` question (`start --confirm-last-cure-pass`) an answer
    with no `--cure-rounds` starts the one round that is left and grants none.
    """
    _require_run(args.run_id)
    body: dict = {}
    if args.waive:
        body["waive"] = [fid for group in args.waive for fid in group]
    if args.accept:
        body["accept"] = [fid for group in args.accept for fid in group]
    if args.cure_rounds is not None:
        body["cureRounds"] = args.cure_rounds
    if args.replan:
        body["replan"] = True
        # what an engine before 0.46, which ignores `replan`, understands
        body.setdefault("cureRounds", 0)
    if args.approaches is not None:
        spec = str(args.approaches).strip().lstrip("+")
        if not spec.isdigit() or int(spec) < 1:
            die(2, "--approaches takes +N (N>=1): the number of approaches "
                   "an answer with --replan grants")
        body["approaches"] = int(spec)
    if args.note_file:
        text = Path(args.note_file).read_text()
        if not text.strip():
            die(2, "empty --note-file")
        body["note"] = text
        if args.name:
            body["name"] = args.name
    if getattr(args, "secret_handled", False):
        body["secretHandled"] = True
    res = api(args.run_id, "POST", "/answer", body)
    if res.get("outcome") == "next_approach" and "closedFindings" in res:
        out(args, res, _ruling_note(_replan_reply(res), res))
        return
    if res.get("kind") == "secret":
        out(args, res, _ruling_note("answered: secret handled (the commit scan of the "
            "offending range is clean; the worker carries on)", res))
        return
    if res.get("kind") == "verified_unchanged":
        out(args, res, _ruling_note(
            "answered: the verified_unchanged park is released "
            "(the run compares the review state key again: a changed state "
            "dispatches the final review, an unchanged one parks again)", res))
        return
    if res.get("deadEndKind") == "no_selectable":
        out(args, res, _ruling_note(
            "answered: the dead-end park is released (the run replans this "
            "approach once more)", res))
        return
    if res.get("deadEndKind") == "plan_not_accepted":
        out(args, res, _ruling_note(
            "answered: the dead-end park is released (the run plans again, "
            "with a fresh bound)", res))
        return
    if res.get("deadEndKind") == "stagnation":
        more = res.get("progressGranted")
        out(args, res, _ruling_note(
            "answered: the dead-end park is released (the run goes on in "
            "this approach, with a fresh count of iterations without progress"
            + (f"; task {more} gets one more progress budget" if more else "")
            + ")", res))
        return
    if res.get("kind") == "dead_end":
        out(args, res, _ruling_note(
            "answered: the dead-end park is released (the run "
            "re-reads the plan; a plan that is still stuck parks again)", res))
        return
    if res.get("kind") == "petition_hold":
        out(args, res, _ruling_note(
            "answered: the petition-hold park is released (the "
            "run re-reads the plan; a hold your `amend` ruling did not move "
            "parks again)", res))
        return
    out(args, res, f"answered: {res.get('outcome')} (waived "
        f"{res.get('waived') or 'none'}, accepted "
        f"{res.get('accepted') or 'none'}, cure rounds "
        f"{res.get('cureRounds')})")


_AMEND_SNAPSHOT_NOTICE = (
    "on-disk read: `ralphctl amend` writes host-side into this run's "
    "read-only-mounted /config directory and never touches the API, so "
    "--list always reads the run dir directly, live container or not")


def _amend_authoritative_record(run_id: str) -> tuple[str, dict | None]:
    """The task record an operator ruling is checked against:
    `record/tasks.json` under the run's config dir (`task_record_dir`). The
    run dir's `tasks.json` is only a mirror of it, agent-writable and possibly
    stale.

    Returns `("ok", doc)` when the record was read, `("absent", None)` when no
    record exists yet (no plan), and `("unreadable", None)` when one exists but
    cannot be read or parsed -- the live case: a running engine holds
    `record/` root-owned 0700 (#202), unreadable to the host user until the
    container exits and releases it. An `os.stat` denied with EACCES (the file
    behind that 0700 directory) lands there too: it is called directly because
    `Path.exists()` swallows that error on 3.14. Only when no record mount
    exists is the record looked for where the engine then keeps it
    (`privsep.protected_tasks_dir`'s degrade), in the run dir: there no link
    is followed, and one counts as `"unreadable"`.
    """
    if task_record_dir(run_id).is_dir():
        # The mount exists, so the engine keeps the record there and nowhere
        # else (`privsep.protected_tasks_dir`).
        record = task_record_dir(run_id) / "tasks.json"
        candidates = [(functools.partial(os.stat, record), record.read_text)]
    else:
        root = run_root(run_id)
        legacy = privsep.legacy_protected_tasks_dir(root).relative_to(root)
        candidates = [
            (functools.partial(stat_in_run_dir, root, name),
             functools.partial(read_run_text, root, name))
            for name in (
                # No record mount (a run started before #202's mount, or the
                # unprivileged degrade): the engine keeps it in the run dir.
                (legacy / privsep.TASK_RECORD_FILENAME).as_posix(),
                # No protected record at all: the pre-#60 layout, whose
                # run-dir `tasks.json` is itself the record.
                "tasks.json")
        ]
    read = None
    for stat, reader in candidates:
        try:
            stat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:   # EACCES (a root-owned 0700 dir), or a link
            return "unreadable", None
        read = reader
        break
    if read is None:
        return "absent", None
    try:
        doc = json.loads(read())
    except (OSError, ValueError):
        return "unreadable", None
    if not isinstance(doc, dict) or not isinstance(doc.get("tasks"), list):
        return "unreadable", None
    return "ok", doc


def _amend_engine_decision(run_id: str, task_id: str, status: str | None,
                           reason: str) -> dict | None:
    """The live engine's own word on the task, its petitions and, for
    `--status`, whether it refuses that ruling, via the read-only `GET
    /tasks/<id>/status-ruling` (the engine reads its own record). `found` is
    False when that record holds no such task, else `current` is its `status`
    value verbatim (possibly `None`: a row with `"status": null` is a task,
    not an unknown id).

    Returns None when no engine can be reached and no `--status` was asked
    for. Any other way of not getting that answer (an engine without the
    route, a body not marked authoritative or missing `found`/`allowed`, and
    for `--status` no engine at all) exits non-zero with nothing recorded."""
    path = (f"/tasks/{urllib.parse.quote(str(task_id), safe='')}"
            f"/status-ruling?status="
            f"{urllib.parse.quote(status or 'pending', safe='')}"
            f"&reason={urllib.parse.quote(reason or '', safe='')}")
    unavailable = (
        f"the authoritative task record "
        f"({task_record_dir(run_id) / 'tasks.json'}) cannot be read from "
        "this host user (a live run holds record/ root-owned until its "
        "container exits) and the run's engine did not supply a decision "
        "for this ruling; nothing was recorded. Retry once the "
        "engine is reachable, or after the run has exited and released the "
        "record")
    try:
        res = api(run_id, "GET", path, timeout=10)
    except SystemExit as e:
        if e.code == 4 and status is None:
            return None
        die(e.code if isinstance(e.code, int) and e.code else 4, unavailable)
    # Only an answer the engine itself marks authoritative (read current
    # off its own record) decides; anything else -- a body without the
    # flags, or one built from a stale or unreadable record -- is no answer.
    if (not isinstance(res, dict) or res.get("authoritative") is not True
            or not isinstance(res.get("found"), bool)
            or not isinstance(res.get("allowed"), bool)):
        die(4, unavailable)
    return res


class _AmendBasis(NamedTuple):
    """What a ruling about a task is checked against."""

    planned: bool               # the run has a plan
    where: str                  # what was read, for a refusal's text
    task: dict | None           # None: the plan holds no such task
    petitions: list             # the run's petitions
    refusal: str = ""           # the engine's rules refuse this `--status`
    ruled: frozenset = frozenset()    # the files of the applied rulings


def _amend_basis(run_id: str, task_id: str, status: str | None = None,
                 reason: str = "") -> _AmendBasis:
    """The task and the run's petitions, off the authoritative record, or as
    the live engine tells them while it holds that record. With neither (an
    engine that was killed leaves the record locked until the resume), off the
    run dir's copy: the engine checks each ruling again when it applies it,
    so a copy that is wrong grants nothing. `--status` takes no copy."""
    state, doc = _amend_authoritative_record(run_id)
    where = "record/tasks.json"
    if state == "unreadable":
        said = _amend_engine_decision(run_id, task_id, status, reason)
        if said is not None:
            task = ({"id": task_id, "status": said.get("current"),
                     **(said.get("task") or {})} if said["found"] else None)
            return _AmendBasis(
                said.get("planned", True), "the engine's record", task, said.get("petitions") or [],
                "" if said["allowed"] else str(
                    said.get("reason") or "refused by the engine"),
                frozenset(said.get("ruled") or ()))
    if state != "ok":
        res = read_tasks_doc(run_root(run_id), persist=False)
        if not res.present:
            return _AmendBasis(False, where, None, [])
        doc, where = res.doc, "the run dir's tasks.json"
        if state == "unreadable":
            print("ralphctl: no engine answers and its task record cannot be "
                  "read from here: this ruling is checked against the run "
                  "dir's copy, and by the engine when it applies it",
                  file=sys.stderr)
    task = next((t for t in doc.get("tasks") or [] if isinstance(t, dict)
                 and str(t.get("id")) == str(task_id)), None)
    refusal = None
    if status and task is not None:
        cfg_path = config_root(run_id) / "job.yaml"
        vigilant = (JobConfig.load(cfg_path).vigilant
                    if cfg_path.is_file() else False)
        live = read_run_json(run_root(run_id), "status.json", {}) or {}
        refusal = task_status_change_refusal(
            task.get("status", "pending"), status, vigilant,
            source="operator", justification=reason,
            cure_reopened=str(task_id) in (live.get("preCureStatuses") or {}))
    return _AmendBasis(
        True, where, task,
        [p for p in doc.get(petitions.PETITIONS_KEY) or []
         if isinstance(p, dict)], refusal or "", frozenset(ruled_files(doc)))


def _amend_form(args) -> dict:
    """Which ruling the options ask for, as `add_amendment` takes it. Options
    that do not go together end the command."""
    clause = getattr(args, "clause", None)
    if getattr(args, "reopen", False):
        if (args.waive or args.status or args.wave or args.list
                or clause is not None or args.repoint is not None or args.to):
            die(2, "--reopen takes a task id and a reason or --file only; "
                   "drop the --clause/--waive/--status/--wave/--list/"
                   "--repoint/--to")
        if not args.task_id or bool(args.text) == bool(args.file):
            die(2, "--reopen needs a task id and either the reason why it is "
                   "done again as written, or --file with its new criteria")
        return {"reopen": True} if args.file else {"as_written": True}
    if args.status:
        if args.waive or clause is not None:
            die(2, "--status and --waive or --clause are different ruling "
                   "kinds; drop one")
        if args.status not in OPERATOR_RULEABLE_TASK_STATUSES:
            engine_forced = [s for s in TASK_STATUSES
                             if s not in OPERATOR_RULEABLE_TASK_STATUSES]
            extra = ""
            if args.status in engine_forced:
                extra = (f"; {args.status!r} is forced by the engine itself "
                         "at a spent progress budget and is never an "
                         "operator ruling target")
            die(2, f"unknown status {args.status!r}; must be one of "
                   f"{', '.join(_AMEND_STATUS_TARGETS)}{extra}")
        return {"status": args.status}
    if clause is not None:
        if args.wave or args.force:
            die(2, "--clause names a clause of one task's criteria: it takes "
                   "no --wave and no --force")
        if not clause.strip():
            die(2, "--clause needs the clause as the criteria word it")
        return {"clause": clause, "waive": bool(args.waive)}
    return {"waive": bool(args.waive)}


# `--status` is for a petitioned task, and these are its two outcomes.
_AMEND_STATUS_TARGETS = OPERATOR_TASK_STATUS_EXITS["petitioned"]


def _amend_command(args, petition: str) -> str:
    """This very command, with the petition's id."""
    words = ["ralphctl", *(["--json"] if args.json else []), "amend",
             args.run_id, *([args.task_id] if args.task_id else [])]
    for name in ("repoint", "to", "clause", "status", "approach"):
        value = getattr(args, name, None)
        if value is not None:
            words += [f"--{name}", str(value)]
    words += [f"--{name}" for name in ("waive", "reopen", "force")
              if getattr(args, name, False)]
    words += ["--petition", petition]
    if args.file:
        words += ["--file", args.file]
    elif args.text:
        words.append(args.text)
    return shlex.join(words)


def _amend_petition(args, basis: _AmendBasis, task_id: str,
                    holds: str | None = None) -> dict | None:
    """The petition a ruling about `task_id` answers. A task with an open one
    is ruled on by naming it, so that no ruling answers a petition its author
    never saw. `holds` is the petition that a recorded ruling names already."""
    of_task = [p for p in basis.petitions
               if str(p.get("task")) == str(task_id)]
    named = getattr(args, "petition", None)
    if named is not None:
        found = next((p for p in of_task if p.get("id") == named), None)
        if found is None:
            other = next((p.get("task") for p in basis.petitions
                          if p.get("id") == named), None)
            die(2, f"petition {named!r} "
                   + (f"is about task {other}" if other else
                      "is not one of this run's")
                   + f", not about task {task_id} ({basis.where}); "
                     "nothing was recorded")
        return found
    waiting = [p for p in of_task if p.get("state") == petitions.PETITION_OPEN]
    held = next((p for p in waiting if p.get("id") == holds), None)
    if waiting and held is None:
        on_stdin = ("" if args.text or args.file or args.status
                    or args.repoint is not None
                    else " (with the text on stdin)")
        die(2, f"task {task_id} has an open petition, and the ruling "
               "must name it; nothing was recorded. Run:\n" + "\n".join(
                   f"  {_amend_command(args, p['id'])}{on_stdin}\n"
                   f"      answers {p['id']}: {p.get('obligation')}"
                   for p in waiting))
    return held


def _amend_closed_petition(petition: dict | None) -> None:
    """End the command when `petition` has its disposition already."""
    if petition is None or petition.get("state") == petitions.PETITION_OPEN:
        return
    by = petition.get("ruling")
    die(2, f"petition {petition['id']} of task {petition.get('task')} is "
           f"closed already: {petition.get('state')}"
           + (f", by {by}" if by else "") + "; nothing was recorded")


def _amend_one_clause(clause: str, task_id: str, basis: _AmendBasis) -> None:
    """End the command, with the clauses of the task's criteria, unless
    `clause` is one whole clause of them that stands there once."""
    criteria = (basis.task or {}).get("successCriteria")
    criteria = criteria if isinstance(criteria, str) else ""
    times = len(plan_ingestion.clause_positions(criteria, clause))
    if times != 1:
        die(2, f"clause refused: {clause!r} "
               + (f"stands {times} times in" if times else
                  "is not one whole clause of")
               + f" the criteria of task {task_id} ({basis.where}); "
                 "nothing was recorded. Its clauses are:\n" + "\n".join(
                   f"  {n}. {c}" for n, c in enumerate(
                       plan_ingestion.clauses_of(criteria), 1)))


def _amend_repeat(args, entries: list[dict], ruling: dict, text: str,
                  basis: _AmendBasis, applied: set) -> dict | None:
    """The ruling on record that this command only repeats, or None. What the
    engine refused is no ruling. Without a petition to tell two rulings apart,
    the same words are a new one when the task has failed again since they were
    applied, or when another ruling came between."""
    refused = refused_amendment_rulings(run_root(args.run_id))
    target, approach = ruling["task_id"], ruling["approach"]
    about = [e for e in entries
             if str(e["taskId"]) == str(target) and e["file"] not in refused
             and (e["scope"] == "wave" or approach is None
                  or e["approach"] in (None, approach))]
    clause = ruling.get("clause")
    wanted = (ruling_mode(**{k: ruling.get(k) for k in (
                  "waive", "status", "reopen", "as_written", "clause")}),
              ruling.get("status"), ruling.get("petition"),
              clause and plan_ingestion.same_clause_key(clause), text.strip())
    same = [e for e in about if wanted == (
        e["mode"], e["status"], e.get("petition"),
        e.get("clause") and plan_ingestion.same_clause_key(e["clause"]),
        e["text"])]
    if not same:
        return None
    if ruling.get("petition"):
        waits = any(p.get("id") == ruling["petition"]
                    and p.get("state") == petitions.PETITION_OPEN
                    for p in basis.petitions)
        return next((e for e in same if waits or e["file"] in applied), None)
    task = basis.task or {}
    if task.get(WAIVED_BY_FIELD) == same[-1]["file"]:
        return same[-1]
    if same[-1] is about[-1]:
        again = (same[-1]["file"] in applied
                 and wanted[0] not in (AMENDMENT_MODE_WAIVE,
                                       AMENDMENT_MODE_STATUS)
                 and reopen_refusal(task.get("status")) is None)
        if not again:
            return same[-1]
    if clause and not plan_ingestion.clause_positions(
            task.get("successCriteria") or "", clause):
        return same[-1]
    return None


def _amend_refuse(args, ruling: dict, text: str, basis: _AmendBasis,
                  petition: dict | None) -> None:
    """End the command when the engine would refuse this ruling, or when its
    clause is not in the criteria. Nothing is written before this. A ruling
    that is on record and waits is checked too, only an applied one is not."""
    said = "; nothing was recorded"
    _amend_closed_petition(petition)
    task = basis.task
    if task is None:
        return
    current = task.get("status", "pending")
    at = f"task {args.task_id} is {current!r} ({basis.where})"
    if ruling.get("status"):
        why = [basis.refusal] if basis.refusal else []
        if (current != TASK_STATUS_PETITIONED
                or args.status not in _AMEND_STATUS_TARGETS):
            why.append("--status takes a petitioned task to "
                       f"{' or '.join(_AMEND_STATUS_TARGETS)} and does "
                       "nothing else")
        if why:
            die(2, f"status ruling refused: {at}; {current!r} -> "
                   f"{args.status!r} is not allowed: {'; '.join(why)}{said}")
    elif ruling.get("reopen") or ruling.get("as_written"):
        refusal = reopen_refusal(current)
        if refusal:
            die(2, f"reopen refused: {at}; {refusal}{said}")
    elif ruling.get("clause") is not None:
        _amend_one_clause(ruling["clause"], args.task_id, basis)
        if not ruling["waive"] and plan_ingestion.same_clause_key(
                text) == plan_ingestion.same_clause_key(ruling["clause"]):
            die(2, "clause refused: the new clause is the old one; to have "
                   'the task done as it is written, use --reopen "<reason>"'
                   + said)


def _amend_lint(args, ruling: dict, text: str, basis: _AmendBasis) -> list[str]:
    """The rules of the plan's lint that new criteria text breaks, for a note:
    the supervisor's text is never refused for them."""
    if ruling.get("waive") or ruling.get("status") or ruling.get("as_written"):
        return []
    old: list[str] = []
    if ruling.get("clause") is not None:
        criteria = basis.task["successCriteria"]
        old = plan_ingestion.criteria_lint(args.task_id, criteria)
        [at] = plan_ingestion.clause_positions(criteria, ruling["clause"])
        text = plan_ingestion.with_clauses(criteria, {at: text})
    found = [f for f in plan_ingestion.criteria_lint(args.task_id, text)
             if f not in old]
    if found:
        print("ralphctl: note: the new text breaks a rule of the plan's lint; "
              "the ruling is recorded as you wrote it:\n"
              + "\n".join(f"  - {f}" for f in found), file=sys.stderr)
    return found


def _amend_ring(run_id: str, fname: str) -> tuple[dict, str]:
    """Tell the engine of the ruling `fname` once, best effort: a run that
    waits takes it at once, and a park that it resolves ends without `answer`.
    Returns what came of it, as the fields of the command's JSON and as text."""
    try:
        res = api(run_id, "POST", "/reopen", timeout=10)
    except SystemExit:
        return {"engineNotified": False}, (
            "; no engine answers, so the ruling is recorded and waits: it is "
            f"applied when the run is resumed (`ralphctl resume {run_id}`), or "
            "at its next step boundary if its engine only could not be reached")
    res = res if isinstance(res, dict) else {}
    told: dict = {"engineNotified": True}
    mine = next((r for r in res.get("decided") or [] if isinstance(r, dict)
                 and r.get("file") == fname), None)
    if mine is None:
        said = ("; the engine knows of it and applies it at its next step "
                "boundary")
    elif mine.get("applied"):
        said = "; the engine applied it now"
        told["applied"] = True
    else:
        told.update(applied=False, refused=str(mine.get("reason")))
        return told, f"; the engine REFUSED it: {mine.get('reason')}"
    parked = res.get("parked")
    if isinstance(parked, dict):
        told["parked"] = parked
        said += (f"; the run is still parked ({parked.get('deadEndKind') or parked.get('kind')}"
                 + (f": {parked['saw']}" if parked.get("saw") else "")
                 + f"): `ralphctl status {run_id}` prints what answers it")
    return told, said


def _amend_resolve_approach(args) -> int | None:
    """Task 036 (#168, proposed fix item 1): the approach number
    `write_amendment` stamps in the header -- `--approach N` when given
    explicitly, else the run's OWN current approach read straight from
    `status.json` (never a value this command invents), else `None` when
    neither is available (a run with no `status.json` yet, or one whose
    engine has not committed an approach yet -- see `LoopSupervisor.
    _approach_progress_context`'s identical silence rule). For a task's
    ruling an approach that is over is refused.
    """
    status = read_run_json(run_root(args.run_id), "status.json", {}) or {}
    value = status.get("approach")
    current = value if isinstance(value, int) else None
    if args.approach is None:
        return current
    if not args.wave and current is not None and args.approach < current:
        die(2, f"approach {args.approach} is over: this run is on approach "
               f"{current}, and a ruling binds a task of the plan in force; "
               "nothing was recorded")
    return args.approach


def _amend_task(args, form: dict) -> None:
    """Record one ruling about the task `args.task_id`."""
    told = ((args.text or _amend_file_text(args.file))
            if form.get("status") else "")
    basis = _amend_basis(args.run_id, args.task_id, args.status, told)
    task, plain = basis.task, set(form) == {"waive"}
    if task is not None:
        print(f"ralphctl: task {args.task_id} is currently "
              f"{task.get('status', '?')!r}: {task.get('title', '(no title)')}",
              file=sys.stderr)
    elif not plain or getattr(args, "petition", None) or (basis.planned and not args.force):
        die(2, f"task {args.task_id!r} is not in this run's current plan "
               f"({basis.where}); nothing was recorded. Pass --force to "
               "record new criteria or a --waive for the judges anyway; it "
               "goes with no other form")
    elif basis.planned:
        print(f"ralphctl: task {args.task_id!r} is not in this run's "
              "current plan; recording the ruling anyway (--force)",
              file=sys.stderr)
    approach = _amend_resolve_approach(args)
    petition = _amend_petition(args, basis, args.task_id)
    text = told if form.get("status") else _amend_text(args, args.text)
    ruling = {"task_id": args.task_id, "approach": approach,
              "petition": petition and petition["id"], **form}
    cdir = config_root(args.run_id)
    applied = basis.ruled | applied_amendment_files(run_root(args.run_id)) | {
        p["ruling"] for p in basis.petitions if p.get("ruling")}

    def repeated() -> dict | None:
        return _amend_repeat(args, amendment_entries(cdir), ruling, text,
                             basis, applied)

    before, lint = repeated(), []
    done = before is not None and before["file"] in applied
    if not done:
        # A ruling that waits is checked as a new one is: the task may have
        # moved on since it was recorded, and the engine would refuse it.
        _amend_refuse(args, ruling, text, basis, petition)
    if before is None:
        lint = _amend_lint(args, ruling, text, basis)
        with amendments_lock(cdir):
            before = repeated()
            if before is None:
                fname = add_amendment(cdir, text=text, principal=_principal(),
                                      in_plan=task is not None, **ruling)
    reopens = bool(form.get("reopen") or form.get("as_written"))
    fname = before["file"] if before else fname
    # a ruling for the judges alone is nothing that a run waits for
    rung, note = ({"engineNotified": False}, "") if done or task is None else (
        _amend_ring(args.run_id, fname))
    about = f"task {args.task_id}" + (
        f", petition {petition['id']}" if petition else "")
    told_back = {"file": fname,
                 "taskId": args.task_id, "approach": approach,
                 "petition": ruling["petition"],
                 "clause": form.get("clause"), "lint": lint,
                 "alreadyRecorded": before is not None,
                 "alreadyApplied": done, **rung}
    if reopens:
        told_back.update(reopen=True)
    elif form.get("status"):
        told_back.update(status=form["status"])
    else:
        told_back.update(waive=form["waive"], scope="task")
    if before is not None:
        out(args, told_back,
            f"this ruling was already {'applied' if done else 'recorded'}: "
            f"{before['file']} ({about}); nothing new was recorded{note}")
    elif reopens:
        out(args, told_back,
            f"operator reopen ruling recorded: {fname} ({about} -> pending "
            + ("with the ruling as its new criteria" if form.get("reopen")
               else "with its criteria as they are written") + f"{note})")
    elif form.get("status"):
        out(args, told_back,
            f"operator status ruling recorded: {fname} ({about} -> "
            f"{args.status}{note})")
    else:
        moves = task is not None and task.get(
            "status") not in TASK_DEPENDENCY_SATISFIED_STATUSES
        out(args, told_back,
            "operator ruling recorded "
            f"({'waiver' if form['waive'] else 'replacement'}"
            + (" of one clause" if form.get("clause") is not None else "")
            + f"): {fname} ("
            + (f"{about} -> "
               + ("settled" if plain and form["waive"] else
                  "pending with what is left of its criteria" if form["waive"]
                  else "pending with its new criteria")
               if moves else
               f"applies to {about} at review time"
               + ("; the task is done and keeps its status" if task else ""))
            + f"{note})")
    if "refused" in rung:
        sys.exit(2)


def _amend_file_text(path: str | None) -> str:
    if not path:
        return ""
    try:
        return Path(path).read_text()
    except (OSError, UnicodeDecodeError) as e:
        die(2, f"cannot read --file {path!r}: {e}")


def _amend_text(args, given: str | None) -> str:
    """The ruling's text: the argument, or `--file`, or stdin."""
    text = given or (_amend_file_text(args.file) if args.file
                     else sys.stdin.read())
    if not text.strip():
        die(2, "empty ruling text")
    return text


def _amend_wave(args) -> None:
    """Record a wave-scoped ruling: the reserved target `AMENDMENT_WAVE_TARGET`
    stands in place of a task id, so no replan can orphan it (#196). argparse
    fills the positional slots in written order, so what landed in `task_id`
    is the text."""
    if args.text is not None:
        die(2, "--wave carries no task id, so at most one trailing "
               "positional argument (the ruling text) is legal; found "
               "a second one -- drop whichever was meant as a task id")
    if args.force:
        die(2, "--wave already has no task id for a plan-membership "
               "check to override; drop --force")
    if args.status:
        die(2, "--wave is a criteria-ruling target; --status names "
               "one task's status field and needs a task id, drop one")
    if getattr(args, "petition", None) is not None:
        die(2, "--petition names a petition of one task; --wave has none")
    print("ralphctl: recording a WAVE-SCOPED ruling (target "
          f"{AMENDMENT_WAVE_TARGET!r}, no task id) -- no replan can "
          "orphan it", file=sys.stderr)
    text = _amend_text(args, args.task_id)
    cdir = config_root(args.run_id)
    ruling = {"task_id": AMENDMENT_WAVE_TARGET, "waive": args.waive,
              "approach": _amend_resolve_approach(args)}
    with amendments_lock(cdir):
        before = _amend_repeat(args, amendment_entries(cdir), ruling, text,
                               _AmendBasis(False, "", None, []), set())
        fname = before["file"] if before else add_amendment(
            cdir, text=text, principal=_principal(), **ruling)
    kind = "waiver" if args.waive else "replacement"
    out(args, {"file": fname, "taskId": AMENDMENT_WAVE_TARGET,
               "waive": args.waive, "scope": "wave",
               "alreadyRecorded": before is not None},
        (f"this ruling was already recorded: {fname}; nothing new was "
         "recorded" if before else
         f"operator ruling recorded ({kind}): {fname} (applies to the wave "
         "at review time)"))


def _amend_repoint(args) -> None:
    """Give a recorded ruling (the `SEQ` of `--list`) another target: a task
    of the current plan, or the wave. Only one that was applied stays where it
    is. The ruling is bound anew: it answers a petition of its new target or
    none, a `--clause` ruling needs its clause in the new criteria, and a
    `--status` ruling a petitioned task."""
    if (args.task_id or args.text or args.file or args.waive
            or args.status or args.force or args.list
            or getattr(args, "clause", None) is not None):
        die(2, "--repoint only re-points an already-recorded ruling; "
               "drop the task id/text/--file/--waive/--status/--force/"
               "--list/--clause")
    if args.to and args.wave:
        die(2, "--repoint takes exactly one new target: --to <task-id> "
               "or --wave, not both")
    if not args.to and not args.wave:
        die(2, "--repoint needs a new target: --to <task-id> or --wave")
    if args.wave and getattr(args, "petition", None) is not None:
        die(2, "--petition names a petition of one task; --wave has none")
    new_target = AMENDMENT_WAVE_TARGET if args.wave else args.to
    cdir = config_root(args.run_id)
    entry = next((e for e in amendment_entries(cdir)
                  if e["seq"] == args.repoint), None)
    if entry is None:
        die(2, f"no recorded ruling with seq {args.repoint} "
               f"(see `ralphctl amend {args.run_id} --list`)")
    held = entry.get("petition")
    basis = (_amend_basis(args.run_id, args.to or entry["taskId"])
             if args.to or entry["scope"] == "task"
             else _AmendBasis(False, "", None, []))
    if args.to and basis.planned and basis.task is None:
        die(2, f"task {new_target!r} is not in this run's current "
               f"plan ({basis.where}); cannot re-point onto it")
    if entry["file"] in basis.ruled | applied_amendment_files(
            run_root(args.run_id)) | {
                p.get("ruling") for p in basis.petitions}:
        die(2, f"ruling {entry['file']} was already applied to task "
               f"{entry['taskId']} and cannot be re-pointed; record a "
               "new one")
    petition = None
    if args.to:
        petition = _amend_petition(args, basis, new_target, held) or next(
            (p for p in basis.petitions if p.get("id") == held
             and str(p.get("task")) == str(new_target)), None)
        _amend_closed_petition(petition)
        now = (basis.task or {}).get("status", "pending")
        if entry["status"] and basis.planned and now != TASK_STATUS_PETITIONED:
            die(2, f"ruling {entry['file']} is a --status ruling, which only "
                   f"a petitioned task takes; task {new_target} is {now!r} "
                   f"({basis.where}); nothing was recorded")
        if entry.get("clause"):
            _amend_one_clause(entry["clause"], new_target, basis)
    answers = petition and petition["id"]
    try:
        with amendments_lock(cdir):
            fname = repoint_amendment(
                cdir, args.repoint, new_target, answers,
                _amend_resolve_approach(args) if args.to else None,
                refused_amendment_rulings(run_root(args.run_id)))
    except FileNotFoundError as e:
        die(2, str(e))
    target_desc = "the wave" if args.wave else f"task {new_target}"
    rung, note = ({}, "") if args.wave else _amend_ring(args.run_id, fname)
    left = next((p for p in basis.petitions if p.get("id") == held
                 and held != answers
                 and p.get("state") == petitions.PETITION_OPEN), None)
    out(args, {"file": fname, "taskId": new_target, "seq": args.repoint,
               "petition": answers, **rung},
        f"operator ruling seq {args.repoint} re-pointed to "
        f"{target_desc}" + (f", petition {answers}" if answers else "")
        + f": {fname}" + (
            f"; petition {held} of task {left.get('task')} is still open and "
            "waits for a ruling" if left else "") + note)
    if "refused" in rung:
        sys.exit(2)


def _amend_orphaned_task_ids(args) -> set[str] | None:
    """Task 020 (D.11, #196): the taskIds currently IN this run's plan,
    read from the run dir's own copy
    (`read_tasks_doc(persist=False)` against `run_root(args.run_id)/
    tasks.json`, host-side, never the API or docker), so `--list` and
    `_operator_amendment_review_context`'s own plan-membership check can
    never disagree about which ids are absent.

    Returns `None` when there is no `tasks.json` at all yet -- exactly
    `_operator_amendment_review_context`'s own carve-out (no plan for an
    id to be absent FROM, so nothing is orphaned); callers treat that as
    "nothing orphaned" too.
    """
    res = read_tasks_doc(run_root(args.run_id), persist=False)
    if not res.present:
        return None
    return {str(t.get("id")) for t in res.tasks}


def _amend_entry_is_orphaned(e: dict, plan_ids: set[str] | None) -> bool:
    """A task-scoped ruling whose taskId is not in `plan_ids` -- a
    wave-scoped entry (`scope == "wave"`) is never orphaned (D.7/D.8, it
    names no task id a replan could remove), and `plan_ids is None` (no
    tasks.json yet) means nothing is orphaned either."""
    if plan_ids is None or e.get("scope") == "wave":
        return False
    return str(e.get("taskId")) not in plan_ids


_AMEND_LISTED_AS = {
    AMENDMENT_MODE_REOPEN: "reopen", AMENDMENT_MODE_AS_WRITTEN: "reopen",
    AMENDMENT_MODE_WAIVE: "waive", AMENDMENT_MODE_CLAUSE_WAIVE: "waive"}


def cmd_amend_list(args) -> None:
    """`ralphctl amend <run> --list` (task 028, #26): what operator rulings
    have been recorded for this run.

    Unlike `steer --list`, there is no live/API half to this at all --
    `ralphctl amend` never goes through the engine, so there is nothing for
    a running container to answer differently than the file on disk. Always
    reads `config_root(run_id)/amendments/` directly through the ONE shared
    reader (`engine.state.amendment_entries`), the same reader
    `_operator_amendment_review_context()` uses from inside the container --
    so "what `ralphctl amend --list` shows" and "what review was actually
    handed" can never disagree about which rulings exist.

    Task 020 (D.11, #196): a STATE column shows "ORPHANED" for a
    task-scoped ruling whose target is no longer in the CURRENT plan --
    the same fact `amendment_target_not_in_plan` escalates to the operator
    at review time -- so seeing it here needs no reader of `events.jsonl`
    at all, live container or not (this command never touches the API,
    see `test_amend_never_calls_docker_or_the_http_api`).
    """
    _require_run(args.run_id)
    entries = amendment_entries(config_root(args.run_id))
    plan_ids = _amend_orphaned_task_ids(args)
    refused = refused_amendment_rulings(run_root(args.run_id))
    if args.json:
        out_entries = []
        for e in entries:
            e = dict(e)
            e["orphaned"] = _amend_entry_is_orphaned(e, plan_ids)
            r = refused.get(e.get("file"))
            e["refused"] = r.get("reason") if r else None
            out_entries.append(e)
        print(json.dumps({"entries": out_entries}, indent=2))
        return
    print(_AMEND_SNAPSHOT_NOTICE, file=sys.stderr)
    if not entries:
        print("(no operator rulings recorded)")
        return
    # Task 017 (D.7, #196): a SCOPE column -- "wave" for a wave-scoped
    # ruling (`AMENDMENT_WAVE_TARGET`, `--wave`), "task" for every ordinary
    # task-scoped one -- reads straight off `amendment_entries`'s own
    # `scope` field, so `--list` and the review-time reader
    # (`_operator_amendment_review_context`) can never disagree about which
    # rulings are wave-scoped.
    print(f"{'SEQ':>3}  {'MODE':<7}  {'SCOPE':<5}  {'RECORDED':<25}  "
          f"{'TASK':<8}  {'STATE':<9}  RULING")
    for e in entries:
        if e.get("mode") == AMENDMENT_MODE_STATUS:
            mode = "status"
            preview = f"-> {e.get('status')}"
            reason = " ".join(str(e.get("text") or "").split())
            if reason:
                preview += f" ({reason})"
        else:
            mode = _AMEND_LISTED_AS.get(e.get("mode"), "replace")
            preview = " ".join(str(e.get("text") or "").split())
            if e.get("clause"):
                preview = f'"{e["clause"]}" -> {preview}'
        if e.get("petition"):
            preview = f"{e['petition']}: {preview}"
        if len(preview) > 60:
            preview = preview[:59] + "\u2026"
        seq = e.get("seq")
        scope = e.get("scope") or "task"
        task_col = "-" if e.get("taskId") == AMENDMENT_WAVE_TARGET \
            else str(e.get("taskId") or "-")
        state_col = "ORPHANED" if _amend_entry_is_orphaned(e, plan_ids) \
            else "-"
        # v0.38 C.2: a status ruling the engine refused when it applied it.
        _ref = refused.get(e.get("file"))
        if _ref:
            preview = f"refused: {_ref.get('reason')}  [{preview}]"
        print(f"{(str(seq) if isinstance(seq, int) else '-'):>3}  {mode:<7}  "
              f"{scope:<5}  {str(e.get('ts') or '-'):<25}  {task_col:<8}  "
              f"{state_col:<9}  {preview}")


def cmd_amend(args):
    """`ralphctl amend <run> <task-id> [text]`: record an operator ruling
    about one task, or, with `--wave`, about the whole wave. `--list` shows
    what is recorded, and `--repoint` gives a recorded ruling another target.

    Deliberately HOST-ONLY: it only ever WRITES into `config_root(run_id)`
    (`registry()/configs/<id>`), the SAME directory `ralphctl start`/`resume`
    bind-mount `:ro` as `/config` into the job's container. That is what makes
    a ruling unforgeable from inside: no process the container ever runs can
    write there. What it reads first, the run's plan and petitions, only
    decides whether the ruling is refused here; the engine checks the binding
    again when it applies it."""
    form = _amend_form(args)
    if args.list:
        if (args.task_id or args.text or args.file or args.waive
                or args.status or args.approach is not None or args.force
                or args.wave or args.repoint is not None or "clause" in form
                or getattr(args, "petition", None) is not None):
            die(2, "--list only shows this run's recorded operator rulings; "
                   "drop the task id/text/--file/--waive/--status/--clause/"
                   "--petition/--approach/--force/--wave/--repoint")
        cmd_amend_list(args)
        return
    _require_run(args.run_id)
    if args.repoint is not None:
        _amend_repoint(args)
    elif args.wave:
        _amend_wave(args)
    elif not args.task_id:
        die(2, "a task id is required (or --list to show recorded "
               "rulings, or --wave for a wave-scoped ruling)")
    else:
        _amend_task(args, form)


def cmd_interrupt(args):
    res = api(args.run_id, "POST", "/interrupt")
    out(args, res, _interrupt_report(res))


def cmd_pause(args):
    """The operator's pause: `paused` is theirs alone (v0.36 A), recorded as
    `pausedBy: "operator"` with the optional `--note`."""
    note = getattr(args, "note", None)
    out(args, api(args.run_id, "POST", "/pause",
                  body={"note": note} if note else None),
        "pausing at iteration boundary")


def cmd_unpause(args):
    """Release a `paused` run. v0.36 A.3: refused, naming the command that
    does apply, for an `awaiting_input` run (`answer`) and an `exhausted` one
    (`resume --<budget>`) -- checked on the run's status.json first, since an
    exhausted run's engine is no longer running to answer."""
    _require_run(args.run_id)
    refusal = unpause_refusal(
        args.run_id, read_run_json(run_root(args.run_id), "status.json", {}) or {})
    if refusal:
        die(5, f"unpause refused -- {refusal}")
    out(args, api(args.run_id, "POST", "/resume"), "unpaused")


def cmd_retry(args):
    """Task 016 (#5): wake a degraded run's infra backoff wait *now*. v0.30
    F.2: a run in a rate-limit wait (`rateLimitWait`) is woken the same way
    and re-runs the same work at once.

    Deliberately NOT `unpause`: a degraded run is not paused, it is sitting
    out an LLM-endpoint outage (`/status` health `degraded` + a populated
    `infraWait`). A manual retry also resets the outage-budget episode clock,
    so the accumulated wait no longer counts against
    `infra_outage_budget_s`. Exit codes follow pause/unpause/abort: the
    shared api() helper maps the engine's 409 ("not waiting on an infra
    fault" / "job finished") onto exit 5, and an unreachable container onto
    4; an unknown run id is rejected before any HTTP with the documented 3.
    """
    _require_run(args.run_id)
    out(args, api(args.run_id, "POST", "/retry"),
        "retrying now (infra backoff or rate-limit wait woken; an infra "
        "wake has its outage budget clock reset)")


def cmd_undefer(args):
    """#292: release one deferred task early -- `POST /tasks/<id>/undefer`
    through the same `api()` helper `steer`/`retry` use, so it writes nothing
    host-side: the engine's loop thread clears `deferredUntil` itself.

    Exit `0` released · `5` the engine's 409 (job finished, or the task is
    not deferred) · `3` unknown run · `4` API unreachable. An unknown task id
    is the engine's 404, which `api()` reports as exit `1`.
    """
    _require_run(args.run_id)
    res = api(args.run_id, "POST",
              f"/tasks/{urllib.parse.quote(str(args.task_id), safe='')}/undefer")
    out(args, res, f"undeferring task {res.get('taskId', args.task_id)} "
                   "(released at the loop's next selection)")


def cmd_budget(args):
    """Task 046 (#3): change a *running* job's iteration budget in flight;
    task 004 (#94 (c)+(d)) extends this to the other three `PATCH
    /config/budget` knobs task 003 added: `--approaches`
    (`maxApproaches`), `--timeout` (`jobDeadlineEpochS`) and
    `--iteration-timeout` (`iterationTimeoutS`); task 010 (v0.27
    requirement C.3) adds a fifth, `--cure-passes` (`curePassCeiling`), and
    v0.30 F.3 a sixth, `--rate-limit-wait` (`rateLimitMaxWaitS`, seconds).

    Thin operator front-end for `PATCH /config/budget` (task 045/003), taking
    the same spec syntax for all five knobs as `resume --iterations`/
    `--approaches`/`--timeout`/`--iteration-timeout`: `+N` tops up by N, a
    bare `N` sets the knob absolutely (so lowering is explicit -- a bare
    `-5` is an absolute negative value and is rejected, never read as a
    decrement). The positional `iterations` and the four flags are each
    independent and optional; any non-empty subset reaches the engine in
    ONE request (task 003's `patch_budget` accepts all five in one body).
    The bare positional keeps meaning the iteration spec exactly as before
    task 004 -- `ralphctl budget <run> +5` is unchanged.

    Only the shape is checked here; every semantic decision (below
    `iterationsUsed`/the current approach, job already finished, a deadline
    in the past, below the run's own cure passes already taken) belongs to
    the engine, which owns the live counters. Exit codes come from the
    shared api() helper, so they match pause/unpause/retry/abort: 0
    applied, 5 on the engine's 409 refusals, 1 on its 422 (invalid value),
    3 unknown run, 4 API unreachable, 2 for a locally malformed spec or an
    empty request (usage errors, same as `resume --iterations`).

    The change is live-engine only: `/config/job.yaml` is a read-only
    mount, so the engine cannot persist any of the five knobs there itself.
    `iterations`, `--cure-passes`/`curePassCeiling` and
    `--rate-limit-wait`/`rateLimitMaxWaitS` still PERSIST across a plain
    resume (`main._seed_iteration_budget`/`main._seed_rate_limit_max_wait`
    seed the first and last; `--cure-passes` is a per-approach top-up
    recorded in status.json's `cureRoundTopUps`, read from disk). Task 004/#94 (d)'s decision for the
    other three is the opposite: they are PROCESS-ONLY and a plain `resume`
    with no `--approaches`/`--timeout`/`--iteration-timeout` flag of its
    own REVERTS them to job.yaml's own value -- see `cmd_resume`'s
    docstring and docs/cli.md's budget table for the same statement in
    operator-facing form.
    """
    _require_run(args.run_id)
    body: dict[str, str] = {}
    _FLAG_TO_API_KEY = {
        "approaches": "maxApproaches",
        "timeout": "jobDeadlineEpochS",
        "iteration_timeout": "iterationTimeoutS",
        "cure_passes": "curePassCeiling",
        "rate_limit_wait": "rateLimitMaxWaitS",
        "input_timeout": "inputTimeoutMin",
    }
    if args.iterations is not None:
        spec = args.iterations.strip()
        if not re.fullmatch(r"\+?-?\d+", spec):
            die(2, f"budget: invalid value {spec!r} (expected e.g. +10 or 30)")
        body["iterations"] = spec
    for attr, api_key in _FLAG_TO_API_KEY.items():
        value = getattr(args, attr)
        if value is None:
            continue
        flag = "--" + attr.replace("_", "-")
        spec = value.strip()
        if not re.fullmatch(r"\+?-?\d+", spec):
            die(2, f"{flag}: invalid value {spec!r} (expected e.g. +10 or 30)")
        body[api_key] = spec
    spend_specs = None
    if args.spend or args.spend_approach:
        spend_specs, caps_before, caps_after = _budget_spend_caps(
            args, args.run_id)
        body["spendCaps"] = {
            level: list(raw) for level, raw in (
                ("overall", args.spend), ("per_approach", args.spend_approach))
            if raw}
    if not body:
        die(2, "budget: nothing to change -- pass an iteration spec, "
               "--approaches, --timeout, --iteration-timeout, --cure-passes "
               "--rate-limit-wait, --input-timeout, --spend or "
               "--spend-approach")
    offline = False
    if spend_specs is not None and list(body) == ["spendCaps"]:
        # a run whose prefix is not known may have a live engine: ask it
        _say_prefix_problem(args.run_id)
        name = run_container_name(args.run_id)
        offline = name is not None and _container_running(name) is not True
    if offline:
        # No live engine to tell: the caps are recorded in job.yaml, which is
        # what the next `resume` reads (an exhausted run has no container).
        res = {"spendCaps": caps_after, "previousSpendCaps": caps_before}
    else:
        res = api(args.run_id, "PATCH", "/config/budget", body)
    written: dict = {}
    if "spendCaps" in res:
        # #321 D: written to the run's job.yaml (host side; the engine's
        # /config mount is read-only) with source `budget` on every entry
        # the change touched, so a resume keeps it. The engine's answer is
        # what it applied to its live caps.
        written["spend_caps"] = res["spendCaps"] or None
    if "inputTimeoutMin" in res:
        # v0.36 E.1: persisted the same way, so a resume keeps the new timeout.
        written["input_timeout_min"] = res["inputTimeoutMin"]
    job_path = config_root(args.run_id) / "job.yaml"
    if written and job_path.is_file():
        job = _read_job_yaml(job_path)
        job.update(written)
        _record_budget_change(job, "budget", list(written))
        _write_job_yaml(job_path, job)
    lines = []
    if "iterations" in res:
        lines.append(f"iteration budget: {res.get('previous')} -> "
                     f"{res.get('iterations')} ({res.get('iterationsUsed')} used)")
    if "maxApproaches" in res:
        lines.append(f"approaches budget: {res.get('previousMaxApproaches')} "
                     f"-> {res.get('maxApproaches')}")
    if "iterationTimeoutS" in res:
        lines.append(f"iteration timeout: {res.get('previousIterationTimeoutS')}s "
                     f"-> {res.get('iterationTimeoutS')}s")
    if "jobDeadlineEpochS" in res:
        lines.append(f"job deadline: {res.get('previousJobDeadlineEpochS')} -> "
                     f"{res.get('jobDeadlineEpochS')} ({res.get('deadlineAt')})")
    if "curePassCeiling" in res:
        lines.append(f"cure pass ceiling: {res.get('previousCurePassCeiling')} "
                     f"-> {res.get('curePassCeiling')}")
    if "rateLimitMaxWaitS" in res:
        lines.append(f"rate-limit wait ceiling: "
                     f"{res.get('previousRateLimitMaxWaitS')}s -> "
                     f"{res.get('rateLimitMaxWaitS')}s")
    if "inputTimeoutMin" in res:
        lines.append(f"input timeout: {res.get('previousInputTimeoutMin')} min "
                     f"-> {res.get('inputTimeoutMin')} min"
                     + (" (a reminder every 24 h)"
                        if res.get("inputTimeoutMin") == 0 else ""))
    if "spendCaps" in res:
        lines += _spend_cap_lines(res.get("previousSpendCaps") or {},
                                  res["spendCaps"] or {})
    out(args, res, "\n".join(lines) if lines else json.dumps(res))


def cmd_abort(args):
    reason = args.reason or ""

    # Task 029 (#8): the engine records the same marker itself (loop.abort);
    # doing it host-side too covers the case where the container dies before
    # it gets that far. Either way `doctor --fix` must never auto-resume a
    # run the operator deliberately terminated. The record names the container
    # that was asked: the endpoint record can change while the command runs.
    def accepted(endpoint: Endpoint) -> None:
        _record_operator_stop(args.run_id, "abort", reason, endpoint.container)

    result = api(args.run_id, "POST", "/abort", {"reason": reason}, accepted=accepted)
    out(args, result, "aborting")


def _record_operator_stop(run_id: str, action: str, reason: str,
                          container: str | None) -> None:
    """Record what the operator did to `container` (PRD C): first the host's
    record in the control directory, then the operator-termination marker in
    the run directory. Either write that fails is told and stops neither the
    other one nor the command."""
    cdir = control_creds_dir(run_id)
    try:
        write_operator_stop(cdir, run_id, container, action, reason)
    except OSError as exc:
        _warn_of_unrecorded_stop(cdir / OPERATOR_STOP_FILE, exc)
    try:
        record_operator_termination(run_root(run_id), action, reason=reason,
                                    source="cli")
    except OSError as exc:
        _warn_of_unrecorded_stop(run_root(run_id) / OPERATOR_TERMINATION_FILE, exc)


def _warn_of_unrecorded_stop(path: Path, exc: OSError) -> None:
    print(f"ralphctl: warning: the stop is not recorded in {path}: "
          f"{exc.strerror or exc}", file=sys.stderr)


def _drop_operator_stop(run_id: str) -> None:
    """Remove the host's record of an operator's stop, of a run that is gone."""
    path = control_creds_dir(run_id) / OPERATOR_STOP_FILE
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        print(f"ralphctl: warning: {path} could not be removed: "
              f"{exc.strerror or exc}", file=sys.stderr)


def _end_operator_stop(run_id: str) -> None:
    """A new container of the run is up, so the stop before it is over (PRD C):
    remove the host's record and the operator-termination marker. One that
    cannot be removed is told, and keeps its veto on automatic resume."""
    cdir = control_creds_dir(run_id)
    path = cdir / OPERATOR_STOP_FILE
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        _warn_of_kept_stop(path, exc, read_operator_stop(cdir, run_id) is not None)
    try:
        remove_in_run_dir(run_root(run_id), OPERATOR_TERMINATION_FILE)
    except FileNotFoundError:
        pass
    except OSError as exc:
        try:
            vetoes = is_operator_termination(read_operator_termination(run_root(run_id)))
        except OSError:  # nor can automatic resume read it, so it resumes nothing
            vetoes = True
        _warn_of_kept_stop(run_root(run_id) / OPERATOR_TERMINATION_FILE, exc, vetoes)


def _warn_of_kept_stop(path: Path, exc: OSError, vetoes: bool) -> None:
    then = (": automatic resume stays off for this run while the file is there"
            if vetoes else "")
    print(f"ralphctl: warning: {path} could not be removed: "
          f"{exc.strerror or exc}{then}", file=sys.stderr)


def _teardown_container(run_id: str, reason: str, job: JobContainer, *,
                        stop_on_failed_removal: bool = False
                        ) -> tuple[str | None, list[siblings_mod.Candidate]]:
    """Take a run's containers down: ask the engine to shut down, remove the
    job container, reap the run's siblings, record the operator's stop.

    The ONE implementation of that sequence (task 029, #19): `stop` and
    `rm --force` must not be able to drift apart on the order of the steps,
    on the sibling reaping, or on the label discipline `_reap_siblings()`
    documents. The stop is recorded last, after the container is gone, so
    nothing races the engine's own writes -- `stop` is the sharpest case:
    `--force` removes the container while status.json may still say
    `running`, which is exactly the shape of a crashed run, and without the
    marker `doctor --fix` would restart it.

    Returns what could not be removed (or None), and the containers the reap
    left because of their label. `stop` ignores both, as it
    always ignored the first; the removal sequence keeps the run's state then, and passes
    `stop_on_failed_removal` so that a job container docker would not remove
    ends the sequence before the reap (E.2, F.3). A `ReapRefused` goes to the
    caller, after the record: the job container is gone by then.
    """
    try:
        # a run without an endpoint is not asked, and nothing is said: its
        # container goes all the same
        api(run_id, "POST", "/shutdown", say_no_endpoint=False)
    except SystemExit:
        pass
    time.sleep(1)
    removed = True
    if job.id is not None:  # only the container that was inspected
        removal = sh([DOCKER, "rm", "-f", job.id])
        removed = (removal.returncode == 0
                   or _is_missing_container_answer(removal.stderr, job.id))
    problem = None if removed else f"could not remove container {job.name}"
    if problem and stop_on_failed_removal:
        # E.2: a container that is still there keeps the run's state; the
        # caller reports the refusal and deletes nothing.
        return problem, []
    try:
        left, kept = _reap_siblings(run_id, job.prefix)
    finally:
        _record_operator_stop(run_id, "stop", reason, job.id)
    return problem or left, kept


def cmd_stop(args):
    status = read_run_json(run_root(args.run_id), "status.json", {})
    state = status.get("state")
    # Task 008 (v0.24 requirement B.1, #169): an `exhausted` run is HELD, not
    # working -- its job deadline (or iteration budget) expired, the
    # iteration that was in flight finished on its own, and the engine wrote
    # the position a later `resume` starts from. There is nothing in flight
    # for `abort` to interrupt, so `stop` accepts it exactly as it accepts a
    # run that has already stopped: no `--force` demanded, no `/abort` call,
    # straight to the teardown below. `timed_out` still stays out of
    # `TERMINAL_STATES` (a hold is not an outcome, and the hub must keep
    # reading it as still-holding) -- this gate is the one place the hold and
    # a stopped run are deliberately treated alike, which is what B.1 asks
    # for. `rm`'s own guard (cmd_rm) carries the same carve-out.
    # F.3: the check comes before any engine call or write.
    job = inspect_job_container(args.run_id)
    if job.state == CONTAINER_ABSENT and not run_root(args.run_id).exists():
        die(3, f"run {args.run_id} not found")
    if job.refusal:
        die(5, job.refusal)
    if (state not in TERMINAL_STATES
            and state not in (EXHAUSTED_STATE, LEGACY_TIMED_OUT_STATE)):
        if not args.force:
            die(5, "job still running — use `abort` first or `stop --force`")
    refusal = check_reap(args.run_id, job)
    if refusal:
        die(5, refusal)
    record_adopted_container(args.run_id, job)
    if (state not in TERMINAL_STATES
            and state not in (EXHAUSTED_STATE, LEGACY_TIMED_OUT_STATE)):
        try:
            api(args.run_id, "POST", "/abort", {"reason": "stop --force"},
                say_no_endpoint=False)
            time.sleep(2)
        except SystemExit:
            pass
    try:
        _teardown_container(args.run_id,
                            "stopped by operator (`ralphctl stop`)", job)
    except ReapRefused as exc:
        die(5, str(exc))
    out(args, {"stopped": args.run_id}, f"stopped {args.run_id} (run dir kept)")


def container_state(run_id: str) -> str:
    """The run's job container, in the four states E.2 tells apart:
    `CONTAINER_ABSENT` (Docker answered that no such container exists),
    `CONTAINER_EXITED`, `CONTAINER_RUNNING`, or `CONTAINER_LIVENESS_UNKNOWN`
    (no docker client, an unreachable or refusing daemon, a malformed answer:
    nothing established anything about the container).

    Asked through `_container_liveness` in its strict reading, so `rm`, the
    hub's delete endpoint and `status` share one inspect path and one
    meaning of "absent".

    A run whose prefix is not known is not asked about: unknown."""
    name = run_container_name(run_id)
    if name is None:
        return CONTAINER_LIVENESS_UNKNOWN
    return _container_liveness(name, strict=True)


def container_record_exists(run_id: str) -> bool:
    """Does docker positively know a container by this run's job container
    name (task 030, #19)? The boolean view of `container_state`: True for an
    exited or running container, False for absent AND for unknown -- callers
    that must not act on an undecided answer ask `container_state` itself,
    as `ralphctl rm` and the hub's delete endpoint do."""
    return container_state(run_id) in (CONTAINER_RUNNING, CONTAINER_EXITED)


class RunRemovalError(RuntimeError):
    """The run was not deleted: a container or the docker proxy's socket
    directory could not be removed."""


class RunRemovalRefused(RunRemovalError):
    """The run was not deleted: the reap found a container with the role
    `job` that is not this run's."""


def remove_run_state(run_id: str, *, job: JobContainer, reason: str,
                     forced: bool = True) -> list[dict]:
    """Take a run's containers and both of its directories away.

    The ONE removal sequence (task 030, #19), shared by `ralphctl rm` and the
    hub's `DELETE /api/runs/<id>`: leftover job container through
    `_teardown_container` (i.e. exactly `stop`'s path), siblings reaped even
    when there was no job container left to stop, then the run dir and the
    job config dir.

    Deliberately gate-free: whether this run MAY be deleted is the caller's
    question (F.3's checks included: `job` is the inspection that passed one,
    `check_reap` the other), and the two callers ask it differently on purpose -- `rm`
    accepts a zombie dir whose container is already gone, the hub insists on
    a recorded terminal state (see `ui_server.deletion_refusal`). Mixing the
    gate in here would force one policy on both.

    F.3's order: the teardown or the reap, the proxy's socket directory (A.3),
    the run and config directories and the host's record of an operator's stop,
    the run callbacks last. A teardown or reap that fails part way (a job
    container or a sibling docker would not remove, a listing it refused), or a
    socket directory that cannot be removed,
    raises `RunRemovalError` before the run's directories are touched: what was removed
    stays removed, the run's state and callbacks stay. `RunRemovalRefused` is
    the one for a `job`-role container that turned up after `check_reap` and
    does not pass; the reap then removes nothing.

    PRD C.2: the run's callback registrations and run file go once the run dir
    is gone. Deletion is one-way: callbacks that cannot be removed then are
    told on stderr and left to the callback process.

    Returns `{id, name}` of each container the reap left because of its
    `<prefix>.reap=no`, for the caller to name.

    `forced` says that the removal stops the run (`rm --force`, the hub's
    delete): without a job container that is recorded here, as the teardown
    records it with one.
    """
    record_adopted_container(run_id, job)
    try:
        if job.exists:
            # Exactly `stop`'s path (shutdown, job container, siblings,
            # marker), so a forced removal cannot drift from `stop` -- see
            # _teardown_container.
            problem, kept = _teardown_container(run_id, reason, job,
                                                stop_on_failed_removal=True)
        else:
            # No container record: nothing to stop, but siblings can outlive it.
            try:
                problem, kept = _reap_siblings(run_id, job.prefix)
            finally:
                if forced:
                    _record_operator_stop(run_id, "stop", reason, None)
    except ReapRefused as exc:
        raise RunRemovalRefused(f"{exc} — {run_id} was not deleted") from exc
    if problem:
        raise RunRemovalError(f"{problem} — {run_id} was not deleted")
    problem = remove_proxy_socket_dir(run_id)
    if problem:
        raise RunRemovalError(f"{problem} — {run_id} was not deleted; remove "
                              "that directory by hand and try again")
    shutil.rmtree(run_root(run_id), ignore_errors=True)
    shutil.rmtree(config_root(run_id), ignore_errors=True)
    _drop_operator_stop(run_id)
    _forget_callbacks(run_id)
    return [{"id": c.id, "name": c.name} for c in kept]


def _forget_callbacks(run_id: str) -> None:
    """PRD C.2: a deleted run takes its registrations and run file with it
    (`stop`, `abort`, `pause` and `repair` delete no run and leave both). The
    run is already gone, so what cannot be removed changes no outcome: it is
    told, and the callback process is started, if need be, to remove it."""
    from . import callbacks_register

    store = callbacks_store.Store()
    try:
        callbacks_register.forget_deleted(
            store, callbacks_store.Run.at(registry(), run_id))
    except (OSError, callbacks_store.StoreError) as exc:
        _leave_callbacks_to_process(store, run_id, exc)


def _forget_previous_callbacks(run_id: str) -> None:
    """PRD C.2: a `start` that uses the id of a deleted run again removes what
    that run's callbacks left, whether it registers one itself or not. If it
    cannot, it stops before an image is resolved or anything is created: the old
    callbacks would be called for the new run. An id without a run file has none, and one whose run
    file cannot be looked at is not held up either."""
    from . import callbacks_register

    store = callbacks_store.Store()
    try:
        callbacks_register.forget_previous(
            store, callbacks_store.Run.at(registry(), run_id))
    except OSError as exc:
        shared = (store.root, store.root / "registrations", store.root / "runs")
        others = (" (it holds the callbacks of other runs too)"
                  if Path(exc.filename) in shared else "")
        die(1, f"callbacks left from a deleted run {run_id} cannot be removed "
               f"({exc.strerror}). Remove {exc.filename}{others} and start "
               "again; the run is not started")


def _callbacks_problem(exc: Exception) -> str:
    problem = getattr(exc, "strerror", None) or str(exc)
    if getattr(exc, "filename", None):
        problem = f"{exc.filename}: {problem}"
    return problem


def _leave_callbacks_to_process(store: callbacks_store.Store, run_id: str,
                                exc: Exception) -> None:
    """Say that callback files of the deleted run `run_id` could not be removed
    and see that the callback process runs, which removes them once it can."""
    from . import callbacks_process

    print(f"ralphctl: {run_id} is deleted, but its callback registrations "
          f"and run file are not all removed ({_callbacks_problem(exc)}); the callback "
          "process removes what is left", file=sys.stderr)
    _say_down(callbacks_process.ensure_process_for_leftovers(store))


def _status_json_kind(rdir: Path) -> tuple[str, dict | None]:
    """`("ok", doc)`, `("missing", None)` or `("corrupt", None)` for a run's
    status.json (E.2): an unreadable or malformed file is not an absent one --
    a missing file is what a run that died before the engine wrote anything
    leaves, a corrupt one is a record nobody may guess about."""
    try:
        raw = read_in_run_dir(rdir, "status.json")
    except FileNotFoundError:
        return "missing", None
    except OSError:
        return "corrupt", None
    try:
        # UnicodeDecodeError is a ValueError: non-UTF-8 bytes are corrupt too.
        doc = json.loads(raw.decode("utf-8"))
    except ValueError:
        return "corrupt", None
    return ("ok", doc) if isinstance(doc, dict) else ("corrupt", None)


def cmd_rm(args):
    """Delete a run's state. Plain `rm` refuses while a container record
    exists (the safe default, unchanged); `--force` stops that container
    first and then deletes, so getting rid of a finished run is ONE command
    (task 029, #19).

    `--force` is a shortcut past a *stale* container, never a way to kill
    live work: it refuses unless the run's recorded state is terminal, and
    an absent/unreadable status.json counts as not-terminal (we cannot
    establish the job is over, so we do not act). Killing a live job stays
    explicit -- `abort`, or `stop --force`.

    Task 014 (#56): the reflect unwind's `finishing` state (engine/state.py's
    `LOADABLE_NONTERMINAL_STATES`, task 012) is neither of those two things -- the
    verdict is already settled, nothing is "still running" that `abort`
    could stop, but the terminal state is not yet on disk either. Plain `rm`
    refuses it with a reason naming the unwind (checked BEFORE the generic
    container-exists refusal below, and regardless of whether a container
    record exists, so a crashed-mid-unwind run dir with no container left
    still gets the accurate reason rather than falling through to a plain
    delete). `--force`'s terminal-state guard is widened here to accept
    `finishing` too -- deliberately, matching `ui_server.deletion_refusal`'s
    reasoning for the same state (task 013): a settled-but-not-yet-terminal
    verdict is exactly the case `--force` exists to let an operator past.

    Task 008 (v0.24 requirement B.1, #169): the deadline hold's `timed_out`
    state is accepted the same way, and for the stronger reason -- a held run
    has no iteration in flight at all, so `--force`'s guard lets it through
    like a stopped run, and plain `rm` gives it NO dedicated refusal of its
    own: the only thing that can refuse a `timed_out` run is the generic
    container-still-exists check every terminal run faces too.
    """
    run_id = args.run_id
    if not run_root(run_id).exists():
        die(3, f"run {run_id} not found")
    kind, doc = _status_json_kind(run_root(run_id))
    state = (doc or {}).get("state")
    if state == "finishing" and not args.force:
        die(5, "run is finishing (reflect unwind in progress) — wait for it "
               "to reach a terminal state, or use `rm --force`")
    if kind == "corrupt":
        die(5, f"status.json of {run_id} is unreadable or malformed — "
               "refusing to delete a run whose state cannot be read "
               "(`repair` can rebuild it)")
    job = inspect_job_container(run_id)
    if job.refusal:
        die(5, job.refusal)
    container, container_exists = job.state, job.exists
    if container_exists and not args.force:
        die(5, "container still exists — `stop` first (or `rm --force`)")
    # A container that has exited under a run that never wrote status.json is
    # an engine that died at startup: nothing is working, nothing is lost.
    startup_died = container == CONTAINER_EXITED and kind == "missing"
    if (container_exists and state not in TERMINAL_STATES
            and state not in ("finishing", EXHAUSTED_STATE,
                              LEGACY_TIMED_OUT_STATE)
            and not startup_died):
        die(5, f"job still running (state: {state or 'unknown'}) — `abort` "
               "first, then `rm --force`")
    # E.2: a RUNNING container is refused unless the recorded state is
    # terminal (an `on_complete: idle` run keeps its container up on purpose,
    # and its removal is unchanged). `finishing`, `exhausted` and `timed_out`
    # are let through above only for a container that is no longer running.
    if container == CONTAINER_RUNNING and state not in TERMINAL_STATES:
        die(5, f"job container is still running (state: {state}) — wait for "
               "it to reach a terminal state, or `stop` it first (`stop --force` "
               "while it still works), then `rm --force`")
    if not args.yes and sys.stdin.isatty():
        reply = input(f"delete all state for {run_id}? [y/N] ")
        if reply.lower() != "y":
            sys.exit(1)
    refusal = check_reap(run_id, job)  # after the question, which can wait long
    if refusal:
        die(5, refusal)
    try:
        kept = remove_run_state(
            run_id, job=job, forced=args.force,
            reason="stopped by operator (`ralphctl rm --force`)")
    except RunRemovalError as exc:
        die(5, str(exc))
    text = (f"stopped and removed {run_id}" if container_exists
            else f"removed {run_id}")
    for left in kept:
        text += (f"\nleft container {left['id'][:12]} ({left['name']}): "
                 f"labelled {siblings_mod.label_key('reap', job.prefix)}=no")
    out(args, {"removed": run_id, "stoppedContainer": container_exists,
               **({"keptContainers": kept} if kept else {})}, text)


_EVENTS_FILE = "events.jsonl"


def _refuse_event_log(rdir: Path, why: str) -> None:
    die(2, f"{rdir / _EVENTS_FILE} {why}, so the repair cannot be recorded there")


def _require_event_log(rdir: Path) -> None:
    """PRD B.2: `repair` ends here, before it changes anything, when its audit
    entry would have no regular or new file to go to."""
    if run_dir_kind(rdir, _EVENTS_FILE) not in (None, RUN_DIR_FILE):
        _refuse_event_log(rdir, "is not a regular file")


def _append_run_event(rdir: Path, type_: str, **data) -> dict:
    """CLI-side sibling of RunDir.emit() (src/ralphd/engine/state.py) for
    tooling that must append to a run's events.jsonl without a live engine
    holding the run dir's lock -- `repair`'s audit trail (PRD requirement
    E) being the first user. Deliberately never passed a secret value by
    any caller (repair only ever records file/field/key *names*, task ids,
    and issue descriptions -- never credential contents), so unlike
    RunDir.emit() this does not need scrub_text(). The file is opened through
    no link and only a regular or new one is appended to (B.2).
    """
    try:
        opened = open_in_run_dir(rdir, _EVENTS_FILE, append=True)
    except OSError as exc:
        _refuse_event_log(rdir, f"cannot be appended to ({exc.strerror})")
    with opened:
        opened.seek(0)
        last = 0
        for line in opened.read().decode(errors="replace").splitlines():
            try:
                last = max(last, json.loads(line).get("id", 0))
            except json.JSONDecodeError:
                continue
        event = {"id": last + 1, "ts": utcnow(), "type": type_, **data}
        opened.write((json.dumps(event) + "\n").encode())
    return event


_TASK_STATUSES = ("pending", "in-progress", "awaiting-validation", "validated",
                  "completed", "validation-failed", "failed", "skipped",
                  "petitioned", "superseded")
# Task 019 (requirement F, #60 pillar 3): now SEVEN statuses plus `pending`
# -- `awaiting-validation` (the vigilant worker's claim state) and
# `validated` (the vigilant verifier-granted terminal) joined the five
# task 025 counted, mirroring `engine.transitions.TASK_STATUSES` exactly.
# v0.20 requirement B.1 (#156, task 019) added `superseded` to that mirror:
# the engine writes it itself at a forced split, so a tasks.json carrying it
# must diagnose CLEAN here rather than as an unrecognized status. `ralphctl
# amend --status` deliberately does NOT accept it -- that surface validates
# against `OPERATOR_RULEABLE_TASK_STATUSES` instead (see `cmd_amend`).
# The two meanings of `failed` are told apart by the `failureKind` label
# (engine/state.py's `TASK_FAILURE_KINDS`), never by a sixth status, which
# is what keeps every surface that counts statuses adding up.
# `_diagnose_tasks_json` below validates both halves together.
_STATUS_STATES = ("starting", "running", "paused", "finishing", "exhausted", "awaiting_input",
                  "succeeded", "failed", "aborted")
# Recorded states that mean "a live engine still owns this run": if no
# container exists for one of these, the run is a zombie (task 021). Defined
# once in engine/state.py (task 024) -- the hub server needs the same set.
_NONTERMINAL_STATUS_STATES = LOADABLE_NONTERMINAL_STATES


def _diagnosed_json(rdir: Path, name: str) -> tuple[object, str | None]:
    """The JSON document in the run's file `name` for `repair`, as `(doc, None)`,
    or `(None, issue)` when it is absent, unreadable or malformed. A link and
    anything else that is not a regular file is unreadable, not absent."""
    try:
        return json.loads(read_run_text(rdir, name)), None
    except FileNotFoundError:
        return None, f"{name}: missing"
    except OSError as exc:
        return None, f"{name}: unreadable ({exc.strerror})"
    except ValueError as exc:
        return None, f"{name}: malformed JSON ({exc})"


def _diagnose_status_json(rdir: Path) -> list[str]:
    """Schema issues in status.json (docs/architecture.md 'State model'):
    must parse as a JSON object, carry a recognized 'state', and a
    schemaVersion this build actually knows (mirrors the engine's own
    refusal / doctor's registry_schema check, task 027/020)."""
    doc, issue = _diagnosed_json(rdir, "status.json")
    if issue:
        return [issue]
    if not isinstance(doc, dict):
        return ["status.json: expected a JSON object"]
    issues = []
    state = doc.get("state")
    if state is None:
        issues.append("status.json: missing 'state' field")
    elif state not in _STATUS_STATES and state != LEGACY_TIMED_OUT_STATE:
        issues.append(f"status.json: unrecognized state {state!r}")
    sv = doc.get("schemaVersion")
    if sv is not None and not isinstance(sv, int):
        issues.append("status.json: 'schemaVersion' should be an integer")
    elif isinstance(sv, int) and sv > CURRENT_SCHEMA_VERSION:
        issues.append(f"status.json: schemaVersion {sv} is newer than this "
                      f"build knows ({CURRENT_SCHEMA_VERSION})")
    return issues


def _diagnose_tasks_json(rdir: Path) -> list[str]:
    """Schema issues in tasks.json (docs/architecture.md 'tasks.json schema
    (v1)'). Absent entirely is normal for a run that hasn't finished
    planning yet -- not an error."""
    doc, issue = _diagnosed_json(rdir, "tasks.json")
    if issue:
        return [] if issue == "tasks.json: missing" else [issue]
    if not isinstance(doc, dict):
        return ["tasks.json: expected a JSON object"]
    tasks = doc.get("tasks")
    if tasks is None:
        return ["tasks.json: missing 'tasks' list"]
    if not isinstance(tasks, list):
        return ["tasks.json: 'tasks' should be a list"]
    issues = []
    seen_ids: set[str] = set()
    for i, t in enumerate(tasks):
        if not isinstance(t, dict):
            issues.append(f"tasks.json: tasks[{i}] is not an object")
            continue
        tid = t.get("id")
        label = tid if tid else f"tasks[{i}]"
        if not tid:
            issues.append(f"tasks.json: tasks[{i}] missing 'id'")
        elif tid in seen_ids:
            issues.append(f"tasks.json: duplicate task id {tid!r}")
        else:
            seen_ids.add(tid)
        if not t.get("title"):
            issues.append(f"tasks.json: task {label} missing 'title'")
        status = t.get("status")
        if status not in _TASK_STATUSES:
            issues.append(f"tasks.json: task {label} has unrecognized "
                          f"status {status!r}")
        # Task 025 (#33): `failureKind` is the label that tells the two
        # meanings of `failed` apart (engine/state.py owns the vocabulary).
        # Readers never crash on a bad one -- `task_failure_kind()` derives the
        # kind from `validationAttempts` instead -- so a wrong label is exactly
        # the kind of silent misreading `repair` exists to name. Reported for
        # the value AND for the placement: on anything but a `failed` task the
        # label describes nothing.
        kind = t.get("failureKind")
        if kind is not None and kind not in TASK_FAILURE_KINDS:
            issues.append(f"tasks.json: task {label} has unrecognized "
                          f"failureKind {kind!r} (expected one of "
                          f"{', '.join(TASK_FAILURE_KINDS)})")
        elif kind is not None and status != "failed":
            issues.append(f"tasks.json: task {label} has failureKind "
                          f"{kind!r} but status {status!r}, not 'failed'")
    return issues


def _diagnose_host_json(rdir: Path) -> list[str]:
    """Schema issues in host.json (cmd_start's/cmd_resume's meta dict).
    Absent entirely means the container was never successfully launched
    (or the file was deleted) -- worth reporting, not fatal to diagnose."""
    doc, issue = _diagnosed_json(rdir, "host.json")
    if issue:
        return [issue]
    if not isinstance(doc, dict):
        return ["host.json: expected a JSON object"]
    issues = []
    for key in ("runId", "container", "port", "apiUrl", "image", "startedAt"):
        if key not in doc:
            issues.append(f"host.json: missing '{key}' field")
    return issues


def _dangling_remedy(run_id: str) -> str:
    """THE remedy text for the dangling-container condition (task 025,
    issue #8): `doctor`'s registry sweep and `repair`'s per-run diagnosis
    both render this one string, so the operator can never read two
    recommendations pointing in different directions for the same run.

    One story, **resume-first**: the container died mid-run but the run
    dir (plan, notes, artifacts, iteration transcripts) is intact, so
    continuing the job is the useful default; `repair --set-state
    aborted` is the way to declare it over instead. Opt-in per-run
    auto-resume (`ralphctl doctor --fix`, task 027) automates exactly
    this `resume` step -- named here only, so this
    function stays the single source of the remedy.
    """
    return (f"continue it with `ralphctl resume {run_id}`, or record it as "
            f"over with `ralphctl repair {run_id} --set-state aborted` "
            f"(writes a reason naming the vanished container)")


def _diagnose_dangling_container(run_id: str) -> list[str]:
    """The dangling-container condition as a diagnosis line (task 021,
    requirement E): a run recorded non-terminal with no running container.
    Reuses `_dangling_run_entry` -- doctor's check -- rather than a second
    implementation, and names the fix (via `_dangling_remedy`, the same
    text doctor prints -- task 025) so `repair` stops reporting a zombie
    run as 'no issues found'.

    Task 021 (#31) widened the condition to the exited-but-present container;
    the issue text says which of the two shapes it is (`_dangling_phrase`),
    since the remedy is the same but where to look for the cause is not."""
    entry = _dangling_run_entry(run_id)
    if entry is None:
        return []
    state = read_run_json(run_root(run_id), "status.json", {}).get("state")
    issue = (f"container: {entry['container']} "
             f"{_dangling_phrase(entry, 'state')}, but "
             f"status.json still records state {state!r} -- "
             f"{_dangling_phrase(entry, 'why')}; "
             f"{_dangling_remedy(run_id)}")
    return [issue]


def _published_address(found: siblings_mod.Inspection) -> tuple[str, int] | None:
    """PRD A.4: where the host reaches the engine of the inspected container:
    on the host network what its environment tells the engine to listen on,
    else the one published binding of the engine's port."""
    if found.network_mode == "host":
        env = dict(entry.partition("=")[::2] for entry in found.env)
        return usable_address(env.get("RALPHD_BIND"), env.get("RALPHD_PORT"))
    bindings = found.ports.get("7777/tcp")
    if not (isinstance(bindings, list) and len(bindings) == 1
            and isinstance(bindings[0], dict)):
        return None
    return usable_address(bindings[0].get("HostIp"), bindings[0].get("HostPort"))


def _record_address(args) -> None:
    """PRD A.4: `repair --record-address`, the endpoint record of a run whose
    container is at work. It takes docker's word only: nothing of the run
    directory is read or written. Every check comes before the first write."""
    run_id = args.run_id
    cdir = config_root(run_id)
    try:
        lock = _take_launch_lock(run_id, wait=False)
    except OSError as exc:
        die(2, f"{cdir / LAUNCH_LOCK_FILE} cannot be opened: {exc}")
    with lock:
        job = inspect_job_container(run_id)
        if job.refusal:
            die(5, job.refusal)
        if not job.running:
            die(2, f"container {job.name} is not running, so it has no address "
                   f"to record; `ralphctl resume {run_id}` writes the record")
        address = _published_address(job.found)
        if address is None or not is_full_id(job.id):
            die(2, f"docker's answer for container {job.name} holds no single "
                   "usable address of the engine with a full container id; "
                   "nothing was recorded")
        bind, port = address
        # the namespace record first: the endpoint record is only good beside it
        try:
            cdir.mkdir(parents=True, exist_ok=True)
            write_run_namespace(cdir, job.prefix, job.id)
        except OSError as exc:
            die(2, f"{cdir / NAMESPACE_FILE} was not written: {exc}")
        try:
            write_endpoint(cdir, run_id, job.id, bind, port)
        except OSError as exc:
            die(2, f"{cdir / ENDPOINT_FILE} was not written: {exc}")
    url = Endpoint(run_id, job.id, bind, port).url
    out(args, {"runId": run_id, "action": "record-address", "container": job.id,
               "apiUrl": url},
        f"{run_id}: recorded the API address {url} (container {job.id[:12]})")


def cmd_repair(args):
    """PRD requirement E: non-interactive diagnosis (and, guarded, fixes)
    for a run dir left in an inconsistent shape by a crash outside the
    paths the engine's own crash-consistency handling already covers.
    Refuses to touch any run whose container is currently running -- a
    live engine already owns that run dir's on-disk state -- and appends
    a `type: repair` audit line to events.jsonl for every invocation,
    describing what was checked/changed (never any secret value).

    `--set-state <state>` (task 009) is a guarded escape hatch for a run
    whose container died without the engine ever writing a terminal
    state -- it overwrites status.json's 'state' field directly, bypassing
    diagnosis, after validating the requested value against the same
    `_STATUS_STATES` list diagnosis checks against. When the run was in
    fact a zombie (recorded non-terminal, container gone -- task 021's
    condition), it also writes a `reason` saying the container vanished,
    so the terminal state on disk is self-explaining rather than a bare
    state flip.

    `--record-address` is the exception to both (`_record_address`): it is for
    a running job, and writes only the run's config directory.

    `--env KEY=VAL` (task 010) adds/updates a recorded value in the
    persisted env wiring (`env-wiring.json`, task 001's
    `_write_extra_env_wiring`/`_read_extra_env_wiring`) -- the exact
    hand-edit the operator performed live before this feature existed,
    done safely: 0600 preserved, the value never echoed to stdout/stderr
    or written into the audit event (only the KEY name is recorded).
    """
    run_id = args.run_id
    _require_run(run_id)
    rdir = run_root(run_id)
    set_state = getattr(args, "set_state", None)
    env_updates = getattr(args, "env", None)
    if getattr(args, "record_address", False):
        if set_state is not None or env_updates:
            die(2, "--record-address cannot be combined with --set-state or --env")
        _record_address(args)
        sys.exit(0)
    unknown_prefix = _prefix_problem(run_id)
    if unknown_prefix:
        # docker is not asked about such a run, so whether it is live is not
        # known and nothing of it is changed
        if set_state is not None or env_updates:
            die(5, unknown_prefix)
    else:
        job = inspect_job_container(run_id)
        if job.exists and job.refusal:
            # another installation holds the name
            die(5, job.refusal)
        if job.running:
            die(5, f"container {job.name} is running -- repair refuses to touch "
                   "a live run; `abort` or `stop` it first")

    # every mode below ends with an audit entry: none starts without a place
    # for it (B.2)
    _require_event_log(rdir)

    # the zombie condition, computed once for both the --set-state reason
    # and diagnosis (doctor's check, one implementation).
    dangling = _dangling_run_entry(run_id)
    if set_state is not None:
        if set_state not in _STATUS_STATES:
            die(2, f"--set-state: invalid state {set_state!r} (expected "
                   f"one of {', '.join(_STATUS_STATES)})")
        try:
            doc = json.loads(read_run_text(rdir, "status.json"))
        except OSError as e:
            # nothing of status.json there, a link included: nothing is read,
            # and the write below puts a new file in its place
            if e.errno not in NOTHING_THERE:
                die(1, f"status.json: unreadable ({e.strerror})")
            doc = {}
        except ValueError as e:
            die(1, f"status.json: malformed JSON ({e}) -- fix it by hand "
                   f"before --set-state")
        if not isinstance(doc, dict):
            die(1, "status.json: expected a JSON object")
        old_state = doc.get("state")
        doc["state"] = set_state
        # task 021: a zombie run (recorded non-terminal, no running
        # container) gets a reason explaining what happened to the
        # container -- the same field the engine writes on its own terminal
        # transitions. #31: worded per liveness, so an operator reading
        # status.json months later is not told a container vanished when it
        # is still there, exited.
        reason = None
        if dangling is not None:
            reason = (f"container {dangling['container']} "
                      f"{_dangling_phrase(dangling, 'state')} "
                      f"({_dangling_phrase(dangling, 'why')}); state "
                      f"{old_state!r} -> {set_state!r} by `ralphctl repair "
                      f"--set-state`")
            doc["reason"] = reason
        try:
            write_in_run_dir(rdir, "status.json", json.dumps(doc, indent=2), mode=0o600)
        except OSError as e:
            die(1, f"status.json cannot be written ({e.strerror})")
        _append_run_event(rdir, "repair", action="set-state",
                          old=old_state, new=set_state, reason=reason)
        result = {"runId": run_id, "action": "set-state", "old": old_state,
                  "new": set_state, "reason": reason}
        human = f"{run_id}: state {old_state!r} -> {set_state!r}"
        if reason:
            human += f"\n  reason: {reason}"
        out(args, result, human)
        sys.exit(0)

    if env_updates:
        cdir = config_root(run_id)
        pairs = _read_extra_env_wiring(cdir)
        # ordered dict of name -> value so "add or update" replaces an
        # existing key in place (rather than appending a shadowing
        # duplicate) -- keeps env-wiring.json's list one entry per name.
        by_name: dict[str, str] = {}
        order: list[str] = []
        for kv in pairs:
            k, _, v = kv.partition("=")
            if k not in by_name:
                order.append(k)
            by_name[k] = v
        updated_keys: list[str] = []
        for kv in env_updates:
            k, sep, v = kv.partition("=")
            if not sep or not k:
                die(2, f"--env: expected KEY=VAL, got {kv!r}")
            if k not in by_name:
                order.append(k)
            by_name[k] = v
            updated_keys.append(k)
        new_pairs = _without_reserved_env([f"{k}={by_name[k]}" for k in order])
        updated_keys = [k for k in updated_keys if k not in RESERVED_LAUNCH_ENV]
        _write_extra_env_wiring(cdir, new_pairs)
        _append_run_event(rdir, "repair", action="env", keys=updated_keys)
        result = {"runId": run_id, "action": "env", "keys": updated_keys}
        out(args, result, f"{run_id}: updated env wiring key(s): "
                          f"{', '.join(updated_keys)}")
        sys.exit(0)

    checked = ["status.json", "tasks.json", "host.json", "container"]
    issues = (_diagnose_status_json(rdir) + _diagnose_tasks_json(rdir)
              + _diagnose_host_json(rdir) + _diagnose_dangling_container(run_id))
    if unknown_prefix:
        issues.append(f"container: not checked -- {unknown_prefix}")
    _append_run_event(rdir, "repair", action="diagnose", checked=checked,
                      issueCount=len(issues), issues=issues)
    result = {"runId": run_id, "checked": checked, "issues": issues,
              "ok": not issues, "dangling": dangling}
    if issues:
        human = (f"{run_id}: {len(issues)} issue(s) found\n"
                  + "\n".join(f"  - {i}" for i in issues))
    else:
        human = f"{run_id}: no issues found ({', '.join(checked)})"
    out(args, result, human)
    sys.exit(0 if not issues else 1)


def cmd_docs(args):
    """A run's state documents (task 021, #18.2): `notes.md`,
    `review-findings.md`, `composite-prd.md` and the effective `job.yaml`
    -- the prose an operator goes looking for when a run ended badly, and
    which until now was only reachable by knowing the registry layout and
    `cat`-ing files (which is also how `job.yaml`'s secrets got read out
    loud).

    With no document named: the LISTING -- every known document with its size
    or the fact that this run never wrote it (`state.RUN_DOCUMENT_ABSENT`),
    because *which* documents exist is itself part of the answer. With one
    named (key or file name, e.g. `notes` or `notes.md`): its header block
    plus the whole body.

    `job.yaml` is redacted mechanically -- masked by key name AND scrubbed by
    value, see `engine.redact.redact_job_yaml` -- so this command is a safe
    thing to paste into an issue, unlike the `cat` it replaces.

    Purely on-disk, like `ralphctl iteration`: every one of these files is
    written by the engine, the agent or `start` itself into directories the
    host holds, so a live run and one whose container is long gone read
    identically and there is no live API to fall back from.
    """
    _require_run(args.run_id)
    root = run_root(args.run_id)
    cdir = config_root(args.run_id)
    if not args.name:
        docs = run_documents(root, cdir, bodies=False)
        out(args, {"runId": args.run_id, "documents": docs},
            "\n".join([f"run:       {args.run_id}",
                       *format_run_document_listing(docs)]))
        return
    doc = run_document(root, args.name, cdir)
    if doc is None:
        die(2, f"unknown document: {args.name} (expected one of "
               f"{', '.join(run_document_keys())}, or a file name)")
    if not doc["exists"]:
        present = [d["key"] for d in run_documents(root, cdir, bodies=False)
                   if d["exists"]]
        die(1, f"run {args.run_id} has no {doc['name']} "
               f"({RUN_DOCUMENT_ABSENT}; on disk: "
               f"{', '.join(present) if present else 'none of them'})")
    if args.json:
        # `text` is the same complete rendering the human output prints (and
        # the hub dialog shows, task 022), `body` the document alone.
        print(json.dumps({"runId": args.run_id, **doc,
                          "text": run_document_text(doc)}, indent=2))
        return
    print(f"run:       {args.run_id}")
    text = run_document_text(doc)
    # A document body normally ends in its own newline; `print` would add a
    # second one and make the output not `cat`-like.
    sys.stdout.write(text if text.endswith("\n") else text + "\n")


# Where `ralphctl artifacts <run> pull` copies to when no destination is
# given -- spelled once, since the parser's help text quotes it.
_DEFAULT_ARTIFACTS_DEST = "./artifacts"


def _die_no_artifact(run_id: str, entry: dict) -> None:
    """Exit 1 for an artifact that is not there to read: never written, or a
    link, which is not followed."""
    why = (ARTIFACT_LINK if entry["kind"] == ARTIFACT_KIND_LINK
           else RUN_DOCUMENT_ABSENT)
    present = [e["path"] for e in artifact_entries(run_root(run_id))
               if e["kind"] != ARTIFACT_KIND_LINK]
    die(1, f"run {run_id} has no artifacts/{entry['path']} ({why}; on disk: "
           f"{', '.join(present) if present else 'nothing'})")


def _pull_artifacts(root: Path, dest: Path) -> list[str]:
    """Copy the regular files and the directories of the run's `artifacts/` into
    `dest`, following no link below the run directory and naming each link on
    stderr. Returns what could not be copied."""
    failed: list[str] = []

    def skipped(name: str) -> None:
        print(f"ralphctl: skipped a link: {name}", file=sys.stderr)

    def cannot(rel: str, exc: OSError) -> None:
        failed.append(f"{ARTIFACTS_DIR_NAME}/{rel}: {exc.strerror}")

    if run_dir_kind(root, ARTIFACTS_DIR_NAME) == RUN_DIR_LINK:
        skipped(ARTIFACTS_DIR_NAME)
        return failed
    for rel, kind in walk_run_dir(root, ARTIFACTS_DIR_NAME, onerror=cannot):
        name, target = f"{ARTIFACTS_DIR_NAME}/{rel}", dest / rel
        try:
            if kind == RUN_DIR_LINK:
                skipped(name)
            elif kind == RUN_DIR_DIR:
                target.mkdir(exist_ok=True)
            elif kind == RUN_DIR_FILE:
                _copy_run_file(root, name, target)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                skipped(name)
            else:
                cannot(rel, exc)
    return failed


def _copy_run_file(root: Path, name: str, target: Path) -> None:
    """Copy the regular file `root/name`, with its mode and times, to `target`."""
    with open_in_run_dir(root, name) as source:
        found = os.fstat(source.fileno())
        # `dest` may be the run's own `artifacts/`: opening would empty the file
        if target.exists() and os.path.samestat(found, target.stat()):
            raise OSError(errno.EINVAL, "source and destination are the same file")
        with target.open("wb") as copy:
            shutil.copyfileobj(source, copy)
    os.chmod(target, stat_mod.S_IMODE(found.st_mode))
    os.utime(target, ns=(found.st_atime_ns, found.st_mtime_ns))


def cmd_artifacts(args):
    """What the job left behind in `artifacts/` (task 023, #18.3).

    `ls` lists the tree (well-known files labelled with the name they can be
    asked for); `show <name>` prints ONE artifact inline -- above all the
    reflect phase's `report`/`suggestions`, which were previously reachable
    only by knowing the registry layout and `cat`-ing files; `pull` copies the
    whole directory out, unchanged.

    Purely on-disk, like `ralphctl docs`/`iteration`: these files are written
    by the agent into a directory the host holds, so a live run and one whose
    container is long gone read identically and there is no live API to fall
    back from.
    """
    _require_run(args.run_id)
    root = run_root(args.run_id)
    if args.action == "pull":
        dest = Path(args.name or _DEFAULT_ARTIFACTS_DEST)
        dest.mkdir(parents=True, exist_ok=True)
        failed = _pull_artifacts(root, dest)
        if failed:
            die(1, f"could not copy every artifact to {dest}: {'; '.join(failed)}")
        out(args, {"pulled": str(dest)}, f"artifacts copied to {dest}")
        return
    if args.action == "show":
        if not args.name:
            die(2, "artifacts show needs a name (one of "
                   f"{', '.join(artifact_names())}, or a path under "
                   "artifacts/)")
        entry = artifact(root, args.name)
        if entry is None:
            die(2, f"not an artifact name: {args.name} (expected one of "
                   f"{', '.join(artifact_names())}, or a path under "
                   "artifacts/)")
        if not entry["exists"]:
            _die_no_artifact(args.run_id, entry)
        text = artifact_text(entry)
        if args.json:
            # `text` is the same complete rendering the human output prints
            # (and the hub dialog shows, task 024), `body` the artifact alone.
            print(json.dumps({"runId": args.run_id, **entry, "text": text},
                             indent=2))
            return
        print(f"run:       {args.run_id}")
        # An artifact normally ends in its own newline; `print` would add a
        # second one and make the output not `cat`-like.
        sys.stdout.write(text if text.endswith("\n") else text + "\n")
        return
    entries = artifact_entries(root)
    out(args, {"runId": args.run_id, "artifacts": entries},
        "\n".join([f"run:       {args.run_id}",
                   *(format_artifact_listing(entries) if entries
                     else [NO_ARTIFACTS])]))


def cmd_router(args):
    """This run's router calls (task 022, P, #80): `ls` lists every
    decision the router made -- most runs have none, since the only
    router-ambiguous state shipped today is the opt-in peer plan-review
    gate's `plan_review` (`transitions.ROUTER_FALLBACK`'s one real entry,
    task 019) and every other hat decides its own edge without ever
    reaching `engine.router` -- `show <index>` prints one decision's full
    header block.

    Purely on-disk, like `ralphctl artifacts`: `state.router_call_entries`
    reads `artifacts/router/decisions.jsonl`, the engine's own append-only
    write, so a live run and one whose container is long gone read
    identically. Every entry says explicitly that it consumed no iteration
    and no approach (`state.ROUTER_CALL_NOTE`) -- never presented as a work
    iteration, and it needs no `iterations/NNNN/` directory of its own.
    """
    _require_run(args.run_id)
    root = run_root(args.run_id)
    entries = router_call_entries(root)
    if args.action == "show":
        try:
            index = int(args.index)
        except (TypeError, ValueError):
            die(2, "router show needs a numeric index (see `router ls`)")
        entry = next((e for e in entries if e["index"] == index), None)
        if entry is None:
            die(1, f"run {args.run_id} has no router call #{index} "
                   f"(recorded: {len(entries)})")
        if args.json:
            print(json.dumps({"runId": args.run_id, **entry}, indent=2))
            return
        print(f"run:       {args.run_id}")
        sys.stdout.write("\n".join(router_call_summary_lines(entry)) + "\n")
        return
    out(args, {"runId": args.run_id, "routerCalls": entries},
        "\n".join([f"run:       {args.run_id}",
                   *(format_router_calls_listing(entries) if entries
                     else [NO_ROUTER_CALLS])]))


# ------------------------------------------- the review-and-apply verb (041)
# `artifacts/reflection/suggestions.diff` is what a finished run proposes about
# the loop's own material, and until now nothing could apply it: the reflect
# prompt forbids the agent from doing so (SPEC §16), and no host-side surface
# could either, so v0.6's diff became eight hand-typed issues. This verb is the
# operator's half of that loop -- and its whole safety property is that
# **nothing is written unseen**: every invocation prints the diff and the plan
# first, and only `apply --yes` goes on to write. The matcher, the plan and the
# single writer live in `cli/patch.py`; what is here is the run dir, the target
# tree, the ordering and the exit codes.

# The section headers of the verb's output. Spelled once, because the tests
# assert the ORDER of these markers -- "was the diff shown before anything was
# written" is exactly the property that cannot be checked against retyped
# copies of the words.
SUGGESTIONS_DIFF_HEADER = "--- the diff as proposed ---"
SUGGESTIONS_PLAN_HEADER = "--- what it would touch ---"
SUGGESTIONS_WROTE_HEADER = "--- what was written ---"

# `apply` with no explicit act. Shown *after* the plan, so the run that stops
# here is also the run that showed the operator what would happen.
SUGGESTIONS_NEEDS_YES = (
    "nothing written -- re-run the same command with `--yes` to apply this "
    "plan")

# A well-formed diff that does not fit the target tree. The per-hunk detail
# (path, `@@` header, reason) comes from `patch.HunkFailure`, never from here.
SUGGESTIONS_REFUSED = "refusing to apply a diff that does not fit the target"

# ------------------------------------------- the two refusals of P part 2 (029)
# "Never mid-flight", made checkable. Two things can tie the tree a diff is
# about to be written into to a job that is running *right now*, and both of
# them are the requirement's case:
#
#   * the run is executing an image built from exactly this tree -- host.json's
#     `imageHash` is the content hash `start` tagged that image by, so the
#     prompt files about to be rewritten are the ones it is running. Nothing
#     reaches the live container (the prompts are baked in), which is precisely
#     the damage: from that moment the checkout no longer says what the run
#     under observation is doing, and SPEC's "every run stays reproducible
#     against known prompt material" stops being true for it;
#   * the tree is (or contains, or sits inside) the run's mounted workspace --
#     then the write lands in a directory a live iteration is editing, on top of
#     whatever it has half-finished there.
#
# Deliberately no override flag: applying to a copy is always available
# (`--target`), and a diff reaches a job only through the *next* `start`, so
# waiting costs nothing. The recorded state alone is not enough to refuse on --
# a run recorded `running` whose container is long gone would block every apply
# forever (`doctor` owns that condition) -- so a tie is confirmed with the same
# three-valued liveness question `resume`/`repair` ask.
SUGGESTIONS_MIDFLIGHT_REFUSED = (
    "refusing to write the material a live run is executing under")
SUGGESTIONS_MIDFLIGHT_WORKFLOW = (
    "apply to a copy of the tree instead (`--target DIR`), or let the run "
    "finish first -- a diff reaches a job only through the next `start`, never "
    "mid-flight")
SUGGESTIONS_MIDFLIGHT_HEADER = "--- live runs tied to this tree ---"
MIDFLIGHT_REASON_IMAGE = ("it is executing the image built from this tree "
                          "(imageHash {hash})")
MIDFLIGHT_REASON_WORKSPACE = "this tree is its mounted workspace ({path})"

# SPEC §16's conflict question: what happens when two runs propose edits to the
# same prompt. Answer: the second one is never taken silently, because the verb
# refuses to apply either while both still apply, and names both diffs. The
# matcher is context-exact, so applying both in sequence does not corrupt a file
# -- it produces a *third* version of it that neither run proposed and nobody
# reviewed, and the operator would never be told that is what happened. Only a
# sibling diff that would still be written counts as a conflict: one whose own
# plan no longer applies (stale, or already landed) can take nothing from this
# one. `--ignore-conflicts` is the operator's explicit "this run's suggestions
# win" -- a second act, like `--yes`, never a default.
SUGGESTIONS_CONFLICT_REFUSED = (
    "refusing to apply one of two diffs that both propose edits to the same "
    "file")
SUGGESTIONS_CONFLICT_WORKFLOW = (
    "decide which run's suggestions win: re-run with `--ignore-conflicts` to "
    "apply this one (the other diff is then re-planned against what was "
    "written, and refused if it no longer fits), or apply the other run's diff "
    "instead")
SUGGESTIONS_CONFLICT_HEADER = "--- other runs proposing edits to the same files ---"

# Requirement P part 3 (task 030): taking SOME of a diff's suggestions. Six of
# eight is a real operator need -- v0.6's diff became eight issues and two of
# them were wrong -- and the answer is a selection made before the plan exists
# (`patch.select_patches`), by whole file, not a half-finished write: what is
# selected is planned, shown and written all-or-nothing like any other plan, and
# what is left out is printed beside it so the record of a partial apply says it
# was partial. Hunk-level selection is refused, and the reason is that a `@@`
# header is not a stable name to select by -- the same file's hunks renumber the
# moment one of them applies -- while a path is exactly what the plan prints.
SUGGESTIONS_ONLY_HEADER = "--- left out by --only ---"
SUGGESTIONS_ONLY_UNKNOWN = "--only names a path this diff does not touch"
SUGGESTIONS_ONLY_WORKFLOW = (
    "select whole files, by the paths the plan lists; hunks are not separately "
    "selectable -- to take part of one file, take the whole file and edit the "
    "rest back out, or apply to a scratch copy (`--target DIR`) and carry "
    "across what you wanted")


def _suggestions_tree_ties(rdir: Path, root: Path, source_hash: str) -> list[str]:
    """Why one run dir is tied to the target tree, in the wording shown -- an
    empty list when it is not tied to it at all.

    Containment counts in *both* directions for the workspace tie: a diff path
    under a workspace mounted inside the tree is as much a live iteration's file
    as the other way round, and this is a refusal, so the generous reading is
    the safe one.
    """
    reasons = []
    rec = image_record(rdir)
    if rec.get("imageHash") and rec["imageHash"] == source_hash:
        reasons.append(MIDFLIGHT_REASON_IMAGE.format(hash=source_hash))
    meta = read_run_json(rdir, "host.json", {}) or {}
    spelled = [meta.get("workspace")]
    if isinstance(meta.get("workspaces"), dict):
        spelled += list(meta["workspaces"].values())
    for value in spelled:
        if not isinstance(value, str) or not value.strip():
            continue
        try:
            ws = Path(value).expanduser().resolve()
        except OSError:                                   # pragma: no cover
            continue
        if ws == root or ws in root.parents or root in ws.parents:
            reasons.append(MIDFLIGHT_REASON_WORKSPACE.format(path=ws))
    return reasons


def _suggestions_midflight(root: Path, source_hash: str) -> list[dict]:
    """Every run that is running *right now* and tied to the target tree.

    One status.json read per run, the tie computed from files, and the docker
    liveness question asked only for a run that both claims to be non-terminal
    and is tied to this tree -- so a registry full of finished runs costs no
    docker calls at all.
    """
    runs_dir = registry() / "runs"
    if not runs_dir.is_dir():
        return []
    live = []
    for d in sorted(runs_dir.iterdir()):
        status = read_run_json(d, "status.json", {})
        if not isinstance(status, dict) or \
                status.get("state") not in LOADABLE_NONTERMINAL_STATES:
            continue
        reasons = _suggestions_tree_ties(d, root, source_hash)
        if not reasons:
            continue
        name = run_container_name(d.name)
        if name is None:
            _say_prefix_problem(d.name)
            continue
        if _container_liveness(name) != CONTAINER_RUNNING:
            continue
        live.append({"runId": d.name, "state": status.get("state"),
                     "reasons": reasons})
    return live


def _suggestions_conflicts(root: Path, run_id: str,
                          plan: patch.PatchPlan) -> list[dict]:
    """Other runs whose own `suggestions.diff` still applies to a file this plan
    would write (SPEC §16's two-runs question).

    A sibling diff is planned against the same tree, in memory, exactly the way
    this one was: unreadable or non-applying siblings are not conflicts, because
    they can never be written and so can never take anything from this diff.
    """
    runs_dir = registry() / "runs"
    mine = {c.path for c in plan.changes}
    if not mine or not runs_dir.is_dir():
        return []
    found = []
    for d in sorted(runs_dir.iterdir()):
        if d.name == run_id:
            continue
        rel = artifact_relpath("suggestions")
        try:
            other = patch.plan_text(root, read_run_text(d, f"artifacts/{rel}"))
        except (OSError, UnicodeDecodeError, patch.PatchError):
            continue
        if not other.ok:
            continue
        shared = sorted(mine & {c.path for c in other.changes})
        if shared:
            found.append({"runId": d.name, "diff": f"artifacts/{rel}",
                          "paths": shared})
    return found


def _suggestions_target(args) -> Path:
    """The tree a reflection diff is applied to.

    Default: the ralphd checkout this `ralphctl` runs out of -- the tree whose
    `src/ralphd/prompts/` the diff was written against and whose content hash
    decides which image the *next* `start` builds and runs. A wheel/pipx
    install has no such checkout (`image.source_root()` is None, and absence is
    an answer there too), so it is a usage error rather than a guess.
    """
    if getattr(args, "target", None):
        root = Path(args.target).expanduser()
        if not root.is_dir():
            die(2, f"--target is not a directory: {root}")
        return root.resolve()
    root = image.source_root()
    if root is None:
        die(2, "this ralphd install has no source checkout to apply a diff to "
               "(no container/Dockerfile beside it -- the wheel/pipx case); "
               "name the tree with --target")
    return root


def _suggestions_diff(run_id: str) -> dict:
    """The run's `suggestions.diff` artifact entry, or exit 1 saying so."""
    entry = artifact(run_root(run_id), "suggestions")
    if not entry["exists"]:
        _die_no_artifact(run_id, entry)
    return entry


def cmd_suggestions(args):
    """Show -- and, on an explicit act, apply -- a run's reflection diff
    (task 041, requirement P).

    `show` (the default) prints the diff and the exact list of files it would
    touch, and writes nothing at all. `apply --yes` prints the same two things
    *first* and then writes, all-or-nothing. A diff that does not fit the target
    tree is refused with the file and the `@@` header of every hunk that failed,
    exit 1 -- from `show` too, so the check is scriptable without a write path.

    Applying edits the target *tree*, never a live run: a job runs the prompts
    baked into its image, so the diff is picked up by the next `start`, which
    builds a new image because the content hash moved.

    Two more refusals, both from requirement P part 2 (task 029), both reported
    by `show` and only refused for `apply`, because `show` writes nothing:
    a tree a run is executing under right now is never written
    (`SUGGESTIONS_MIDFLIGHT_REFUSED`), and two runs whose diffs both apply to
    the same file are refused with both named rather than merged into a version
    neither proposed (`SUGGESTIONS_CONFLICT_REFUSED`, overridable by an explicit
    `--ignore-conflicts`).

    `--only PATH` (repeatable, requirement P part 3, task 030) takes a subset:
    the named files are selected out of the parsed diff *before* the plan is
    built, so everything downstream -- the plan, both guards, the writer's
    all-or-nothing rule -- sees only what was selected, and the files left out
    are listed under `SUGGESTIONS_ONLY_HEADER`. A name that matches no path in
    the diff is a usage error (exit 2), never a quiet apply of the rest.
    """
    _require_run(args.run_id)
    entry = _suggestions_diff(args.run_id)
    root = _suggestions_target(args)
    try:
        text = read_run_text(run_root(args.run_id),
                             f"artifacts/{artifact_relpath('suggestions')}")
    except OSError as e:
        die(1, f"run {args.run_id}: cannot read its diff: {e.strerror}")
    try:
        patches = patch.parse_patch(text)
    except patch.PatchError as e:
        die(1, f"unreadable diff: {e}")
    only = list(getattr(args, "only", None) or [])
    selected, unknown = patch.select_patches(patches, only)
    if unknown:
        # Usage error, before anything is shown or planned: the operator asked
        # for something this diff does not contain, and the answer is the list
        # of what it does contain -- not a plan of whatever else was named.
        die(2, f"{SUGGESTIONS_ONLY_UNKNOWN}: {', '.join(unknown)} "
               f"(this diff touches: "
               f"{', '.join(p.path for p in patches)}) "
               f"-- {SUGGESTIONS_ONLY_WORKFLOW}")
    chosen = {p.path for p in selected}
    left_out = [p for p in patches if p.path not in chosen]
    plan = patch.plan_patch(root, selected)
    before = image.hash_image_inputs(root)
    apply_it = args.action == "apply" and args.yes
    asking_to_write = args.action == "apply"
    midflight = _suggestions_midflight(root, before.hash)
    conflicts = _suggestions_conflicts(root, args.run_id, plan)

    lines = [f"run:       {args.run_id}",
             f"diff:      artifacts/{entry['path']} "
             f"({entry['bytes']} bytes)",
             f"target:    {root}",
             f"image:     {before.hash}"]
    if only:
        # Printed in the header block, not buried below the plan: a partial
        # apply has to announce itself as one wherever its output is read.
        lines.append(f"selected:  {len(selected)} of {len(patches)} files "
                     f"(--only)")
    lines += [SUGGESTIONS_DIFF_HEADER,
              text if text.endswith("\n") else text + "\n",
              SUGGESTIONS_PLAN_HEADER,
              *patch.format_plan(plan)]
    if left_out:
        lines += [SUGGESTIONS_ONLY_HEADER,
                  *(f"  skip  {p.path}  "
                    f"({patch.hunk_count_label(len(p.hunks))})"
                    for p in left_out)]
    # Both conditions are *shown* beside the plan whatever the action is: an
    # operator running `show` on a host that also hosts runs needs to know the
    # apply would be refused before typing it, and the refusal message below is
    # then the same information on stderr.
    if midflight:
        lines += [SUGGESTIONS_MIDFLIGHT_HEADER,
                  *(f"run {r['runId']} ({r['state']}): {reason}"
                    for r in midflight for reason in r["reasons"])]
    if conflicts:
        lines += [SUGGESTIONS_CONFLICT_HEADER,
                  *(f"run {c['runId']}: {c['diff']} also rewrites "
                    f"{', '.join(c['paths'])}" for c in conflicts)]
    body = "\n".join(lines)
    payload = {"runId": args.run_id, "diff": f"artifacts/{entry['path']}",
               "target": str(root), "paths": list(plan.paths),
               "applies": plan.ok,
               "failures": [str(f) for f in plan.failures],
               "imageHash": before.hash, "written": [], "applied": False,
               "only": only, "skipped": [p.path for p in left_out],
               "liveRuns": midflight, "conflicts": conflicts}

    if not plan.ok:
        # Shown in full first (the operator needs the diff to understand the
        # rejection), then refused on stderr with every failing hunk named.
        out(args, payload, body)
        die(1, SUGGESTIONS_REFUSED + ": "
               + "; ".join(str(f) for f in plan.failures))
    if asking_to_write and midflight:
        # Shown first, like every other outcome, then refused: exit 1 (a
        # refusal), not 2 (a usage error) -- the command was well formed and the
        # answer is "not while that run is running".
        out(args, payload, body)
        die(1, f"{SUGGESTIONS_MIDFLIGHT_REFUSED}: "
               + "; ".join(f"run {r['runId']}: " + " and ".join(r["reasons"])
                           for r in midflight)
               + f" -- {SUGGESTIONS_MIDFLIGHT_WORKFLOW}")
    if asking_to_write and conflicts and not args.ignore_conflicts:
        out(args, payload, body)
        die(1, f"{SUGGESTIONS_CONFLICT_REFUSED}: "
               + "; ".join(f"run {c['runId']}'s {c['diff']} also rewrites "
                           f"{', '.join(c['paths'])}" for c in conflicts)
               + f" -- {SUGGESTIONS_CONFLICT_WORKFLOW}")
    if not apply_it:
        asked = args.action == "apply"
        if asked:
            payload["reason"] = SUGGESTIONS_NEEDS_YES
        out(args, payload,
            body + (f"\n{SUGGESTIONS_NEEDS_YES}" if asked else ""))
        if asked:
            # An `apply` that wrote nothing is not a success: the operator
            # asked for a write and did not get one. Exit 2 (usage), after
            # having shown exactly what the `--yes` would have done.
            sys.exit(2)
        return
    # Shown first, written second: this ORDER is the verb's safety property,
    # not a layout choice, so the diff and the plan go out (and are flushed)
    # before the writer is called. `--json` is a single document by
    # construction, so its plan necessarily lands after the write -- the way to
    # inspect a plan beforehand there is `show` / `apply` without `--yes`.
    if not args.json:
        print(body, flush=True)
    written = patch.apply_plan(plan)
    after = image.hash_image_inputs(root)
    payload.update(written=list(written), applied=True,
                   imageHash=after.hash, imageHashBefore=before.hash)
    if args.json:
        print(json.dumps(payload, indent=2))
        return
    print("\n".join([SUGGESTIONS_WROTE_HEADER,
                     *(f"wrote   {p}" for p in written),
                     f"image:     {before.hash} -> {after.hash}  "
                     "(the next `start` builds and runs it)"]))


def _bind_is_loopback(bind: str) -> bool:
    """PRD requirement H: `127.0.0.1`/`::1`/anything in `127.0.0.0/8`, plus
    the conventional `localhost` spelling, are loopback; anything else
    (including a hostname we cannot resolve to a loopback address without a
    DNS round trip we are not willing to make here) is treated as
    non-loopback -- the conservative direction, since the whole point of
    this guard is to never silently publish a mutating route."""
    if bind == "localhost":
        return True
    try:
        return ipaddress.ip_address(bind).is_loopback
    except ValueError:
        return False


# PRD requirement H: the hub's own mutating routes (task 002), named here
# once so the startup line and the refusal message can never drift apart.
# `POST /rule` joins this tuple at task 013 (see docs/cli.md).
# `POST /unpause` joins it at task 006 (see docs/cli.md) -- the hub's
# `/resume` proxy, the SAME engine route `ralphctl unpause` calls.
# `POST /tasks/<task>/undefer` joins it at #292 -- the SAME engine route
# `ralphctl undefer` calls.
_HUB_MUTATING_ROUTES = (
    "DELETE /api/runs/<id> (delete a run)",
    "POST /api/runs/<id>/steer (steer a run)",
    "POST /api/runs/<id>/retry (retry a degraded run now)",
    "POST /api/runs/<id>/rule (record an operator ruling)",
    "POST /api/runs/<id>/answer (answer a run awaiting input)",
    "POST /api/runs/<id>/unpause (unpause a run)",
    "POST /api/runs/<id>/tasks/<task>/undefer (release a deferred task now)",
)

_HUB_NON_LOOPBACK_BIND_FLAG = "--allow-non-loopback-bind"


def cmd_ui(args):
    """Local hub HTTP server (PRD reqs 21-22): JSON endpoints reading the
    registry's run dirs and proxying live container APIs, plus (once task
    034 populates it) the static bundle. Runs in the foreground until
    interrupted -- same shape as any other long-lived dev server.

    PRD requirement H: the hub has no authentication of its own (operator
    ruling 4 -- no hub-level auth, no new secret), so a non-loopback
    `--bind` silently publishes its mutating routes to the network. Refuse
    that unless the operator explicitly opts in with
    `--allow-non-loopback-bind`, and on every successful start (loopback or
    opted-in non-loopback) name those routes and the no-auth fact in the
    startup line, so the operator sees exactly what a given bind exposes.
    """
    if not _bind_is_loopback(args.bind) and not args.allow_non_loopback_bind:
        die(2, f"refusing to bind {args.bind}: this is not loopback, and the "
                f"hub has no authentication of its own -- it would publish "
                f"{', '.join(_HUB_MUTATING_ROUTES)} to whoever can reach "
                f"{args.bind}. Pass {_HUB_NON_LOOPBACK_BIND_FLAG} to bind it "
                f"anyway.")
    # PRD v0.44 D: the hub acts for its callers, not for whoever started it
    os.environ.pop(PRINCIPAL_ENV, None)
    reg = registry()
    port = args.port or free_port()
    server = ui_server.make_server(reg, args.bind, port)
    print(f"ralphctl: serving hub at http://{args.bind}:{port} "
          f"(registry: {reg}) -- mutating routes published: "
          f"{', '.join(_HUB_MUTATING_ROUTES)} -- the hub has no "
          f"authentication of its own", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


# Keys `ralphctl config get/set` (task 038, PRD req 25) knows about, and any
# extra validation applied on `set`. Mirrors the registry-wide defaults
# `_apply_template()` layers between a template and the hardcoded fallback
# (see `_REGISTRY_CONFIG_FIELD_KEYS` above) plus `default_llm_profile`,
# which doctor already reads independently.
_CONFIG_KEYS = {"image": None, "on_complete": ("idle", "exit"),
                "input_timeout_min": None,
                "base_image": None, "dockerfile": None,
                "default_llm_profile": None, "network": None,
                "auto_resume": ("true", "false"),
                "price_strategy": PRICE_STRATEGIES,
                # Task 043 (#52): `model`/`thinking` are free-form
                # provider/pi strings, like `image`. Task 006 (#60 pillar 4
                # cleanup) retired the other two of the original four keys
                # (`fast_model`, `model_strategy`) -- see
                # `_RETIRED_CONFIG_KEYS` below, checked first so both name
                # the replacement instead of the generic unknown-key message.
                "model": None, "thinking": None}
# keys stored as real booleans in `<registry>/config.yaml` (task 026)
_CONFIG_BOOL_KEYS = {"auto_resume"}

_RETIRED_CONFIG_KEYS = {
    "model_strategy": (
        "model_strategy is removed (task 006): per-hat models are now a "
        "job.yaml models: (or model_overrides:) table naming any of "
        "planning, worker, verify, review, reflect, router -- set that key "
        "directly in job.yaml or a --template's job.yaml."),
    "fast_model": (
        "fast_model is removed (task 006): per-hat models are now a "
        "job.yaml models: (or model_overrides:) table naming any of "
        "planning, worker, verify, review, reflect, router -- set that key "
        "directly in job.yaml or a --template's job.yaml."),
}


def cmd_config(args):
    """Registry-wide defaults at `<registry>/config.yaml` (PRD req 25):
    `image`, `base_image`, `dockerfile` (the three image supply points, ranked
    as one unit by `_resolve_image_supply`), `on_complete`,
    `default_llm_profile`, `network`, `auto_resume`, `price_strategy`,
    `model`, `thinking`. `start`
    layers these in between a `--template`'s value and the hardcoded fallback
    (see `_apply_template`); `doctor` reads `default_llm_profile` directly."""
    if args.key in _RETIRED_CONFIG_KEYS:
        die(2, _RETIRED_CONFIG_KEYS[args.key])
    if args.key not in _CONFIG_KEYS:
        die(2, f"unknown config key: {args.key} (expected one of "
                f"{', '.join(sorted(_CONFIG_KEYS))})")
    reg = registry()
    if args.action == "get":
        cfg = _registry_config(reg)
        val = cfg.get(args.key)
        out(args, {"key": args.key, "value": val},
            f"{args.key}: {val}" if val is not None else f"{args.key}: (unset)")
        return
    choices = _CONFIG_KEYS[args.key]
    if choices is not None and args.value not in choices:
        die(2, f"{args.key} must be one of {', '.join(choices)}")
    reg.mkdir(parents=True, exist_ok=True)
    cfg = _registry_config(reg)
    value = _as_bool(args.value) if args.key in _CONFIG_BOOL_KEYS else args.value
    if args.key == "input_timeout_min":
        value = _input_timeout_value(value, "input_timeout_min")
    cfg[args.key] = value
    (reg / "config.yaml").write_text(
        yaml.safe_dump(cfg, default_flow_style=False, sort_keys=True))
    out(args, {"key": args.key, "value": value},
        f"{args.key}: {value}")


def _refused_entry(args, code: int, said: str) -> dict:
    """The per-run result of a run that step 1 refused: the exit code, `die`'s
    message (from the last line that `die` started) and the command to run."""
    lines = said.strip().splitlines()
    first = next((i for i in reversed(range(len(lines)))
                  if lines[i].startswith("ralphctl: ")
                  and not lines[i].startswith("ralphctl: warning:")), 0)
    message = "\n".join(lines[first:]).removeprefix("ralphctl: ")
    command = " ".join(filter(None, [
        "ralphctl resume", args.run_id,
        args.image and f"--image {shlex.quote(args.image)}",
        args.resume_options]))
    return {"runId": args.run_id, "exitCode": code, "command": command,
            "error": f"resume exited {code}: {message}"}


def _auto_resume_dangling(args, dangling: list[dict]) -> dict:
    """`doctor --fix`'s self-recovery sweep (task 027, issue #8, PRD req F):
    resume every dangling run (recorded non-terminal, container gone) that
    is opted in to `auto_resume`, leave the opted-out ones alone.

    Deliberately *not* a daemon: `doctor --fix` is meant to be run from
    cron/systemd (see docs/cli.md), which keeps ralphd's process model at
    "one container per job, nothing long-lived on the host" -- the sweep is
    idempotent, so running it every minute costs one registry scan plus one
    `docker inspect` per run.

    The actual restart goes through `cmd_resume`'s own two halves,
    `_check_resume` and `_resume_container` -- the very code path an
    operator-typed `ralphctl resume` takes -- so an auto-resumed container
    reproduces the run's original wiring (run-dir/config-dir/workspace
    mounts, recorded --llm + --env wiring, `ralphd.run` label) by
    construction and can never drift from it. Its `out()`/`die()` calls are
    contained here: stdout is swallowed (doctor prints its own report) and
    SystemExit from a failed `docker run` is turned into a per-run failure
    entry, so one broken run can't abort the sweep.

    PRD v0.44 H.3: step 1 of `resume` (`_check_resume`) runs for each opted-in
    run under its launch lock, before the guard is asked: a run it refuses is
    in `failed` with `exitCode` and `command`, and counts as no attempt. A run
    whose launch lock is held is `busy`, and is not waited for.

    Task 028 (#8) adds the crash-loop guard: every attempt is recorded in the
    run dir's `autoResume` record *before* the resume is issued (so a sweep
    that dies mid-resume still counts the attempt), consecutive attempts are
    spaced by `AUTO_RESUME_BACKOFF_S`, and after `maxAttempts` attempts with
    no progress the run is left alone with a readable give-up reason.

    Task 029 (#8) adds the two refusals that protect the operator: a run
    whose termination was *operator-initiated* (`abort`/`stop`, recorded in
    the run dir by `record_operator_termination`, or in the host's own
    `operator-stop.json`, PRD C) is never resurrected, and
    the dangling condition is re-checked immediately before each resume so a
    run that reached a terminal state (or whose container came back) between
    doctor's registry scan and this moment is left alone. Terminal runs never
    enter this function in the first place -- `_dangling_run_entry` only ever
    matches a non-terminal recorded state -- but the scan-to-resume window is
    real, and "resumed a job that had already succeeded" is unrecoverable.

    Task 015 (#46) narrows the marker's half of the first refusal to what it
    always meant: `is_operator_termination` (not "a marker exists"), so a
    *self-inflicted* termination -- a signal that reached the engine with no
    operator abort behind it, e.g. the agent killing its own supervisor -- is
    resumed like any other crashed container instead of being stranded
    forever. It is not a separate bucket: from here on it IS an ordinary
    zombie, and the crash-loop guard below is what stops it looping.

    Task 021 (#31) does not change a line here, and that is the point: this
    sweep acts on whatever `_dangling_run_entry` matches, so widening that
    condition to the exited-but-present container made an engine that died
    inside its container auto-resume-eligible for free. `cmd_resume` already
    removes an exited container occupying the name before it starts a fresh
    one, so the resume path needed nothing either.

    Returns `{resumed: [...], skipped: [...], failed: [{runId, error}],
    waiting: [{runId, attempts, nextAttemptAt}],
    gaveUp: [{runId, attempts, reason}],
    operatorTerminated: [{runId, action, at, reason}],
    recovered: [...], busy: [...]}` (`busy` only when a run was) --
    `skipped` means "not eligible to auto-resume right now": opted out of `auto_resume` (task 026), same as always, or (task 018,
    v0.24 requirement F.2) currently held `timed_out` -- both read the same
    single `_read_auto_resume_setting` bool, so both land here rather than
    forcing a bucket per reason; the guard's two refusals and task 029's two
    stay their own buckets since a cron consumer still needs "not now" vs
    "never again" vs "never asked" vs "deliberately killed" told apart.
    """
    resumed: list[str] = []
    skipped: list[str] = []
    failed: list[dict] = []
    waiting: list[dict] = []
    gave_up: list[dict] = []
    operator_terminated: list[dict] = []
    recovered: list[str] = []
    busy: list[str] = []
    for entry in dangling:
        run_id = entry["runId"]
        # PRD C: the job's marker or the host's own record, either one
        term = read_operator_termination(run_root(run_id))
        if not is_operator_termination(term):
            term = read_operator_stop(control_creds_dir(run_id), run_id)
        if term is not None:
            operator_terminated.append(
                {"runId": run_id, "action": term.get("action"),
                 "at": term.get("at"), "reason": term.get("reason") or ""})
            continue
        if not _read_auto_resume_setting(run_id):
            skipped.append(run_id)
            continue
        cdir = config_root(run_id)
        had_config = cdir.is_dir()
        try:
            lock = take_launch_lock(cdir, wait=False)
        except LaunchLockHeld:
            busy.append(run_id)
            continue
        except OSError as e:
            failed.append({"runId": run_id, "error": str(e)})
            continue
        with lock as launch_lock, _launches(run_id) as launches:
            # finished since the scan: nothing to check, and nothing to ask docker
            status = read_run_json(run_root(run_id), "status.json", {}) or {}
            if status.get("state") not in _NONTERMINAL_STATUS_STATES:
                recovered.append(run_id)
                continue
            rargs = argparse.Namespace(
                run_id=run_id, iterations=None, approaches=None, timeout=None,
                iteration_timeout=None, image=args.image, port=None,
                api_bind="127.0.0.1", network=None,
                # H.3: no launch choice is ever made for the operator
                workspace=None, no_workspace=False, default_image=False,
                resume_options="",
                # Issue #297: None = replay the docker access the run recorded
                # (never grant one it did not have, never silently drop one).
                allow_docker=None,
                llm_header=None, detach=True, json=False)
            # what resume says is captured, so that a refusal's reason can be
            # reported, and then shown to the operator (the ROOT-EQUIVALENT
            # warning above all)
            errbuf = io.StringIO()
            # H.3: step 1 comes before the crash-loop guard. What it refuses is
            # no attempt, and the guard's bookkeeping is left as it is.
            try:
                with contextlib.redirect_stderr(errbuf):
                    plan = _check_resume(rargs, launches, launch_lock.held,
                                         had_config)
            except SystemExit as e:
                sys.stderr.write(errbuf.getvalue())
                failed.append(_refused_entry(rargs, e.code, errbuf.getvalue()))
                continue
            except (OSError, ValueError) as e:
                failed.append({"runId": run_id, "error": str(e)})
                continue

            verdict, state = _auto_resume_decision(run_id)
            if verdict == "gave-up":
                if not state["gaveUp"] or not state["reason"]:
                    state = {**state, "gaveUp": True,
                             "reason": _auto_resume_give_up_reason(state)}
                    _write_auto_resume_state(run_id, state)
                gave_up.append({"runId": run_id, "attempts": state["attempts"],
                                "reason": state["reason"]})
                continue
            if verdict == "waiting":
                waiting.append({
                    "runId": run_id, "attempts": state["attempts"],
                    "nextAttemptAt": _auto_resume_next_attempt_at(state)})
                continue
            if _dangling_run_entry(run_id, adopt=True) is None:
                # no longer a zombie: it finished on its own, or a container is
                # running for it again. THE condition, re-asked -- never a
                # second implementation of it.
                recovered.append(run_id)
                continue
            status = read_run_json(run_root(run_id), "status.json", {}) or {}
            used = status.get("iterationsUsed")
            state = {**state, "attempts": state["attempts"] + 1,
                     "lastAt": utcnow(),
                     "iterationsUsed": used if isinstance(used, int) else None,
                     "gaveUp": False, "reason": None}
            _write_auto_resume_state(run_id, state)
            try:
                try:
                    with contextlib.redirect_stdout(io.StringIO()), \
                            contextlib.redirect_stderr(errbuf):
                        _resume_container(rargs, launches, plan)
                finally:
                    sys.stderr.write(errbuf.getvalue())
            except SystemExit as e:
                if e.code:
                    lines = [ln.strip() for ln in errbuf.getvalue().splitlines()
                             if ln.strip()]
                    failed.append({
                        "runId": run_id,
                        "error": f"resume exited {e.code}"
                                 + (f": {lines[-1]}" if lines else "")})
                    continue
            except (OSError, ValueError) as e:
                failed.append({"runId": run_id, "error": str(e)})
                continue
            resumed.append(run_id)
    return {"resumed": resumed, "skipped": skipped, "failed": failed,
            "waiting": waiting, "gaveUp": gave_up,
            "operatorTerminated": operator_terminated,
            "recovered": recovered,
            **({"busy": busy} if busy else {})}


# Where the reference `doctor` reports on came from -- the same ranking `start`
# uses to *select* an image (task 035's levels), said in words an operator can
# match to their own configuration. `doctor` cannot know a per-job
# `--dockerfile`/`base_image`, so it never claims to: it reports the host-wide
# answer and says which level produced it.
IMAGE_IN_USE_FLAG = "the --image flag"
IMAGE_IN_USE_ENV = "RALPHD_IMAGE"
IMAGE_IN_USE_REGISTRY = "the registry's config.yaml (image:)"
IMAGE_IN_USE_SOURCE = "this source tree's image inputs"
IMAGE_IN_USE_DERIVED = "the registry's config.yaml ({key}:)"
IMAGE_IN_USE_FALLBACK = "the built-in fallback"
# The registry configures a *base*, so the job image is a derived tag that only
# exists once it has been derived: doctor names the base rather than inventing
# a tag, and reports the default tag it can still speak for.
IMAGE_DERIVED_SUPPLY_NOTE = (
    "the job image is derived from {base} ({where}), so which tag runs is only "
    "settled when `ralphctl start` derives it; this source tree's own default "
    "job image is {expected}")
IMAGE_STALE_RUNS_HEADING = (
    "runs recorded non-terminal whose own job image is not this source tree's:")

# Task 011 (PRD requirement B.3, #197): the doctor-report heading for
# `_run_notifier_configuration`'s list, mirroring `IMAGE_STALE_RUNS_HEADING`
# right above.
NOTIFIER_UNCONFIGURED_RUNS_HEADING = (
    "runs recorded non-terminal with no notifier URL configured (`notify` "
    "calls are no-ops -- `ralphctl start --notifier-url`, the job.yaml "
    "`notifier_url` key, or RALPHD_NOTIFIER_URL):")


def _doctor_image_reference(args, reg_cfg: dict) -> tuple[str | None, str, str | None]:
    """`(reference, where it came from, base it is derived from)` for `doctor`.

    Ranked exactly like `start`'s image *selection*: an explicit `--image`,
    then the ambient `RALPHD_IMAGE`, then the registry's `image:` pin, then --
    when nothing pins anything -- the content-hashed default this source tree
    builds, and finally the legacy fallback for an install with no source tree.

    A registry that supplies `base_image:`/`dockerfile:` instead of `image:`
    yields `(None, where, base)`: the job image is a *derived* tag, and naming
    one here would mean deriving it (a second resolver, and a build). Absence
    is an answer -- the caller reports the base instead of guessing a tag.
    """
    pinned = getattr(args, "image", None)
    if pinned:
        return pinned, IMAGE_IN_USE_FLAG, None
    if IMAGE_ENV:
        return IMAGE_ENV, IMAGE_IN_USE_ENV, None
    for key in ("image", "base_image", "dockerfile"):
        val = reg_cfg.get(key)
        if isinstance(val, str) and val.strip():
            if key == "image":
                return val.strip(), IMAGE_IN_USE_REGISTRY, None
            return (None, IMAGE_IN_USE_DERIVED.format(key=key), val.strip())
    _, source_hash = current_source_hash()
    if source_hash:
        return image.image_tag(source_hash), IMAGE_IN_USE_SOURCE, None
    return DEFAULT_IMAGE, IMAGE_IN_USE_FALLBACK, None


def _version_tuple(v: str) -> tuple[int, ...] | None:
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)", (v or "").strip())
    return tuple(int(x) for x in m.groups()) if m else None


def _probe_claude_code_runtime(ref: str) -> dict | None:
    """Ask the job image for its Claude Code runtime: the wrapper's
    `--probe-version`, run with the image's own `python` (the system
    interpreter in the base image, the venv's in a derived one).

    Returns `{"sdk", "cli", "ok", "error"}`, or `None` when nothing can be
    said: docker is down, the image is absent, or the answer is not the
    wrapper's JSON. An image whose interpreter cannot import the SDK or the
    wrapper is an answer, not an absence: `{"error": ...}` with no version.
    """
    try:
        res = sh([DOCKER, "run", "--rm", "--entrypoint", "python", ref,
                  "-m", "ralphd.harness.claude_code", "--probe-version"],
                 timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    out_lines = (res.stdout or "").strip().splitlines()
    if res.returncode == 0 and out_lines:
        try:
            doc = json.loads(out_lines[-1])
        except ValueError:
            return None
        if isinstance(doc, dict) and "cli" in doc:
            return doc
        return None
    err = (res.stderr or "")
    if res.returncode == 1 and re.search(
            r"(ModuleNotFoundError|ImportError|No module named)", err):
        last = err.strip().splitlines()[-1] if err.strip() else "import failed"
        return {"sdk": None, "cli": None, "ok": False, "error": last[:300]}
    return None


def _doctor_claude_code_runtime(ref: str | None, docker_ok: bool,
                                why_not: str | None = None
                                ) -> tuple[bool | None, str]:
    """`(verdict, report line)` for doctor's `claude_code_runtime` check.
    `verdict is None` is report-only (not probed); otherwise it feeds
    `checks`."""
    if ref is None:
        return None, f"! claude_code_runtime: not probed ({why_not or 'no single image tag'})"
    if not docker_ok:
        return None, "! claude_code_runtime: not probed (docker is not reachable)"
    probe = _probe_claude_code_runtime(ref)
    if probe is None:
        return None, f"! claude_code_runtime: not probed (no usable answer from {ref})"
    if probe.get("error") or not probe.get("cli"):
        return False, ("claude_code_runtime: the claude_agent_sdk wrapper does not "
                       f"run in {ref}: {probe.get('error') or 'no CLI version reported'}")
    have, need = _version_tuple(probe["cli"]), _version_tuple(CLAUDE_CODE_MIN_VERSION)
    if have is None or have < need:
        return False, (f"claude_code_runtime: Claude Code {probe['cli']} in {ref} is "
                       f"older than the minimum {CLAUDE_CODE_MIN_VERSION}")
    return True, ""


def _probe_codex_runtime(ref: str) -> dict | None:
    """Ask the job image for its Codex runtime: the wrapper's
    `--probe-version`, run with the image's own `python`.

    Returns `{"cli", "cliPath", "ok", "error"?}`, or `None` when nothing can
    be said (docker down, image absent, the answer is not the wrapper's
    JSON). An image whose interpreter cannot import the wrapper is an
    answer: `{"error": ...}` with no version.
    """
    try:
        res = sh([DOCKER, "run", "--rm", "--entrypoint", "python", ref,
                  "-m", "ralphd.harness.codex", "--probe-version"],
                 timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    out_lines = (res.stdout or "").strip().splitlines()
    if res.returncode == 0 and out_lines:
        try:
            doc = json.loads(out_lines[-1])
        except ValueError:
            return None
        if isinstance(doc, dict) and "cli" in doc:
            return doc
        return None
    err = (res.stderr or "")
    if res.returncode == 1 and re.search(
            r"(ModuleNotFoundError|ImportError|No module named)", err):
        last = err.strip().splitlines()[-1] if err.strip() else "import failed"
        return {"cli": None, "ok": False, "error": last[:300]}
    return None


def _harness_tables_name_codex(doc: object) -> bool:
    """Whether a parsed job.yaml / template job.yaml / registry config
    names `codex` as a hat's harness (its `harnesses:` table or a bare
    `harness:`)."""
    if not isinstance(doc, dict):
        return False
    table = doc.get("harnesses")
    if isinstance(table, dict) and "codex" in table.values():
        return True
    return doc.get("harness") == "codex"


def _registry_uses_codex(reg: Path, reg_cfg: dict) -> bool:
    """Whether any job the registry knows about runs a hat on `codex`: a
    non-terminal run's job.yaml, a template's job.yaml, the registry config's
    own `harnesses:`, or the default LLM profile's `harness:`."""
    def load(path: Path) -> object:
        try:
            return yaml.safe_load(path.read_text())
        except (OSError, yaml.YAMLError):
            return None
    if _harness_tables_name_codex(reg_cfg):
        return True
    default_profile = reg_cfg.get("default_llm_profile")
    if isinstance(default_profile, str) and default_profile not in ("host", "none"):
        if _harness_tables_name_codex(
                load(reg / "llm-profiles" / f"{default_profile}.yaml")):
            return True
    templates = reg / "templates"
    if templates.is_dir():
        for d in sorted(templates.iterdir()):
            if _harness_tables_name_codex(load(d / "job.yaml")):
                return True
    runs = reg / "runs"
    if runs.is_dir():
        for d in sorted(runs.iterdir()):
            status = read_run_json(d, "status.json", {})
            if not isinstance(status, dict) or status.get("state") not in LOADABLE_NONTERMINAL_STATES:
                continue
            if _harness_tables_name_codex(load(config_root(d.name) / "job.yaml")):
                return True
    return False


def _doctor_codex_runtime(ref: str | None, docker_ok: bool, in_use: bool,
                          why_not: str | None = None
                          ) -> tuple[bool | None, str]:
    """`(verdict, report line)` for doctor's `codex_runtime` check.
    `verdict is None` is report-only (not probed, or a Codex that is missing
    or too old in an image no registry job needs it from); otherwise it
    feeds `checks`. A runtime that meets `CODEX_MIN_VERSION` always passes."""
    if ref is None:
        return None, f"! codex_runtime: not probed ({why_not or 'no single image tag'})"
    if not docker_ok:
        return None, "! codex_runtime: not probed (docker is not reachable)"
    probe = _probe_codex_runtime(ref)
    if probe is None:
        return None, f"! codex_runtime: not probed (no usable answer from {ref})"
    if probe.get("error") or not probe.get("cli"):
        problem = (f"the codex wrapper does not run in {ref}: "
                   f"{probe.get('error') or 'no CLI version reported'}")
    elif compare_versions(probe["cli"], CODEX_MIN_VERSION) in (-1, None):
        problem = (f"Codex {probe['cli']} in {ref} is older than the "
                   f"minimum {CODEX_MIN_VERSION}")
    else:
        return True, ""
    if in_use:
        return False, f"codex_runtime: {problem}"
    return None, (f"! codex_runtime: {problem} (advisory: no registry job "
                  "runs a hat on codex)")


def _doctor_image_staleness(args, reg_cfg: dict,
                            source_hash: str | None) -> tuple[dict, bool]:
    """`doctor`'s job-image verdict, and whether the check passes (task 037).

    The check passes when the job image is **available**: present on this
    daemon, or something ralphd can produce from this source tree. That is a
    deliberate change from the pre-v0.6 "present" check, which failed a fresh
    checkout for an image `start` would have built anyway -- and, in the other
    direction, passed for a pinned reference that is years older than the
    source. Staleness is reported separately and is *report-only*: running an
    old engine on purpose is a supported thing to do (`--image`), being unable
    to tell is not.
    """
    ref, where, base = _doctor_image_reference(args, reg_cfg)
    expected = image.image_tag(source_hash) if source_hash else None
    if ref is None:
        # a derived supply: no single tag to inspect, so nothing is claimed
        # about presence -- ralphd can produce it iff there is source to layer.
        verdict = image_staleness(None, source_hash=source_hash)
        verdict["note"] = IMAGE_DERIVED_SUPPLY_NOTE.format(
            base=base, where=where,
            expected=expected or IMAGE_NO_SOURCE_EXPECTED)
        verdict["imageBase"] = base
        verdict["where"] = where
        return verdict, source_hash is not None
    present = image_exists(ref)
    verdict = image_staleness(ref, source_hash=source_hash, present=present)
    verdict["imageBase"] = None
    verdict["where"] = where
    return verdict, bool(present or (expected and ref == expected))


def _run_image_staleness(source_hash: str | None) -> list[dict]:
    """The job-image verdict for every run recorded non-terminal (task 037).

    The literal reading of "the tag in use": a live run's image is the one its
    own `host.json` records (task 036), not whatever the host would resolve
    today -- and it is the case fact 1 of the PRD is about, a run executing an
    engine that predates the fix it is watching for.

    Hash comparison only: no `docker image inspect` per run, so this costs one
    file read each and never claims an image is gone. Terminal runs are left
    out -- an image that was current while the run happened is not "stale"
    afterwards, and the run is over either way.
    """
    runs_dir = registry() / "runs"
    if not runs_dir.is_dir():
        return []
    entries = []
    for d in sorted(runs_dir.iterdir()):
        status = read_run_json(d, "status.json", {})
        if not isinstance(status, dict) or status.get("state") not in LOADABLE_NONTERMINAL_STATES:
            continue
        rec = image_record(d)
        entries.append({"runId": d.name,
                        **image_staleness(rec["image"], source_hash=source_hash,
                                          rec=rec)})
    return entries


NOTIFIER_URL_ENV_NAME = "RALPHD_NOTIFIER_URL"


def _run_notifier_url_configured(run_id: str) -> bool:
    """Whether ONE run's own engine process has a notifier URL to send to
    (task 011, PRD requirement B.3).

    Read from that run's own persisted start-time state, never from the
    shell `doctor` happens to run in. The engine resolves its URL from
    `RALPHD_NOTIFIER_URL` in ITS OWN process -- which, for a job
    container, comes only from the `name=value` pairs `start` resolved and
    recorded in `env-wiring.json` (`_read_extra_env_wiring`, replayed
    verbatim as `-e` args on `resume`) -- else from its `job.yaml`'s own
    `notifier_url:` key (`--notifier-url`, or a `--template`'s key; task
    010). So `JobConfig.load()` is exactly the wrong reader here: it
    layers the CALLING process's ambient `RALPHD_NOTIFIER_URL` over the
    file, which would call a bare run configured merely because the
    operator's own shell exports the variable, and would call a run whose
    recorded wiring carries the variable unconfigured. Hence the raw read
    of the `job.yaml` key, and the explicit read of the run's own wiring.
    """
    cdir = config_root(run_id)
    for entry in _read_extra_env_wiring(cdir):
        name, sep, value = str(entry).partition("=")
        if sep and name.strip() == NOTIFIER_URL_ENV_NAME and value.strip():
            return True
    cfg_path = cdir / "job.yaml"
    if not cfg_path.is_file():
        return False
    try:
        raw = yaml.safe_load(cfg_path.read_text()) or {}
    except (OSError, yaml.YAMLError):
        return False
    val = raw.get("notifier_url") if isinstance(raw, dict) else None
    return isinstance(val, str) and bool(val.strip())


def _run_notifier_configuration() -> list[str]:
    """Which runs recorded non-terminal have no `notifier_url` configured
    (task 011, PRD requirement B.3): every one whose own persisted state
    leaves its engine with no URL (`_run_notifier_url_configured` above)
    is a run whose `notify` hat tool calls are guaranteed no-ops -- the
    same condition `LoopSupervisor` warns about once, at startup, into
    that run's own `events.jsonl` (`NOTIFIER_UNCONFIGURED_EVENT`); this
    mirrors it here so an operator sees it without opening any one run's
    own log. Report-only, like `runImageStaleness` beside it: an operator
    who never wanted notifications is not broken.
    """
    runs_dir = registry() / "runs"
    if not runs_dir.is_dir():
        return []
    unconfigured = []
    for d in sorted(runs_dir.iterdir()):
        status = read_run_json(d, "status.json", {})
        if not isinstance(status, dict) or status.get("state") not in LOADABLE_NONTERMINAL_STATES:
            continue
        if not _run_notifier_url_configured(d.name):
            unconfigured.append(d.name)
    return unconfigured


def cmd_doctor(args):
    checks = {}
    # Task 005 (A.3): report-only, before the ordinary checks -- absent
    # entirely when --prd is omitted or unreadable (the criterion only
    # covers "a --prd file it can read"); resolved against the current
    # directory, mirroring `start`'s own workspace-root resolution above.
    if getattr(args, "prd", None):
        try:
            prd_text = Path(args.prd).read_text()
        except OSError:
            prd_text = None
        if prd_text is not None:
            _print_rubric_status(prd_text, Path.cwd())
    checks["docker"] = sh([DOCKER, "version", "--format", "{{.Server.Version}}"]) \
        .returncode == 0
    reg = registry()
    reg.mkdir(parents=True, exist_ok=True)
    reg_cfg = _registry_config(reg)
    # Requirement H4: source hash vs the tag in use, not mere existence.
    inputs = image.find_inputs()
    src_root, source_hash = current_source_hash()
    image_verdict, image_ok = _doctor_image_staleness(args, reg_cfg, source_hash)
    checks["image"] = image_ok
    cc_ref, _cc_where, cc_base = _doctor_image_reference(args, reg_cfg)
    cc_verdict, cc_line = _doctor_claude_code_runtime(
        cc_ref, checks["docker"],
        f"derived from {cc_base}" if cc_base else None)
    if cc_verdict is not None:
        checks["claude_code_runtime"] = cc_verdict
    cx_verdict, cx_line = _doctor_codex_runtime(
        cc_ref, checks["docker"], _registry_uses_codex(reg, reg_cfg),
        f"derived from {cc_base}" if cc_base else None)
    if cx_verdict is not None:
        checks["codex_runtime"] = cx_verdict
    run_images = _run_image_staleness(source_hash)
    stale_runs = [e for e in run_images
                  if e["staleness"] == IMAGE_STALENESS_STALE]
    # Task 011 (PRD requirement B.3, #197): report-only, same rule as
    # stale_runs just above -- an operator who never wanted notifications
    # configured is not broken.
    unconfigured_notifier_runs = _run_notifier_configuration()
    checks["registry"] = os.access(reg, os.W_OK)
    checks["pi_host_config"] = (Path.home() / ".pi" / "agent" / "settings.json").exists()
    # Task 023, requirement R: report-only, like image staleness -- an
    # operator who never installed the skill is not broken, so this never
    # feeds `checks`/`ok`.
    operator_skill = _operator_skill_status(Path.home())

    default_profile_name = reg_cfg.get("default_llm_profile", "host")
    default_llm_profile_error = None
    if default_profile_name in ("host", "none"):
        checks["default_llm_profile"] = True
    else:
        try:
            llm_profiles.resolve_profile(default_profile_name, reg, redact=True)
            checks["default_llm_profile"] = True
        except llm_profiles.ProfileError as e:
            checks["default_llm_profile"] = False
            default_llm_profile_error = str(e)

    registry_issues = _registry_schema_issues(reg)
    checks["registry_schema"] = not registry_issues
    # #314: report-only, like strays -- a stray file in a creds directory is
    # news, not a broken install.
    creds_skipped = _doctor_creds_skipped(reg)

    strays, kept_strays = _stray_sibling_containers()
    # --fix replaces containers, so it may look for a run without a record (F.2)
    dangling = _dangling_registry_entries(adopt=getattr(args, "fix", False))
    unknown_prefixes = _unknown_prefix_runs(reg)
    image_verdict["sourceRoot"] = str(src_root) if src_root else None
    # Task 038: *where* those inputs came from -- a checkout, this install's own
    # package data (a wheel/pipx install), or nowhere. Reported as a field, and
    # as a line below for the packaged case, so the packaging fallback is
    # observable rather than a silent difference in what gets built.
    image_verdict["inputs"] = inputs.kind
    # host-network jobs share the host's network namespace, so docker's
    # normal port-publish isolation (`-p host:container`) doesn't apply --
    # the API binds `--api-bind` directly on the host. Report-only, never
    # affects the verdict (mirrors strays/dangling below).
    configured_network = reg_cfg.get("network")
    host_network_note = None
    if configured_network == "host":
        host_network_note = (
            "registry default network is 'host': jobs share the host "
            "network namespace, so the API binds --api-bind directly on "
            "the host with no docker port-publish isolation"
        )
    auto_resume = None
    if getattr(args, "fix", False):
        auto_resume = _auto_resume_dangling(args, dangling)
    # strays/dangling registry entries are report-only, never affect the verdict
    ok = all(checks.values())
    report = "\n".join(f"{'✓' if v else '✗'} {k}" for k, v in checks.items())
    if cc_line:
        report += "\n" + cc_line
    if cx_line:
        report += "\n" + cx_line
    # The staleness line is report-only, so it is marked `!` exactly when it is
    # news the operator has to act on (a stale or unrunnable image) and left
    # unmarked when it is not (fresh, or honestly unknowable).
    stale_mark = image_verdict["staleness"] in (IMAGE_STALENESS_STALE,
                                                IMAGE_STALENESS_MISSING)
    report += (f"\n{'!' if stale_mark else ' '} job image "
               f"({image_verdict['staleness']}, from "
               f"{image_verdict['where']}): {image_verdict['note']}")
    if inputs.kind == image.INPUTS_PACKAGED:
        report += "\n  " + IMAGE_PACKAGED_INPUTS_NOTICE.format(
            where=inputs.packaged)
    # Task 023, requirement R: installed / missing / stale, driven by the
    # install stamp's recorded version -- marked `!` only for `stale`
    # (something to act on), same rule the job-image line above uses.
    skill_line = f"operator skill: {operator_skill['status']}"
    if operator_skill["status"] == OPERATOR_SKILL_STALE:
        skill_line += f" (built from {operator_skill['installedVersion']})"
    report += (f"\n{'!' if operator_skill['status'] == OPERATOR_SKILL_STALE else ' '} "
               f"{skill_line}")
    if stale_runs:
        report += f"\n! {IMAGE_STALE_RUNS_HEADING}"
        for e in stale_runs:
            report += f"\n    {e['runId']}  {e['note']}"
    if unconfigured_notifier_runs:
        report += f"\n! {NOTIFIER_UNCONFIGURED_RUNS_HEADING}"
        for run_id in unconfigured_notifier_runs:
            report += f"\n    {run_id}"
    if default_llm_profile_error:
        report += f"\n    default LLM profile ({default_profile_name!r}): {default_llm_profile_error}"
    if host_network_note:
        report += f"\n! {host_network_note}"
    if registry_issues:
        report += "\n! registry schema issues:"
        for issue in registry_issues:
            report += f"\n    {issue}"
    if creds_skipped:
        report += ("\n! creds files `--creds` would not copy (only `*.env`, "
                   "`*.vars`, recognized extras and `ssh/` are):")
        for c in creds_skipped:
            report += (f"\n    {c['source']}: "
                       f"{_creds_skipped_line(c['name'], c['directory'])}")
    if strays:
        prefix = label_prefix()
        key = siblings_mod.label_key("run", prefix)
        report += f"\n! stray {key} containers (no matching run dir):"
        for s in strays:
            report += f"\n    {s['id'][:12]}  {key}={s['runId']}"
        report += "\n  clean up with: docker rm -f <id>"
        if prefix != siblings_mod.DEFAULT_LABEL_PREFIX:
            report += f"\n  list them with: docker ps -a --filter label={key}"
    if kept_strays:  # information: no problem, and nothing to remove
        prefix = label_prefix()
        key = siblings_mod.label_key("run", prefix)
        report += (f"\n  {key} containers of removed runs that no reap removes "
                   f"(labelled {siblings_mod.label_key('reap', prefix)}=no):")
        for s in kept_strays:
            report += f"\n    {s['id'][:12]}  {key}={s['runId']}"
    if unknown_prefixes:
        report += "\n! runs whose label prefix is not known:"
        for u in unknown_prefixes:
            report += f"\n    {u['problem']}"
    if dangling:
        report += "\n! registry entries recorded running with no live container:"
        for d in dangling:
            report += (f"\n    {d['runId']}  container={d['container']} "
                       f"({d.get('liveness')})")
            if auto_resume is not None and d["runId"] in auto_resume["resumed"]:
                # already restarted by this very sweep -- printing the manual
                # remedy here would be stale advice
                report += (f"\n      {_dangling_phrase(d, 'why')}; "
                           f"auto-resumed (auto_resume enabled)")
            else:
                if auto_resume is not None:
                    if d["runId"] in auto_resume["skipped"]:
                        report += ("\n      not auto-resumed: auto_resume is "
                                   "off for this run")
                    # Task 029: the operator killed this one on purpose.
                    term = next((t for t in auto_resume["operatorTerminated"]
                                 if t["runId"] == d["runId"]), None)
                    if term:
                        report += (f"\n      not auto-resumed: terminated by "
                                   f"the operator (`{term['action']}` at "
                                   f"{term['at']}) -- auto-recovery never "
                                   f"restarts a deliberately stopped run")
                    if d["runId"] in auto_resume["recovered"]:
                        report += ("\n      not auto-resumed: no longer "
                                   "dangling as of this sweep (finished, or "
                                   "a container is running for it again)")
                    # Task 028: the crash-loop guard's two refusals, said out
                    # loud -- "nothing happened" must never be silent.
                    wait = next((w for w in auto_resume["waiting"]
                                 if w["runId"] == d["runId"]), None)
                    if wait:
                        report += (f"\n      not auto-resumed yet: crash-loop "
                                   f"backoff after {wait['attempts']} "
                                   f"attempt(s), next attempt "
                                   f"{_countdown_to(wait['nextAttemptAt'])}")
                    gave = next((g for g in auto_resume["gaveUp"]
                                 if g["runId"] == d["runId"]), None)
                    if gave:
                        report += f"\n      {gave['reason']}"
                    bad = next((f for f in auto_resume["failed"]
                                if f["runId"] == d["runId"]), None)
                    if bad and "command" in bad:
                        report += (f"\n      not auto-resumed, no attempt "
                                   f"counted: {bad['error']}\n      run: "
                                   f"{bad['command']}")
                    elif bad:
                        report += f"\n      auto-resume FAILED: {bad['error']}"
                    if d["runId"] in auto_resume.get("busy", ()):
                        report += ("\n      not auto-resumed: busy, another "
                                   "launch of the run holds its launch lock")
                # same remedy text `repair` prints for this run (task 025):
                # one story, never two commands pointing different ways.
                # #31: and the same per-liveness explanation of what happened
                # to the container, so doctor and repair cannot tell an
                # operator two different things about one run.
                report += (f"\n      {_dangling_phrase(d, 'why')}; "
                           f"{_dangling_remedy(d['runId'])}")
    if auto_resume is not None:
        refused = [f for f in auto_resume["failed"] if "command" in f]
        report += (f"\n! --fix: auto-resumed {len(auto_resume['resumed'])}, "
                   f"left {len(auto_resume['skipped'])} opted out, "
                   f"{len(auto_resume['operatorTerminated'])} operator-"
                   f"terminated, "
                   f"{len(auto_resume['waiting'])} in crash-loop backoff, "
                   f"{len(auto_resume['gaveUp'])} given up on, "
                   f"{len(auto_resume['failed']) - len(refused)} failed")
        if refused:
            report += f", {len(refused)} refused"
        if auto_resume.get("busy"):
            report += f", {len(auto_resume['busy'])} busy"
    # Task 020 (E.4): named unconditionally (registry-wide, not tied to any
    # one run) so an operator reading `doctor` alone still learns the
    # mount and its fallback -- `status` (per run) is where whether a
    # SPECIFIC run's key is actually THERE is answered
    # (`runSecretsMount.keyAvailable`).
    report += (
        f"\n  run-secrets: `start`/`resume` bind a mode-0700 host "
        f"directory `<config>/<run>/run-secrets/` at "
        f"`{petitions.DEFAULT_RUN_SECRETS_DIR}` for the petition-"
        f"adjudication MAC key (E.4); with no key persisted there, the "
        f"`events.jsonl` `petition_adjudications_recorded` MAC witness is "
        f"the documented fallback authentication check.")
    out(args, {"ok": ok, "checks": checks, "strayContainers": strays,
               **({"keptContainers": kept_strays} if kept_strays else {}),
               "imageStaleness": image_verdict, "runImageStaleness": run_images,
               "danglingRegistryEntries": dangling, "registryIssues": registry_issues,
               "credsSkipped": creds_skipped,
               "defaultLlmProfile": default_profile_name,
               "defaultLlmProfileError": default_llm_profile_error,
               "hostNetworkApiBindNote": host_network_note,
               "operatorSkill": operator_skill,
               "runSecretsMountTarget": str(petitions.DEFAULT_RUN_SECRETS_DIR),
               "unconfiguredNotifierRuns": unconfigured_notifier_runs,
               **({"unknownPrefixRuns": unknown_prefixes}
                  if unknown_prefixes else {}),
               "autoResume": auto_resume}, report)
    sys.exit(0 if ok else 1)


def _registry_config(reg: Path) -> dict:
    """Registry-wide defaults (`ralphctl config`, task 038) at
    `<registry>/config.yaml`. Missing/malformed -> {} (doctor's registry
    schema check reports malformed separately; this just degrades quietly
    since callers only ever read a single optional key with a fallback)."""
    p = reg / "config.yaml"
    if not p.is_file():
        return {}
    try:
        return yaml.safe_load(p.read_text()) or {}
    except yaml.YAMLError:
        return {}


def _registry_schema_issues(reg: Path) -> list[str]:
    """Malformed registry entries: llm-profile YAML that won't parse, a run's
    status.json that won't parse, or a run's recorded schemaVersion newer
    than this build knows (mirrors the engine's own refusal, task 027)."""
    issues = []
    pdir = llm_profiles.profiles_dir(reg)
    if pdir.is_dir():
        for p in sorted(pdir.glob("*.yaml")):
            try:
                yaml.safe_load(p.read_text())
            except yaml.YAMLError as e:
                issues.append(f"malformed llm profile {p.name}: {e}")
    runs_dir = reg / "runs"
    if runs_dir.is_dir():
        for d in sorted(runs_dir.iterdir()):
            try:
                doc = json.loads(read_run_text(d, "status.json"))
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError as e:
                issues.append(f"unreadable status.json for run {d.name}: {e.strerror}")
                continue
            except ValueError as e:
                issues.append(f"malformed status.json for run {d.name}: {e}")
                continue
            sv = doc.get("schemaVersion", 0)
            if sv > CURRENT_SCHEMA_VERSION:
                issues.append(f"run {d.name}: schemaVersion {sv} is newer than "
                              f"this build knows ({CURRENT_SCHEMA_VERSION})")
    return issues


def _stray_sibling_containers() -> tuple[list[dict], list[dict]]:
    """Containers labeled <prefix>.run=<id>, this installation's prefix, whose
    run id has no registry dir: those a reap would take, and those labelled
    <prefix>.reap=no. The one listing carries both labels, so no container is
    asked about by itself: it may be one of a run whose label prefix is not
    known (F.2)."""
    prefix = label_prefix()
    key = siblings_mod.label_key("run", prefix)
    reap = siblings_mod.label_key("reap", prefix)
    res = sh([DOCKER, "ps", "-a", "--filter", f"label={key}", "--format",
              f'{{{{.ID}}}}\t{{{{.Label "{key}"}}}}\t{{{{.Label "{reap}"}}}}'])
    strays: list[dict] = []
    kept: list[dict] = []
    if res.returncode != 0:
        return strays, kept
    for line in res.stdout.splitlines():
        cid, rid, value = [*line.split("\t"), "", ""][:3]
        cid, rid = cid.strip(), rid.strip()
        if rid and not run_root(rid).exists():
            (kept if value == "no" else strays).append(
                {"id": cid, "runId": rid})
    return strays, kept


def _unknown_prefix_runs(reg: Path) -> list[dict]:
    """Every run of the registry whose label prefix is not known (F.2)."""
    runs_dir = reg / "runs"
    if not runs_dir.is_dir():
        return []
    found = ({"runId": d.name, "problem": _prefix_problem(d.name)}
             for d in sorted(runs_dir.iterdir()))
    return [entry for entry in found if entry["problem"]]


def _dangling_run_entry(run_id: str, *, adopt: bool = False) -> dict | None:
    """THE dangling-container condition, in its single-run form: a run dir
    whose status.json records a non-terminal state while **no container is
    running** for it -- either none exists at all (crashed/removed outside
    ralphctl, e.g. `docker rm -f` by hand) or one exists that has exited.
    The reverse of `_stray_sibling_containers`.

    Task 021 (#31) added the second half. Before it, the condition read `if
    _container_running(name) is not None: return None`, i.e. "a container
    record exists, so this run is fine" -- which is precisely what an engine
    death leaves behind, so an exited-but-present container was reported as
    healthy by all four callers (`cmd_status`, `_diagnose_dangling_container`,
    `cmd_repair` and `_auto_resume_dangling`). Liveness comes from docker's
    three states (`_container_liveness`), never from a field the dead engine
    wrote; and the fix lives HERE rather than in the four callers, so they
    cannot drift apart about what a zombie is.

    Returns `{runId, container, liveness}` -- `liveness` is
    `CONTAINER_ABSENT` or `CONTAINER_EXITED`, which is what lets each surface
    word the two shapes differently without re-asking docker -- or None (not
    dangling: the recorded state is terminal, or a container is running).

    Task 026 (E.4): `liveness` can also be `CONTAINER_LIVENESS_UNKNOWN`
    (no docker client here to ask). That shape still MATCHES this condition
    -- as it did before E.4, when it was spelled `CONTAINER_ABSENT` -- so a
    non-terminal run with an unreachable API and no way to confirm a live
    engine keeps drawing the operator's attention on every surface instead
    of silently reading as healthy; what changed is only that each surface
    now words it as undecided rather than as a vanished container, and
    status's `containerGone` (the narrower field) stays False for it.

    A run whose label prefix is not known (F.2) is not asked about. `adopt` is
    for automatic resume, which replaces the container: it matches such a run
    when its container `ralphd-<run-id>` exists, has exited and passes F.3."""
    status = read_run_json(run_root(run_id), "status.json", {})
    if status.get("state") not in _NONTERMINAL_STATUS_STATES:
        return None
    name = run_container_name(run_id)
    if name is None:
        job = inspect_job_container(run_id) if adopt else None
        if job is None or not job.adopt or job.running:
            return None
        return {"runId": run_id, "container": job.name, "liveness": job.state}
    # E.2: the strict reading -- only Docker's own missing-container answer
    # makes this ABSENT (and `status`'s `containerGone` true); a refusing or
    # unreachable daemon is UNKNOWN, worded as undecided on every surface.
    liveness = _container_liveness(name, strict=True)
    if liveness == CONTAINER_RUNNING:
        return None
    return {"runId": run_id, "container": name, "liveness": liveness}

def _dangling_registry_entries(*, adopt: bool = False) -> list[dict]:
    """Every run in the registry matching `_dangling_run_entry`."""
    runs_dir = registry() / "runs"
    if not runs_dir.is_dir():
        return []
    dangling = []
    for d in sorted(runs_dir.iterdir()):
        entry = _dangling_run_entry(d.name, adopt=adopt)
        if entry is not None:
            dangling.append(entry)
    return dangling


# ---------------------------------------------------------------- parser
_TAIL_SYNTAX_RE = re.compile(r"^-(\d+)(f)?$")


# #182: on some argparse patch levels (the operator measured Python 3.12.3;
# this container runs 3.12.14, where the bug does not reproduce -- every
# form below already parses correctly here, so the nodes this fix targets
# pass VACUOUSLY in this container and are not the evidence the fix works)
# an optional positional (`nargs="?"`) that follows a flag on the same
# command line is dropped or misrouted instead of being assigned, and the
# leftover token either surfaces as argparse's own generic "unrecognized
# arguments" error or silently vanishes. `nargs="*"` was tried by the
# operator and does not fix it. `_LEFTOVER_POSITIONAL_FIELDS` names, for each
# affected subcommand, the ordered `nargs="?"` destinations argparse itself
# still declares (so `--help`/docs/cli.md are untouched) that a leftover
# token may be folded into when `main()`'s own `parse_known_args()` sees
# argparse leave it unconsumed.
# Task 072 (#182 item 2): the parser-walking guard in
# tests/test_cli_argparse_walker_182.py discovered two more subcommands
# that match task 071's own antecedent (an `nargs="?"` positional beside
# at least one optional flag) -- `budget`'s `iterations` and
# `suggestions`'s `action` -- so both join `amend`/`text` and `steer`.
# `suggestions`'s `action` is choice-constrained and defaults to "show"
# (never `None`), unlike the three free-text fields above it, so each
# entry is now a (field, default, choices) triple: a field counts as
# still-unfilled when its current value equals `default` (not always
# `None`), and a `choices` tuple validates the leftover token before it is
# folded in, refusing an out-of-band value the same way argparse's own
# `choices=` would have.
_LEFTOVER_POSITIONAL_FIELDS: dict[str, tuple[tuple[str, object, tuple[str, ...] | None], ...]] = {
    "amend": (("task_id", None, None), ("text", None, None)),
    "steer": (("message", None, None),),
    "rule": (("message", None, None),),
    "budget": (("iterations", None, None),),
    "suggestions": (("action", "show", ("show", "apply")),),
    "on-event": (("run_id", None, None),),
}
# leftover tokens of these are never printed: they can be part of a command
_UNSHOWN_LEFTOVERS = ("on-event",)
_UNSHOWN_ARGUMENTS = ("arguments that do not fit, not shown since they can be "
                      "part of a command (quote the whole command as one argument)")


def _hides_arguments(argv: list[str], commands) -> bool:
    """Whether a usage error of ralphctl hides the arguments it would quote. The
    arguments alone decide: the first one that is a command is the command, and
    for `start`, or without a command, one that begins like `--on-event` counts
    wherever it stands. docs/cli.md states the limit of this."""
    verb = next((arg for arg in argv if arg in commands or arg == "logsf"), "start")
    # `--on-e` is the shortest abbreviation of `--on-event` that `start` accepts
    return verb == "on-event" or (
        verb == "start" and any(arg.startswith("--on-e") for arg in argv))


def _hide_arguments_beside_on_event(parser: argparse.ArgumentParser,
                                    commands) -> None:
    """Some of argparse's messages quote the argument they refuse, which for
    `on-event` and beside `--on-event` can be part of an unquoted command.
    `commands` are the names ralphctl's own parser knows."""
    refuse = parser.error

    def error(message):
        hide = _hides_arguments(sys.argv[1:], commands)
        refuse(_UNSHOWN_ARGUMENTS if hide else message)

    parser.error = error


def _place_leftover_positional(command: str, leftovers: list[str],
                               namespace: argparse.Namespace,
                               positional_fields: tuple[tuple[str, object, tuple[str, ...] | None], ...]) -> None:
    """Fold the leftover tokens `main()`'s `parser.parse_known_args()` did
    not consume back into the still-empty `nargs="?"` positionals of
    `command`, independent of whatever argparse version produced them
    (#182).

    The ordinary case is exactly one leftover token, folded into the
    first still-unfilled positional field of `command`. When there is
    MORE than one leftover AND the leftover count exactly matches the
    count of still-unfilled fields (task 074: some argparse patch levels
    drop more than one `nargs="?"` positional at once, e.g.
    `amend s1 --wave 007 text` leaves both `task_id` and `text`
    unconsumed), each leftover is folded into its corresponding
    still-unfilled field in `positional_fields`' own written order
    instead.

    This is the one place that decides where such tokens go -- called
    from `main()` with whatever `parse_known_args()` left over, and called
    directly by tests with a hand-built `namespace`/`leftovers` pair so the
    placement logic is exercised without depending on any particular
    argparse behaviour (never by shelling out to the CLI, never relying on
    the ambient interpreter's own argparse quirks).

    Raises the CLI's own clear error (via `die`, exit 2) -- naming the
    subcommand and the leftover tokens -- when there is more than one
    leftover and the count does not match the count of still-unfilled
    fields, when every named positional field is already filled (holds
    something other than its own recorded `default`) and there is nowhere
    left to put a leftover token, or when the field a token would fill
    declares `choices` and the leftover token is not one of them.
    """
    if not leftovers:
        return
    unfilled = [(field, choices) for field, default, choices in positional_fields
                if getattr(namespace, field, None) == default]
    if command in _UNSHOWN_LEFTOVERS and (
            (len(leftovers), len(unfilled)) != (1, 1)
            or leftovers[0].startswith("-")):  # an unknown option is no run
        die(2, f"{command}: {_UNSHOWN_ARGUMENTS}")
    if len(leftovers) > 1 and len(leftovers) == len(unfilled):
        # #182 item 3 (task 074): argparse can drop MORE than one
        # `nargs="?"` positional at once (`amend s1 --wave 007 text` on
        # the fast lane's 3.12.3 leaves both `task_id` and `text` as
        # leftovers, instead of binding `task_id` and only dropping
        # `text`). When the leftover count exactly matches the count of
        # still-unfilled fields, fold them in in the fields' own written
        # order rather than refusing under the single-leftover rule below
        # -- every leftover validates against its own field's `choices`
        # before any assignment happens, so a bad token refuses cleanly
        # with nothing partially applied.
        for token, (field, choices) in zip(leftovers, unfilled):
            if choices is not None and token not in choices:
                die(2, f"{command}: extra argument {token!r} is not one of "
                       f"{', '.join(choices)} for positional {field!r}")
        for token, (field, choices) in zip(leftovers, unfilled):
            setattr(namespace, field, token)
        return
    if len(leftovers) > 1:
        die(2, f"{command}: too many extra arguments "
               f"({', '.join(repr(t) for t in leftovers)}); only one "
               "positional slot is still open")
    if not unfilled:
        die(2, f"{command}: extra argument {leftovers[0]!r} does not fit "
               "any positional slot (all are already filled)")
    field, choices = unfilled[0]
    if choices is not None and leftovers[0] not in choices:
        die(2, f"{command}: extra argument {leftovers[0]!r} is not one of "
               f"{', '.join(choices)} for positional {field!r}")
    setattr(namespace, field, leftovers[0])


def _preprocess_logs_argv(argv: list[str]) -> list[str]:
    """Rewrite `tail`-style `logs` syntax (`-N`, `-Nf`, `-f`) and the
    `logsf` alias into `--tail`/`--follow` before argparse sees them, since
    argparse cannot parse a bare `-100`-style token as a positional value.
    Anything that doesn't match a recognized form is left untouched, so
    argparse's own "unrecognized arguments" error (exit 2) handles it."""
    out = list(argv)
    idx = next((i for i, t in enumerate(out) if not t.startswith("-")), None)
    if idx is None:
        return out
    cmd = out[idx]
    force_follow = False
    if cmd == "logsf":
        out[idx] = "logs"
        force_follow = True
    elif cmd != "logs":
        return out
    result = out[:idx + 1]
    for tok in out[idx + 1:]:
        if tok == "-f":
            result.append("--follow")
            continue
        m = _TAIL_SYNTAX_RE.match(tok)
        if m:
            result.append("--tail")
            result.append(m.group(1))
            if m.group(2):
                result.append("--follow")
            continue
        result.append(tok)
    if force_follow:
        result.append("--follow")
    return result


def build_parser() -> argparse.ArgumentParser:
    """The whole CLI surface, as one inspectable object.

    Split out of `main()` so the flag set is readable *without* running the
    CLI: `tests/test_docs_consistency.py` walks this parser tree (including
    every sub-subparser) to check that every flag docs/cli.md documents really
    exists. Parsing `--help` text instead would only see what argparse chose
    to print.
    """
    p = argparse.ArgumentParser(prog="ralphctl",
                                description="Operate ralphd autonomous coding jobs")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--json", action="store_true", help="machine-readable output")
    sub = p.add_subparsers(dest="command", required=True)
    # this parser refuses what stands before the command, and in some versions
    # of Python (3.11, 3.12.3) also an ambiguous option after it
    _hide_arguments_beside_on_event(p, sub.choices)

    s = sub.add_parser("start", help="launch a job container")
    s.add_argument("--prd", default=None,
                   help="PRD markdown file, or - for stdin (optional if "
                        "--template supplies a prd.md skeleton)")
    s.add_argument("--template", metavar="NAME",
                   help="load job defaults + optional prd.md/skills/creds from "
                        "<registry>/templates/<name>/ (docs/cli.md); explicit "
                        "flags on this command override the template's values")
    s.add_argument("--workspace", action="append", metavar="DIR[:NAME]",
                   help="host dir to mount at /workspace (repeatable; each "
                        "extra one needs :NAME, mounted at /workspace/NAME "
                        "-- a single unnamed --workspace mounts at /workspace "
                        "exactly as before)")
    s.add_argument("--run-id")
    s.add_argument("--iterations", type=int, default=None)
    s.add_argument("--max-approaches", type=int, default=None,
                   help="how many approaches the job has before `answer "
                        "--replan` has to grant one (default: 1)")
    s.add_argument("--vigilant", action="store_true", default=None)
    s.add_argument("--reflect", action="store_true", default=None,
                   help="run one extra 'reflect' iteration after the job "
                        "reaches a terminal state, proposing prompt/skill "
                        "improvements to artifacts/reflection/")
    # Task 017 (D.3, #117 side finding): the opt-in peer gates
    # (`JobConfig.peer_plan_review`/`peer_verdict_gate`, both OFF by
    # default) become launchable from the CLI, not just hand-edited into
    # job.yaml -- same `action="store_true", default=None` shape as
    # `--vigilant`/`--reflect` above so an unset flag stays out of job.yaml
    # entirely (the `if v is not None` filter at the write below) and the
    # engine's own `JobConfig` default applies. `resume` has no equivalent
    # flag for the same reason `--vigilant`/`--reflect` don't: neither is a
    # live-override knob on an existing job.yaml, only a `start`-time
    # choice that then persists via the value `resume` replays unchanged.
    s.add_argument("--peer-plan-review", action="store_true", default=None,
                   help="opt-in peer plan-review gate (PRD requirement K, "
                        "#101): a peer model approves or objects to the "
                        "plan before work starts")
    s.add_argument("--peer-verdict-gate", action="store_true", default=None,
                   help="opt-in, genuinely blind peer verdict gate (PRD "
                        "requirement L, #101): a second peer model "
                        "re-verifies completed work before terminal success")
    # Task 022 (PRD requirement K.2, #169): a THIRD opt-in gate, same
    # `action="store_true", default=None` shape as the two peer gates
    # above so an unset flag stays out of job.yaml entirely and the
    # engine's own `JobConfig.mid_plan_review` default (False) applies.
    # `resume` has no equivalent flag for the same reason the two peer
    # gates don't: a `start`-time choice only, replayed unchanged by
    # job.yaml on every later `resume`.
    s.add_argument("--mid-plan-review", action="store_true", default=None,
                   help="opt-in mid-plan review episode (PRD requirement "
                        "K.2, #169): once per approach, when a declared "
                        "fraction of the plan has already validated, run "
                        "one review episode scoped to those requirements, "
                        "opening cure tasks from its findings through the "
                        "existing cure machinery")
    # PRD v0.43 A.8: opt-in, same unset-stays-out-of-job.yaml shape as the
    # flags above; `resume` has no equivalent (a start-time choice).
    s.add_argument("--confirm-last-cure-pass", action="store_true",
                   default=None,
                   help="ask the operator before the last cure round (PRD "
                        "v0.43 A.8): a review or peer-verdict-gate rejection "
                        "at phase or final scope that would start the last "
                        "round of the approach's shared cure allowance parks "
                        "in awaiting_input (trigger last_cure_pass) instead; "
                        "an answer with no cure-round count starts that "
                        "round and grants none")
    # PRD v0.43 A.3: the project's strict gate before the confirmation
    # review; unset stays out of job.yaml, `resume` has no equivalent.
    s.add_argument("--pre-review-gate", default=None, metavar="CMD",
                   help="shell command run by the engine in the workspace, as "
                        "the agent user, once a granted cure pass of the "
                        "final review, a phase review or the peer verdict "
                        "gate has settled and before the confirmation review "
                        "is dispatched (PRD v0.43 A.3): the project's own "
                        "lint/complexity/coverage gate. Its exit status is "
                        "reported as pre_review_gate.passed/failed; unset, "
                        "nothing runs")
    # names something that ralphd no longer has, as `--dead-end` below does:
    # accepted, without effect (`_warn_of_ignored_settings`)
    s.add_argument("--no-operator-input-needed-pause",
                   dest="operator_input_needed_pause",
                   action="store_false", default=None,
                   help=argparse.SUPPRESS)
    # Task 003 (#278 B.5): ON by default, this flag is the disable. Left
    # unpassed,
    # `args.route_task_selection` stays `None` and the
    # `_TEMPLATE_SCALAR_FIELDS` loop below fills it from the template's own
    # `route_task_selection:` key or the hard default `True` -- so job.yaml
    # always carries an explicit value. No `resume` equivalent: `resume`
    # never rewrites job.yaml's `route_task_selection` key, so the value a
    # run started with (on, or either opt-out) is simply replayed unchanged
    # on every later resume.
    s.add_argument("--no-route-tasks", dest="route_task_selection",
                   action="store_false", default=None,
                   help="disable router-assisted task-selection (#278 "
                        "B.5): by default, once 2+ pending tasks are all "
                        "runnable, the router picks which one to work next; "
                        "this flag restores the fully deterministic pick "
                        "(engine.scheduler.select_next_task's own order) "
                        "unconditionally")
    # v0.40.2: ON by default, the same disable-flag shape as
    # `--no-route-tasks` just above (no `resume` equivalent either).
    s.add_argument("--no-prd-brief", dest="prd_brief",
                   action="store_false", default=None,
                   help="disable the PRD brief: by default the 'brief' hat "
                        "summarises the PRD once per PRD content and the "
                        "worker, task-verify and steer prompts carry that "
                        "summary; this flag leaves those prompts without it")
    s.add_argument("--model", help="pi model ref, e.g. provider/model-id")
    s.add_argument("--model-for", action="append", metavar="HAT=REF",
                   help="per-hat model override (repeatable), e.g. "
                        "--model-for worker=amazon-bedrock/eu.anthropic.claude-sonnet-5 "
                        f"(known hats: {', '.join(MODEL_HATS)}); merges into the "
                        "job's models: table over the --template's and the "
                        "registry's own models:/model_overrides: key -- see docs/cli.md")
    s.add_argument("--spend-cap", action="append", metavar="HAT=USD",
                   help="overall spend cap in USD for a hat or `total` "
                        "(repeatable), e.g. --spend-cap review=20 "
                        f"(valid names: {', '.join(SPEND_CAP_KEYS)}); replaces "
                        "only that entry of the template's and the registry's "
                        "spend_caps.overall -- see docs/cli.md")
    s.add_argument("--spend-cap-approach", action="append", metavar="HAT=USD",
                   help="per-approach spend cap in USD for a hat or `total` "
                        "(repeatable), e.g. --spend-cap-approach worker=5; "
                        "replaces only that entry of the template's and the "
                        "registry's spend_caps.per_approach -- see docs/cli.md")
    s.add_argument("--harness-for", action="append", metavar="HAT=NAME",
                   help="per-hat agent harness (repeatable), e.g. "
                        "--harness-for worker=claude-code "
                        f"(known hats: {', '.join(MODEL_HATS)}; harnesses: "
                        f"{', '.join(HARNESSES)}); merges into the job's "
                        "harnesses: table over the --template's, the "
                        "registry's and the LLM profile's harness: -- see docs/cli.md")
    s.add_argument("--model-for-tier", action="append", metavar="HAT:TIER=REF",
                   help="per-hat-per-tier model override (repeatable), e.g. "
                        "--model-for-tier worker:hard=amazon-bedrock/eu.anthropic.claude-opus-5 "
                        f"(known hats: {', '.join(MODEL_HATS)}; known tiers: "
                        f"{', '.join(TIERS)}); merges into the job's model_tiers: "
                        "table over the --template's and the registry's own "
                        "model_tiers: key -- see docs/cli.md")
    # Task 006 (#60 pillar 4 cleanup): `--fast-model`/`--model-strategy` are
    # RETIRED -- the phase->tier strategy table they drove (`STRATEGY_TIERS`)
    # is gone (task 005's per-hat `models:`/`model_overrides:` job.yaml table
    # replaced it). Kept as accepted-but-suppressed flags ONLY so `cmd_start`
    # can refuse them with a message naming the replacement (see below),
    # rather than argparse's generic "unrecognized arguments" or -- worse --
    # silently accepting and doing nothing with them.
    s.add_argument("--fast-model", default=None, help=argparse.SUPPRESS)
    s.add_argument("--model-strategy", default=None, help=argparse.SUPPRESS)
    s.add_argument("--thinking", help="pi thinking level")
    s.add_argument("--price-strategy", default=None, choices=list(PRICE_STRATEGIES),
                   help="derive a cost for routes the provider does not price "
                        "(or prices with an implausible zero): 'aws' uses the "
                        "built-in AWS Bedrock rate table, 'none' leaves such a "
                        "cost unknown [default: none, or the template/registry/"
                        "llm-profile value]")
    # Task 010 (requirement B.2, #197): configuring the notify hat tool's
    # endpoint no longer requires start -> docker stop -> edit job.yaml ->
    # resume. Written into job.yaml's own `notifier_url` key (see the
    # `job` dict below), so `--notifier-url`, a `--template`'s own
    # `notifier_url:` key and hand-editing the started run's job.yaml all
    # reach the exact same field -- the only ways to set it that are not
    # `RALPHD_NOTIFIER_URL`. Precedence (stated once, here, and in the
    # commit message): `RALPHD_NOTIFIER_URL` (read by `JobConfig.load` at
    # engine start, inside the container) beats everything, since it is
    # meant as a single-run override with no job.yaml edit; below that,
    # job.yaml's `notifier_url` key wins, whether that key got there via
    # this flag (the common path), a `--template`'s own `notifier_url:` key
    # (`_TEMPLATE_SCALAR_FIELDS`, flag wins), or a hand edit of the started
    # run's job.yaml; unset means unconfigured (`JobConfig.notifier_url is
    # None`).
    s.add_argument("--notifier-url", default=None, metavar="URL",
                   help="endpoint the engine's notify hat tool POSTs "
                        "operator updates to. Written to the run's "
                        "job.yaml as `notifier_url` (so `resume` replays "
                        "it); RALPHD_NOTIFIER_URL overrides it at engine "
                        "start regardless of source [default: the "
                        "--template's own notifier_url, else unset, i.e. "
                        "unconfigured]")
    # #208: the judging prompts require every measured figure to come from a
    # disposable clone that has proven it is measuring itself, and spell that
    # proof out in Python (`pip install -e .`, then assert the package's
    # `__file__` resolves inside the clone). On a product with no
    # `pyproject.toml` that bootstrap cannot succeed, and a hat honouring its
    # prompt then measures nothing: a Go module's review executed zero tests
    # across three approaches and rejected `curable: false` each time. This
    # flag names the product's own equivalent, authorizing it at launch where
    # it is auditable instead of through a mid-run `amend --wave`. The engine
    # neither runs nor validates the command line -- it tells the judging
    # hats which one is sanctioned, and the hat requires exit 0 before citing
    # a measurement. Unset leaves the prompts' Python recipe in force, so
    # every existing job.yaml is unaffected. #265: the value is a command
    # line, not merely a bare path -- a script that itself requires an
    # argument (e.g. `ci/review.sh --smoke`) is named through this same
    # flag, and is rendered verbatim: no shell, no argv parsing, no invented
    # quoting convention. A bare path with no arguments still works exactly
    # as it always has.
    s.add_argument("--review-clone-protocol", default=None, metavar="COMMAND",
                   help="command line (a workspace-relative script, plus "
                        "any arguments it requires) the review and "
                        "verdict-gate hats run inside their disposable clone "
                        "to prove it is measuring itself, in place of the "
                        "prompts' Python `pip install -e .` recipe (required "
                        "for a non-Python product). Rendered verbatim -- no "
                        "shell, no argv parsing, no quoting convention "
                        "invented. Written to the run's job.yaml as "
                        "`review_clone_protocol` so `resume` replays it "
                        "[default: the --template's own value, "
                        "else unset, i.e. the Python recipe]")
    s.add_argument("--llm", default=None,
                   help="LLM profile: host|none, or a name from "
                        "<registry>/llm-profiles/<name>.yaml (docs/llm-profiles.md) "
                        "[default: host, or the template's value]")
    s.add_argument("--billing-payer", default=None, metavar="TEXT",
                   help="who pays for this run's tokens, as a free-text label "
                        "(#298); falls back to the --llm profile's billing "
                        "block (registry billing: for host)")
    s.add_argument("--billing-basis", default=None, choices=list(BILLING_BASES),
                   help="how the run's tokens are billed (#298); the "
                        "claude-code harness is always 'subscription'")
    s.add_argument("--llm-env", action="append", metavar="KEY=VAL")
    s.add_argument("--llm-header", action="append", metavar="NAME:VALUE|NAME=VALUE",
                   help="set this HTTP header on every provider of the "
                        "resolved pi config (repeatable; a same-named header "
                        "already on a provider is overridden, others are "
                        "kept); accepts ${env:}/${file:}/${cmd:} like a "
                        "profile's own values, resolved on the host "
                        "[default: none, or the template's own `llm_header:` "
                        "list -- flag wins a same-named header over the "
                        "template, which wins over the profile's own "
                        "pi.providers.<p>.headers] (docs/llm-profiles.md, "
                        "task 044/045, #177)")
    s.add_argument("--forward-env", action="append", metavar="NAME|PREFIX_*",
                   help="forward host env var(s) into the container (repeatable)")
    s.add_argument("--env", action="append", metavar="KEY=VAL")
    s.add_argument("--skills", action="append", metavar="DIR")
    s.add_argument("--creds", metavar="DIR",
                   help="copy *.env, *.vars + recognized extras from DIR into the job's"
                        " config dir creds/")
    s.add_argument("--allow-docker", action="store_true",
                   help="mount the host docker socket into the job container "
                        "(ROOT-EQUIVALENT host access — trusted PRDs only)")
    s.add_argument("--docker-reap", default=None, choices=DOCKER_REAP_VALUES,
                   help="which of the containers this run's job creates the "
                        "reaps are to take; recorded with the run (default: "
                        "docker_reap in the registry's config.yaml, else caller)")
    s.add_argument("--image", default=None)
    s.add_argument("--base-image", default=None, metavar="REF",
                   help="build the job image ON TOP of this image (#20 H2): it "
                        "only has to carry the toolchain your repo needs -- "
                        "ralphd layers the engine and pi onto it and runs the "
                        "derived, hash-tagged image. Mutually exclusive with "
                        "--image, which pins a finished image and runs it as-is")
    s.add_argument("--dockerfile", default=None, metavar="PATH",
                   help="build THIS Dockerfile (with its own directory as the "
                        "build context) into that base image (#20 H3), instead "
                        "of naming a base that already exists; persisted into "
                        "the run's job.yaml and replayed by resume")
    s.add_argument("--on-complete", default=None, choices=["idle", "exit"],
                   help="post-completion behavior (default: exit; idle is an "
                        "explicit debugging opt-in)")
    s.add_argument("--on-complete-cmd", default=None, metavar="CMD",
                   help="shell command run once by the engine (in-container) "
                        "on reaching a terminal state, with RALPHD_RUN_ID/"
                        "RALPHD_STATE/RALPHD_VERDICT set; failures are logged, "
                        "never affect the job's verdict")
    s.add_argument("--timeout", type=int, default=None, metavar="MINUTES")
    s.add_argument("--iteration-timeout", type=int, default=None, metavar="MINUTES")
    s.add_argument("--input-timeout", type=int, default=None, metavar="MINUTES",
                   help="minutes before a run parked in `awaiting_input` "
                        "sends its first reminder (0 = one every 24 hours); "
                        "no park has a default action. "
                        "Written to job.yaml as `input_timeout_min`; default "
                        "is the template's, else `input_timeout_min` in "
                        "~/.ralphd/config.yaml, else 60")
    s.add_argument("--dead-end", dest="dead_end", default=None,
                   help=argparse.SUPPRESS)
    s.add_argument("--infra-outage-budget", type=int, default=None, metavar="SECONDS",
                   help="wall-clock budget for riding out one LLM-endpoint "
                        "outage: infra-classified faults keep being retried "
                        "while the accumulated wait of an outage episode is "
                        "under this many seconds (engine default 14400 = 4h). "
                        "Waiting costs no iterations and no approaches")
    s.add_argument("--auto-resume", dest="auto_resume", action="store_true",
                   default=None,
                   help="opt this run in to self-recovery: `ralphctl doctor "
                        "--fix` resumes it if its container vanishes while "
                        "the run is still non-terminal. Automatic resume is "
                        f"{'on' if AUTO_RESUME_DEFAULT else 'off'} by "
                        "default; a template's auto_resume value, or else "
                        "`ralphctl config set auto_resume true|false`, "
                        "changes that")
    s.add_argument("--no-auto-resume", dest="auto_resume", action="store_false",
                   default=None,
                   help="opt this run out of self-recovery even when a "
                        "template or registry default enables it")
    s.add_argument("--port", type=int)
    s.add_argument("--api-bind", default="127.0.0.1")
    s.add_argument("--network", default=None, metavar="NET",
                   help="docker network for the job container (e.g. 'host' "
                        "to share the host network namespace -- lets the job "
                        "reach host-only/VPN/tailnet services; the API then "
                        "binds --api-bind directly instead of -p publishing)")
    s.add_argument("--api-token", help="token value, or 'auto'")
    s.add_argument("--on-event", action="append", metavar="CMD",
                   help="run CMD on this machine when the run needs attention "
                        "or ends (repeatable; see `ralphctl on-event`). It "
                        "shows in this argument list and the shell's history, "
                        "so keep a secret in a file that CMD reads")
    s.add_argument("--no-detach", dest="detach", action="store_false")
    s.set_defaults(func=cmd_start, detach=True)
    _hide_arguments_beside_on_event(s, sub.choices)

    s = sub.add_parser("runs", help="list runs (newest first)")
    s.add_argument("--state")
    s.add_argument("--sort", choices=sorted(RUN_SORT_KEYS),
                   default=RUN_SORT_DEFAULT,
                   help="sort key (same keys as the hub's run-list columns); "
                        f"default {RUN_SORT_DEFAULT} (newest first)")
    s.add_argument("--reverse", action="store_true",
                   help="flip the sort key's natural direction")
    s.set_defaults(func=cmd_runs)

    for name, fn, extra in [
        ("status", cmd_status, None), ("tasks", cmd_tasks, None),
        ("watch", cmd_watch, None), ("interrupt", cmd_interrupt, None),
        ("pause", cmd_pause, None), ("unpause", cmd_unpause, None),
    ]:
        s = sub.add_parser(name)
        s.add_argument("run_id")
        if name == "pause":
            s.add_argument("--note", default=None,
                           help="why the run is paused; recorded as `pauseNote` "
                                "beside `pausedBy: operator`")
        if name == "tasks":
            # Task 019 (#24): read an archived approach's OWN tasks.json
            # instead of the live plan -- `--approach N` picks one, `--all`
            # lists every archived approach with its own counts. Mutually
            # exclusive: each names a different document to read.
            g = s.add_mutually_exclusive_group()
            g.add_argument("--approach", type=int, default=None,
                           help="print approaches/NN/tasks.json's own task "
                                "table instead of the live plan")
            g.add_argument("--all", action="store_true",
                           help="list every archived approach with its own "
                                "completed/total counts")
        s.set_defaults(func=fn)

    s = sub.add_parser("resume", help="start a fresh container over an "
                       "existing run dir (crash recovery / budget top-up)")
    s.add_argument("run_id")
    s.add_argument("--iterations", metavar="+N",
                   help="budget top-up, e.g. +10 (adds to the existing "
                        "budget); a bare integer sets it absolutely")
    s.add_argument("--approaches", metavar="+N|N", default=None,
                   help="max-approaches top-up (+N) or absolute (N), "
                        "written to job.yaml's `max_approaches` next to "
                        "--iterations (#94 (c)); with no flag a resume "
                        "REVERTS a live `budget --approaches` change back "
                        "to job.yaml's own value (#94 (d), docs/cli.md's "
                        "budget table)")
    s.add_argument("--timeout", metavar="+N|N", default=None,
                   help="job wall-clock timeout top-up/absolute in "
                        "seconds, written to job.yaml's `job_timeout_s` "
                        "next to --iterations (#94 (c)); with no flag a "
                        "resume REVERTS a live `budget --timeout` change "
                        "back to job.yaml's own value (#94 (d), "
                        "docs/cli.md's budget table)")
    s.add_argument("--iteration-timeout", metavar="+N|N", default=None,
                   help="per-iteration timeout top-up/absolute in "
                        "seconds, written to job.yaml's "
                        "`iteration_timeout_s` next to --iterations "
                        "(#94 (c)); with no flag a resume REVERTS a live "
                        "`budget --iteration-timeout` change back to "
                        "job.yaml's own value (#94 (d), docs/cli.md's "
                        "budget table)")
    s.add_argument("--rate-limit-wait", metavar="+N|N", default=None,
                   help="rate-limit wait ceiling top-up/absolute in seconds, "
                        "written to job.yaml's `rate_limit_max_wait_s`; the "
                        "way to resume a run that ended `failed` with "
                        "`ending: rate_limit_ceiling` (v0.36 F.4)")
    s.add_argument("--dead-end", dest="dead_end", default=None,
                   help=argparse.SUPPRESS)
    _ws = s.add_mutually_exclusive_group()
    _ws.add_argument("--workspace", action="append", metavar="DIR[:NAME]",
                     help="only for a run without an intact launch record, "
                          "which needs it or --no-workspace: host dir to mount "
                          "at /workspace (repeatable, spelled as at `start`)")
    _ws.add_argument("--no-workspace", action="store_true",
                     help="only for a run without an intact launch record: "
                          "resume it with no workspace")
    _img = s.add_mutually_exclusive_group()
    _img.add_argument("--image", default=None,
                      help="pin the image this resume runs; defaults to the "
                           "image in the run's launch record (a run without an "
                           "intact one needs this or --default-image)")
    _img.add_argument("--default-image", action="store_true",
                      help="only for a run without an intact launch record: "
                           "rebuild the base_image recipe in job.yaml, or run "
                           f"{DEFAULT_IMAGE} for a run that has no recipe (a "
                           "dockerfile recipe is never rebuilt: use --image)")
    s.add_argument("--llm-header", action="append", metavar="NAME:VALUE|NAME=VALUE",
                   help="override the header(s) persisted at `start` time "
                        "(task 045, #177; repeatable, `Name=value` also "
                        "accepted, ${env:}/${file:}/${cmd:} resolved on this "
                        "resuming host); a same-named header wins over the "
                        "one persisted at start, any other persisted header "
                        "is kept. With no flag, resume reproduces the exact "
                        "headers persisted at start, unchanged")
    s.add_argument("--port", type=int)
    s.add_argument("--api-bind", default="127.0.0.1")
    s.add_argument("--network", default=None, metavar="NET",
                   help="docker network override; defaults to the network in "
                        "the run's launch record, and to docker's default for "
                        "a run without an intact one")
    # Issue #297: tri-state -- None (neither flag) replays the run's record.
    _dg = s.add_mutually_exclusive_group()
    _dg.add_argument("--allow-docker", dest="allow_docker", action="store_const",
                     const=True,
                     help="mount the host docker socket (ROOT-EQUIVALENT host "
                          "access -- trusted PRDs only) and record it for later "
                          "resumes; defaults to the docker access recorded at "
                          "start (or by the last resume that passed a flag); "
                          "re-validates the socket")
    _dg.add_argument("--no-allow-docker", dest="allow_docker", action="store_const",
                     const=False,
                     help="drop recorded docker access for this and every later "
                          "resume (recorded)")
    s.add_argument("--docker-reap", default=None, choices=DOCKER_REAP_VALUES,
                   help="change the run's docker_reap setting (recorded); "
                        "without it the recorded one is kept, and a run without "
                        "one resumes as caller")
    s.add_argument("--no-detach", dest="detach", action="store_false")
    s.set_defaults(func=cmd_resume, detach=True, allow_docker=None)

    s = sub.add_parser("logs", help="agent transcript (tail-style: -N, -Nf, -f)")
    s.add_argument("run_id")
    s.add_argument("--iteration", type=int, help="restrict to a single iteration")
    s.add_argument("--tail", type=int, help="defaults to 50 unless --follow given alone")
    s.add_argument("--follow", action="store_true")
    s.add_argument("--raw", action="store_true",
                   help="raw NDJSON passthrough (no pretty rendering)")
    s.set_defaults(func=cmd_logs)

    s = sub.add_parser("iteration", help="one iteration's detail: phase, "
                       "timing, exit reason, tokens/cost and its full log")
    s.add_argument("run_id")
    s.add_argument("number", type=int, metavar="N",
                   help="iteration number, as shown by `status`/`logs`")
    s.add_argument("--no-log", action="store_true",
                   help="header only -- skip the transcript")
    s.set_defaults(func=cmd_iteration)

    s = sub.add_parser("fault", help="explain a run's current/last fault: "
                       "class, matched signature, retry ladder, outage budget")
    s.add_argument("run_id")
    s.set_defaults(func=cmd_fault)

    s = sub.add_parser("cost", help="what a run spent, per phase and per "
                       "approach, labelling priced/derived/unavailable money")
    s.add_argument("run_id")
    s.set_defaults(func=cmd_cost)

    s = sub.add_parser("docs", help="a run's state documents: notes, review "
                       "findings, composite PRD, effective job.yaml (redacted)")
    s.add_argument("run_id")
    s.add_argument("name", nargs="?",
                   help="document key or file name (default: list them all)")
    s.set_defaults(func=cmd_docs)

    # `logsf <id>` is a pure alias for `logs <id> -f`, rewritten in
    # _preprocess_logs_argv() before argparse ever sees "logsf".

    s = sub.add_parser("skills", help="inspect/hot-swap a running job's skills, "
                       "or install the shipped operator skill locally")
    # `run_id` is optional here (unlike every other run-scoped verb) so that
    # `ralphctl skills install` -- the one action with no run -- and
    # `ralphctl skills <run-id> ls|get|add|rm` can share this one parser:
    # argparse resolves a bare `install` to the required subparsers action
    # with run_id left None, and `<run-id> ls` to the other order, on its
    # own (task 022, requirement R).
    s.add_argument("run_id", nargs="?")
    sksub = s.add_subparsers(dest="action", required=True)
    sksub.add_parser("ls", help="list skills with origin")
    g = sksub.add_parser("get", help="download a skill directory")
    g.add_argument("name")
    g.add_argument("dest")
    a = sksub.add_parser("add", help="tar + upload a skill directory")
    a.add_argument("dir")
    r = sksub.add_parser("rm", help="delete a skill")
    r.add_argument("name")
    inst = sksub.add_parser("install", help="install the shipped operator "
                            "skill to a local agent skills dir (no run id)")
    inst.add_argument("--target", metavar="DIR",
                      help="override auto-detection of ~/.claude/skills or "
                           "~/.pi/agent/skills")
    inst.add_argument("--force", action="store_true",
                      help="overwrite even if the target was locally modified")
    s.set_defaults(func=cmd_skills)

    s = sub.add_parser("creds", help="inspect or hot-swap credentials on a running job")
    s.add_argument("run_id")
    crsub = s.add_subparsers(dest="action", required=True)
    kind_help = ("credential kind: env (secret, default) or vars "
                 "(non-secret values, never value-scrubbed)")
    ls_ = crsub.add_parser("ls", help="list credential names (no values)")
    ls_.add_argument("--kind", choices=("env", "vars"), help=kind_help)
    g = crsub.add_parser("get", help="print a credential file's contents")
    g.add_argument("name")
    g.add_argument("--kind", choices=("env", "vars"), help=kind_help)
    a = crsub.add_parser("add", help="upload/replace a *.env or *.vars credential file")
    a.add_argument("file")
    a.add_argument("--kind", choices=("env", "vars"),
                   help=kind_help + "; default: from the file's suffix")
    r = crsub.add_parser("rm", help="delete a credential")
    r.add_argument("name")
    r.add_argument("--kind", choices=("env", "vars"), help=kind_help)
    s.set_defaults(func=cmd_creds)

    s = sub.add_parser("prompts", help="inspect or hot-swap phase prompts on a running job")
    s.add_argument("run_id")
    prsub = s.add_subparsers(dest="action", required=True)
    prsub.add_parser("ls", help="list every phase with its effective source")
    st = prsub.add_parser("set", help="override a phase prompt for the next iteration")
    st.add_argument("phase")
    st.add_argument("file")
    s.set_defaults(func=cmd_prompts)

    s = sub.add_parser("llm", help="inspect LLM profiles (~/.ralphd/llm-profiles)")
    llmsub = s.add_subparsers(dest="llm_action", required=True)
    llmsub.add_parser("profiles", help="list built-in + file profiles")
    sh_ = llmsub.add_parser("show", help="resolved profile, secret values masked")
    sh_.add_argument("name")
    te_ = llmsub.add_parser("test", help="validate a profile resolves; optional "
                            "1-token ping in a throwaway container")
    te_.add_argument("name")
    te_.add_argument("--image", default=None,
                     help="image to ping in (default: the image `start` would "
                          "run, resolved the same way)")
    te_.add_argument("--model", help="override the model used for the ping "
                                     "(with --hats: the job's base model)")
    te_.add_argument("--harness", choices=HARNESSES, default=None,
                     help="ping the profile's model on this harness instead "
                          "of the profile's own (not with --hats; there use "
                          "--harness-for)")
    te_.add_argument("--no-ping", action="store_true",
                      help="only validate resolution; skip the container ping "
                           "even if docker is available")
    te_.add_argument("--hats", action="store_true",
                     help="ping every distinct (harness, model) pair the "
                          "job's hats would use, merged as `start` merges "
                          "them (registry < --template < the flags below)")
    te_.add_argument("--template",
                     help="template whose job.yaml models:/model_tiers:/"
                          "harnesses: (and image) `start --template` would use")
    te_.add_argument("--network", default=None, metavar="NET",
                     help="docker network for the ping container, resolved as "
                          "`start` resolves it (registry config network < "
                          "--template job.yaml network: < this flag); e.g. 'host' "
                          "for gateways that resolve only on the host")
    te_.add_argument("--model-for", action="append", metavar="HAT=REF",
                     help="per-hat model override, as on `start` (needs --hats)")
    te_.add_argument("--model-for-tier", action="append", metavar="HAT:TIER=REF",
                     help="per-hat-per-tier model override, as on `start` "
                          "(needs --hats)")
    te_.add_argument("--harness-for", action="append", metavar="HAT=NAME",
                     help="per-hat agent harness, as on `start` (needs --hats)")
    s.set_defaults(func=cmd_llm)

    s = sub.add_parser("steer", help="send steering guidance (or --list what "
                       "has been steered)")
    s.add_argument("run_id")
    s.add_argument("message", nargs="?")
    s.add_argument("--file")
    s.add_argument("--name")
    s.add_argument("--now", action="store_true",
                   help="also interrupt the current iteration")
    s.add_argument("--list", action="store_true",
                   help="list this run's steering messages (pending and "
                        "applied) instead of sending one; works after the "
                        "container is gone")
    s.set_defaults(func=cmd_steer)

    s = sub.add_parser("rule", help="record an operator ruling in answer to "
                       "a rejection (task 013, #224); a distinct channel "
                       "from both steer and amend")
    s.add_argument("run_id")
    s.add_argument("message", nargs="?", help=argparse.SUPPRESS)
    s.add_argument("--file", help="the ruling text (required; there is no "
                        "positional or stdin form)")
    s.add_argument("--name")
    s.set_defaults(func=cmd_rule)

    s = sub.add_parser("answer", help="answer the findings question an "
                       "awaiting_input run is parked on: waive or accept each "
                       "finding, then choose more cure rounds or a "
                       "replan (v0.36, #304)")
    s.add_argument("run_id")
    s.add_argument("--waive", metavar="FID", nargs="+", action="append",
                   help="waive these findings (stored against the PRD clause)")
    s.add_argument("--accept", metavar="FID", nargs="+", action="append",
                   help="accept these findings (the default for a finding "
                        "not named)")
    s.add_argument("--cure-rounds", metavar="K", type=int, default=None,
                   help="cure rounds to add to this approach and cure now "
                        "(default 1); 0 means the same as --replan")
    s.add_argument("--replan", action="store_true",
                   help="archive this approach, close its open findings and "
                        "plan the next approach on the same workspace tree; "
                        "grants an approach when none is left")
    s.add_argument("--approaches", metavar="+N", default=None,
                   help="with --replan (or --cure-rounds 0): grant N "
                        "approaches, then replan")
    s.add_argument("--note-file", metavar="PATH",
                   help="record this file as a ruling (reaches both judges "
                        "and planning)")
    s.add_argument("--name", help="ruling file name slug for --note-file")
    s.add_argument("--secret-handled", action="store_true",
                   help="answer a `secret` question (a secret was found in a "
                        "commit): refused while the commit scan of the "
                        "offending range still hits, and once it is clean "
                        "the worker carries on (v0.36 C.5)")
    s.set_defaults(func=cmd_answer)

    s = sub.add_parser(
        "amend", help="rule on a task: new criteria, one clause changed or "
                      "waived, the task waived, or do it as written; --list "
                      "shows what is recorded",
        description="Record your ruling on a task. It is the one channel for "
                    "rulings about tasks, and it answers a petition. With "
                    "text, --file or stdin and no other option the text is "
                    "the task's new criteria. A run that is parked on a dead "
                    "end or on petitions goes on by itself, with no `answer`, "
                    "as soon as a ruling lets something run.")
    s.add_argument("run_id")
    s.add_argument("task_id", nargs="?", help="the task id the ruling applies to")
    s.add_argument("text", nargs="?",
                   help="the new criteria, the new clause (--clause) or the "
                        "reason (--waive, --reopen, --status); or --file, or "
                        "stdin")
    s.add_argument("--file")
    s.add_argument("--petition", metavar="ID",
                   help="the petition this ruling answers (`P3`); required "
                        "for a task that has an open one, and without it the "
                        "command is refused and prints itself with the id")
    s.add_argument("--clause", metavar="OLD",
                   help="change this one clause into the text, or waive it "
                        "with --waive; the others stay. It must be one whole "
                        "clause of the task's criteria, white space aside, "
                        "that occurs there once; otherwise the command "
                        "prints the clauses and records nothing")
    s.add_argument("--waive", action="store_true",
                   help="waive the whole task (its criteria hold by your "
                        "decision), or with --clause that clause alone; the "
                        "text is the reason")
    s.add_argument("--status", metavar="STATUS",
                   help="for a `petitioned` task only: move it to "
                        "`validated` or `skipped`; the text or --file is an "
                        "optional reason")
    s.add_argument("--list", action="store_true",
                   help="list this run's recorded operator rulings instead "
                        "of recording one; always reads the run's /config "
                        "directory directly, container or no container")
    s.add_argument("--approach", type=int, metavar="N",
                   help="record this ruling against approach N explicitly "
                        "(task 036, #168) instead of the run's own current "
                        "approach (read from status.json); stamped as "
                        "`approach:` in the amendment file's fixed header. "
                        "An approach that is over is refused for a task")
    s.add_argument("--force", action="store_true",
                   help="record new criteria or a --waive for the judges even "
                        "though the task id is not in this run's current plan; "
                        "it overrides no other check")
    s.add_argument("--wave", action="store_true",
                   help="record a WAVE-SCOPED ruling instead -- the "
                        "reserved target `AMENDMENT_WAVE_TARGET` (\"WAVE\"), "
                        "carrying no task id at all, so a replan can never "
                        "orphan it (task 017, D.7, #196); combining it with "
                        "a task id, --force or --status is a usage error")
    s.add_argument("--reopen", action="store_true",
                   help="do a `failed`, `petitioned` or `skipped` task again: "
                        "with a reason as it is written, with --file by the "
                        "new criteria in it. The task goes back to `pending` "
                        "with its attempts reset")
    s.add_argument("--repoint", type=int, metavar="SEQ",
                   help="re-point an already-recorded ruling (its SEQ "
                        "number, as shown by --list) to a new target "
                        "instead of recording a new ruling (task 021, "
                        "D.12, #196); needs exactly one of --to/--wave, "
                        "and no task id/text/--file/--waive/--status/"
                        "--force/--list, but --petition where the new "
                        "target has an open one. A ruling that was applied "
                        "stays where it is")
    s.add_argument("--to", metavar="TASK_ID",
                   help="the new task id target for --repoint; refused "
                        "when the id is not in this run's current plan")
    s.set_defaults(func=cmd_amend)

    s = sub.add_parser("retry", help="wake a degraded run's infra backoff "
                       "wait, or a rate-limit wait, immediately (an infra "
                       "wake resets the outage-budget clock)")
    s.add_argument("run_id")
    s.set_defaults(func=cmd_retry)

    s = sub.add_parser("undefer", help="release a deferred task now instead "
                       "of waiting out its deferredUntil")
    s.add_argument("run_id")
    s.add_argument("task_id")
    s.set_defaults(func=cmd_undefer)

    s = sub.add_parser("budget", help="change a running job's iteration "
                       "budget (and, task 004/#94 (c), its approaches/"
                       "timeout knobs, the cure-pass ceiling and the "
                       "rate-limit wait ceiling) "
                       "in flight (+N tops up, N sets absolutely)")
    s.add_argument("run_id")
    s.add_argument("iterations", metavar="+N|N", nargs="?", default=None,
                   help="budget top-up (+10) or absolute new budget (40); "
                        "persists across a resume -- "
                        "`resume --iterations +N` only to add more. May be "
                        "omitted if one of --approaches/--timeout/"
                        "--iteration-timeout/--cure-passes/"
                        "--rate-limit-wait is given instead "
                        "(any non-empty subset of the six is one request)")
    s.add_argument("--approaches", metavar="+N|N", default=None,
                   help="max-approaches budget top-up/absolute (#94 (c)); "
                        "process-only -- reverts on a plain `resume` "
                        "unless that resume itself passes `--approaches` "
                        "(docs/cli.md's budget table)")
    s.add_argument("--timeout", metavar="+N|N", default=None,
                   help="job wall-clock deadline top-up in seconds (+N) or "
                        "an absolute Unix epoch second (#94 (c)); "
                        "process-only -- reverts on a plain `resume` "
                        "unless that resume itself passes `--timeout` "
                        "(docs/cli.md's budget table)")
    s.add_argument("--iteration-timeout", metavar="+N|N", default=None,
                   help="per-iteration timeout top-up/absolute in seconds "
                        "(#94 (c)); process-only -- reverts on a plain "
                        "`resume` unless that resume itself passes "
                        "`--iteration-timeout` (docs/cli.md's budget table)")
    s.add_argument("--cure-passes", metavar="+N|N", default=None,
                   help="top-up/absolute for the CURRENT approach's cure-round "
                        "allowance (review and the peer gate share it); "
                        "refused with `5` if below the rounds this approach "
                        "already spent. PERSISTS "
                        "across a plain resume, unlike --approaches/"
                        "--timeout/--iteration-timeout (docs/cli.md's "
                        "budget table)")
    s.add_argument("--rate-limit-wait", metavar="+N|N", default=None,
                   help="ceiling, in seconds, on the run's total rate-limit "
                        "waiting: top-up/absolute (v0.30 F.3); a wait that "
                        "would pass it pauses the run for the operator "
                        "instead. PERSISTS across a plain resume, like "
                        "--cure-passes")
    s.add_argument("--input-timeout", metavar="+N|N", default=None,
                   help="minutes before a park's first reminder, "
                        "top-up/absolute (0 = one every 24 hours). Applies "
                        "live, and is written to the run's job.yaml so a "
                        "resume keeps it")
    s.add_argument("--spend", action="append", metavar="HAT=+USD|USD|none",
                   default=None,
                   help="the overall spend cap of a hat, `total` or a "
                        "provider (e.g. `aigw-openai`, v0.40): "
                        "`HAT=+5` tops it up, `HAT=20` sets it, `HAT=0` or "
                        "`HAT=none` removes it (#321). Repeatable. A provider "
                        "no lineup model is on is refused. Applies at "
                        "the next boundary and is written to the run's "
                        "job.yaml with source `budget`, so a resume keeps it; "
                        "also the way to resume a run `exhausted` by spend")
    s.add_argument("--spend-approach", action="append",
                   metavar="HAT=+USD|USD|none", default=None,
                   help="the same three forms for the per-approach cap, "
                        "which then applies to the current approach and "
                        "every later one (#321). Repeatable")
    s.set_defaults(func=cmd_budget)

    s = sub.add_parser("abort", help="terminate a job")
    s.add_argument("run_id")
    s.add_argument("--reason")
    s.set_defaults(func=cmd_abort)

    s = sub.add_parser("stop", help="shut down a finished container")
    s.add_argument("run_id")
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_stop)

    s = sub.add_parser("on-event", help="run a command on this machine when a "
                       "run needs attention or ends: register, list, remove; "
                       "install or uninstall the process that makes the calls")
    s.add_argument("run_id", nargs="?", metavar="run",
                   help="without it, list the registrations of all runs. "
                        "Without --exec and --remove, `install` sets the "
                        "callback process up as a service of the user (systemd "
                        "or launchd) and `uninstall` takes that away")
    how = s.add_mutually_exclusive_group()
    how.add_argument("--exec", dest="exec_command", metavar="CMD",
                     help="register CMD for the run; it is run by /bin/sh and "
                          "reads one line of JSON on stdin. It shows in this "
                          "argument list and the shell's history, so keep a "
                          "secret in a file that CMD reads")
    how.add_argument("--remove", nargs="?", const=True, metavar="ID",
                     help="remove one registration of the run, or all of them")
    _hide_arguments_beside_on_event(s, sub.choices)
    s.set_defaults(func=cmd_on_event)

    s = sub.add_parser("rm", help="delete a run's state")
    s.add_argument("run_id")
    s.add_argument("--yes", action="store_true")
    s.add_argument("--force", action="store_true",
                   help="stop a finished run's leftover container first "
                        "instead of refusing; still refuses a job whose "
                        "recorded state is not terminal (use `abort`)")
    s.set_defaults(func=cmd_rm)

    s = sub.add_parser("repair", help="diagnose (and, guarded, fix) "
                       "inconsistent run-dir state")
    s.add_argument("run_id")
    s.add_argument("--set-state", metavar="STATE", help="guarded escape "
                   "hatch: overwrite status.json's 'state' for a run "
                   "whose container died without writing a terminal "
                   f"state (one of: {', '.join(_STATUS_STATES)})")
    s.add_argument("--env", action="append", metavar="KEY=VAL",
                   help="add/update a recorded value in the persisted env "
                        "wiring (repeatable); never echoed, audit event "
                        "records the KEY only")
    s.add_argument("--record-address", action="store_true",
                   help="record where a running job's API is, from docker's "
                        "answer about its container; cannot be combined with "
                        "--set-state or --env")
    s.set_defaults(func=cmd_repair)

    s = sub.add_parser("artifacts", help="what the job left in artifacts/: "
                       "list it, print one file (the reflect report, its "
                       "suggested diff), or copy the tree out")
    s.add_argument("run_id")
    s.add_argument("action", choices=["ls", "show", "pull"], nargs="?",
                   default="ls")
    s.add_argument("name", nargs="?", metavar="ARTIFACT|DEST",
                   help=f"with `show`: {' / '.join(artifact_names())}, or a "
                        "path under artifacts/; with `pull`: the destination "
                        f"directory (default: {_DEFAULT_ARTIFACTS_DEST})")
    s.set_defaults(func=cmd_artifacts)

    s = sub.add_parser("router", help="this run's router calls: which "
                       "legal edge the router picked for an ambiguous "
                       "state, and its own cost/tokens -- never a work "
                       "iteration")
    s.add_argument("run_id")
    s.add_argument("action", choices=["ls", "show"], nargs="?", default="ls")
    s.add_argument("index", nargs="?", metavar="N",
                   help="with `show`: the router call's index (see `ls`)")
    s.set_defaults(func=cmd_router)

    s = sub.add_parser("suggestions", help="show a run's reflection diff and "
                       "what it would touch, and apply it to a checkout on "
                       "an explicit --yes")
    s.add_argument("run_id")
    s.add_argument("action", choices=["show", "apply"], nargs="?",
                   default="show")
    s.add_argument("--target", default=None, metavar="DIR",
                   help="the tree to plan/apply against (default: the ralphd "
                        "checkout this ralphctl runs out of, whose content "
                        "hash the next `start` builds from)")
    s.add_argument("--yes", action="store_true",
                   help="with `apply`: the explicit act that writes; without "
                        "it `apply` shows the plan and exits 2 having written "
                        "nothing")
    s.add_argument("--only", action="append", default=None, metavar="PATH",
                   help="take just this file out of the diff (repeatable; "
                        "selected before the plan is built, so what is "
                        "selected is planned, shown and written "
                        "all-or-nothing). A path the diff does not touch is a "
                        "usage error, and hunks are not separately selectable")
    s.add_argument("--ignore-conflicts", action="store_true",
                   help="with `apply --yes`: write even though another run's "
                        "suggestions.diff also applies to one of these files "
                        "(that diff is then re-planned against what was "
                        "written, and refused if it no longer fits). Never "
                        "overrides the live-run refusal")
    s.set_defaults(func=cmd_suggestions)

    s = sub.add_parser("doctor", help="preflight checks")
    s.add_argument("--prd", default=None, metavar="PATH",
                   help="also print which materiality rubric this PRD file "
                        "resolves to (task 005, A.3): inline, by reference, "
                        "or the engine default; warns on a referenced rubric "
                        "path that does not resolve, relative to the current "
                        "directory")
    s.add_argument("--image", default=None, metavar="REF",
                   help="report on this image reference instead of the one "
                        "this host would run (RALPHD_IMAGE, the registry's "
                        "image:, or the content-hashed default this source "
                        "tree builds); with --fix it also pins the image "
                        "auto-resumed runs restart on, which by default is "
                        "the one each run recorded at start time")
    s.add_argument("--fix", action="store_true",
                   help="self-recovery sweep: resume every run recorded "
                        "non-terminal whose container has vanished and that "
                        "is opted in to auto_resume (`start --auto-resume` / "
                        "`config set auto_resume true`). Opted-out runs are "
                        "reported, never touched. Idempotent -- intended to "
                        "run from cron/systemd")
    s.set_defaults(func=cmd_doctor)

    s = sub.add_parser("config", help="registry-wide defaults "
                       "(image, on_complete, default_llm_profile, network, "
                       "auto_resume)")
    consub = s.add_subparsers(dest="action", required=True)
    g = consub.add_parser("get", help="print a registry default (or (unset))")
    g.add_argument("key")
    st = consub.add_parser("set", help="persist a registry default to "
                           "<registry>/config.yaml")
    st.add_argument("key")
    st.add_argument("value")
    s.set_defaults(func=cmd_config)

    s = sub.add_parser("ui", help="local web hub (run list, run detail, steering)")
    s.add_argument("--port", type=int, help="defaults to a free ephemeral port")
    s.add_argument("--bind", default="127.0.0.1")
    s.add_argument("--allow-non-loopback-bind", action="store_true",
                   default=False,
                   help="required to bind anything other than loopback -- "
                        "the hub has no authentication of its own, so a "
                        "non-loopback bind is refused without this")
    s.set_defaults(func=cmd_ui)

    return p


def _start_callbacks_process(args) -> None:
    """Every command looks, between parsing and running, whether the process
    of the run callbacks has to be started: a live registration and a free lock.
    With nothing registered that is one directory check. The look changes neither
    the command's output nor its exit code, so it fails in silence."""
    args.callbacks_process = None
    with contextlib.suppress(Exception):
        store = callbacks_store.Store()
        if store.any_registrations():
            from . import callbacks_process
            args.callbacks_process = callbacks_process.ensure_process(store)


def _check_run_id(args) -> None:
    """A run id names a directory below the registry's (`SPEC.md` §3.2): one that
    is absolute or has a `..` component ends the command before a path is opened."""
    run_id = getattr(args, "run_id", None)
    # `on-event` refuses every such name itself (`_on_event_run`, exit 3), and
    # names no argument: what it was given can be part of an unquoted command
    if run_id is None or args.command in _UNSHOWN_LEFTOVERS:
        return
    if os.path.isabs(run_id) or ".." in run_id.split("/"):
        die(2, f"run id {run_id!r} is refused: it is absolute or has a `..` component")


def main() -> None:
    parser = build_parser()
    args, extras = parser.parse_known_args(_preprocess_logs_argv(sys.argv[1:]))
    if extras:
        # #182: an affected subcommand gets one chance to fold a leftover
        # token back into its own still-unfilled nargs="?" positional
        # (_place_leftover_positional) instead of failing here; every other
        # command gets argparse's own generic error, unchanged.
        fields = _LEFTOVER_POSITIONAL_FIELDS.get(args.command)
        if fields is None:
            parser.error("unrecognized arguments: %s" % " ".join(extras))
        _place_leftover_positional(args.command, extras, args, fields)
    _check_run_id(args)  # before anything of a run is looked at
    label_prefix()  # an invalid setting ends every command, before it does anything
    _check_correlation_env()  # so does an invalid correlation id
    _check_principal_env()  # and an invalid principal
    _start_callbacks_process(args)
    args.func(args)


if __name__ == "__main__":
    main()
