"""The uid boundary: an iteration cannot signal its own supervisor (#48).

`container/entrypoint.sh` ends in `exec ralphd-engine`, so the engine is the
container's PID 1 with the argv `ralphd-engine`. Until v0.7 the image also
ended in `USER agent` -- the *same* uid iterations run as -- so a
`pkill -f ralphd-engine` typed inside a task iteration was both a match and
permitted, and it ended a 9h36m run. Requirement I closes that structurally:
`A1`'s prompt rule asks an agent not to do it, and an instruction
demonstrably does not stop one.

## The route taken, and why

The engine now starts as **root** and immediately makes itself unsignalable by
the agent while keeping the agent's *file* identity:

    setresgid(0, agent_gid, 0)      # real+saved root, effective agent
    setresuid(0, agent_uid, 0)

and every child it spawns for an iteration is dropped **all the way** to the
agent uid (`user=`/`group=` on `Popen`, which `setreuid(uid, uid)`s the child
and therefore moves its saved uid too -- no half-dropped child that could
climb back).

Two kernel rules make that the whole mechanism:

* `kill(2)` permission is decided by the *real or saved* uid of the target:
  "the real or effective user ID of the sending process must equal the real
  user ID or saved set-user-ID of the target". The engine's real and saved
  uid are 0, so no process running as `agent` can signal it -- by pid, by
  process group, or by any `pkill`/`killall` pattern. `ptrace` follows the
  same rule.
* File *ownership* is decided by the effective uid. The engine's effective
  uid stays `agent`, so every file it creates under the run dir, the
  workspace and `$HOME` is owned by exactly the uid that owned it in v0.6.
  This is the reason the route is cheap: nothing about ownership,
  the `$HOME` config overlay, the credential files pi must read, or the git
  identity used for commits changes at all.

The alternative (engine as a *third* uid, e.g. 1001) forces the opposite
trade: either the engine can no longer spawn pi as `agent` -- an unprivileged
process cannot change uid -- or every file it writes into the host-mounted run
dir stops being owned by the host user. PID-namespace isolation per iteration
(SPEC 15) remains the general fix and is still deferred; it buys the ability to
tell "stop this iteration" from "the container is being torn down", which the
uid boundary does not, and it is not needed to stop the signal.

## Degrading instead of failing

Separation needs the engine to start as root, which is true of
`container/Dockerfile` and of nothing else: the test suite runs the engine as
an ordinary user, and an operator can always `docker run --user 1000`. Every
function here is therefore a no-op in that case, with one warning logged --
the engine runs exactly as it did in v0.6 (same uid as its agent, signalable)
rather than refusing to start. `separated()` is the one predicate that says
which of the two is in force, so no caller has to re-derive it from
`os.getresuid()`.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import pwd
import shutil
import stat
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

log = logging.getLogger("ralphd.privsep")

# The name of the account iterations run as. Overridable because a *derived*
# job image (`ralphctl start --base`) inherits whatever uid 1000 is called in
# the operator's own base image; resolution falls back to uid 1000 by number,
# so an unnamed or differently-named account still works.
AGENT_USER_ENV = "RALPHD_AGENT_USER"
DEFAULT_AGENT_USER = "agent"
DEFAULT_AGENT_UID = 1000


@dataclass(frozen=True)
class AgentIdentity:
    """The identity iterations run as: name, uid, gid."""

    name: str
    uid: int
    gid: int


def agent_identity() -> AgentIdentity | None:
    """Resolve the account iterations run as, or None if there is none.

    By name first (`$RALPHD_AGENT_USER`, default `agent`), then by uid 1000,
    which is the uid every ralphd image owes the CLI whatever the account is
    called. Root is never a valid answer: it would make the boundary a no-op
    in the one direction that matters.
    """
    name = os.environ.get(AGENT_USER_ENV) or DEFAULT_AGENT_USER
    for lookup in (lambda: pwd.getpwnam(name), lambda: pwd.getpwuid(DEFAULT_AGENT_UID)):
        try:
            pw = lookup()
        except KeyError:
            continue
        if pw.pw_uid == 0:
            continue
        return AgentIdentity(pw.pw_name, pw.pw_uid, pw.pw_gid)
    return None


def separated() -> bool:
    """True when the engine holds a real uid the agent cannot signal.

    The shape `separate_engine_identity()` establishes: real and saved uid 0
    (so `kill(2)` from the agent uid is EPERM), effective uid the agent's (so
    file ownership is unchanged). Read from the live process credentials
    rather than from a flag set at startup, so it cannot claim a boundary the
    kernel is not actually enforcing.
    """
    agent = agent_identity()
    if agent is None:
        return False
    ruid, euid, suid = os.getresuid()
    return ruid == 0 and suid == 0 and euid == agent.uid


def separate_engine_identity() -> AgentIdentity | None:
    """Drop the engine's *effective* identity to the agent's, keeping root
    real and saved. Called once, before anything else in the engine runs.

    Returns the identity now in effect, or None when separation is not
    available (not started as root, or no agent account) -- in which case the
    engine keeps running with the pre-v0.7 arrangement and says so.
    """
    if os.getuid() != 0:
        log.warning("engine is not root (uid %d): no uid boundary -- an "
                    "iteration running as this uid can signal this process "
                    "(#48)", os.getuid())
        return None
    agent = agent_identity()
    if agent is None:
        log.warning("no agent account to drop to (%s / uid %d): no uid "
                    "boundary (#48)", os.environ.get(AGENT_USER_ENV)
                    or DEFAULT_AGENT_USER, DEFAULT_AGENT_UID)
        return None
    # Supplementary groups are taken now, as root, and inherited by every
    # child: the child's own drop runs unprivileged and cannot call
    # setgroups() itself, and leaving root's group set in place would hand
    # each iteration group 0.
    #
    # `initgroups()` alone is wrong here, because it *replaces* the list with
    # what /etc/group says about `agent.name` -- and the groups that matter
    # most are the ones /etc/group has never heard of. `--allow-docker` mounts
    # the host's docker socket and adds the host's docker gid to the container
    # with `--group-add`; that gid has no /etc/group entry inside the image, so
    # initgroups() discards it and every iteration gets "permission denied
    # while trying to connect to the docker API", which for a job whose whole
    # toolchain is sibling containers means it can build and test nothing at
    # all. An inherited supplementary group is an explicit operator grant made
    # at `docker run` time, so it is kept; group 0 is the one thing dropped,
    # because that is the privilege this boundary exists to remove.
    granted = {g for g in os.getgroups() if g != 0}
    os.initgroups(agent.name, agent.gid)
    keep = sorted(granted | {g for g in os.getgroups() if g != 0})
    if keep != sorted(os.getgroups()):
        os.setgroups(keep)
    if granted - {agent.gid}:
        log.info("keeping operator-granted supplementary group(s) %s across "
                 "the uid drop (e.g. --allow-docker's docker gid, which has no "
                 "/etc/group entry in the image)",
                 ",".join(str(g) for g in sorted(granted - {agent.gid})))
    # gid before uid: after the uid drop the gid can no longer be changed.
    os.setresgid(0, agent.gid, 0)
    os.setresuid(0, agent.uid, 0)
    log.info("uid boundary active: engine real/saved uid 0, effective uid %d "
             "(%s); iterations run as %d:%d and cannot signal this process",
             agent.uid, agent.name, agent.uid, agent.gid)
    return agent


def agent_child_kwargs() -> dict:
    """`Popen`/`create_subprocess_*` kwargs that run a child as the agent.

    Empty when there is no boundary, so an unprivileged engine spawns
    iterations exactly as it always did. Under the boundary this is a
    *complete* drop: CPython's `user=`/`group=` do `setreuid(uid, uid)` /
    `setregid(gid, gid)` in the forked child, which moves the saved ids too,
    so an iteration cannot regain the engine's real uid and cannot signal it.
    No privilege is needed for that (each target id equals the child's
    inherited effective id), so the engine never has to raise its own
    effective uid back to 0 -- there is no window in which it would create
    root-owned files in the run dir.
    """
    if not separated():
        return {}
    agent = agent_identity()
    assert agent is not None  # separated() is False without one
    return {"user": agent.uid, "group": agent.gid}


# --------------------------------------------------------------------------
# Task 003 (requirement A, #201): a purely container-internal,
# never-bind-mounted defense-in-depth copy of the control credential (and
# the optional API token).
#
# `cli.main.control_creds_dir` (the HOST side) fixes the actual leak --
# `.control-token`/`.api-token` are no longer written anywhere this module
# bind-mounts into a container at all, so a fully dropped agent child has
# no container-namespace path to either value. Nothing in THIS engine ever
# reads the copy below back (`engine.config.JobConfig.load()` reads the
# same `RALPHD_CONTROL_TOKEN`/`RALPHD_API_TOKEN` env vars directly, once,
# into memory), so this directory's only job is to give the boundary
# something concrete to fail against, on the layout `start` actually
# builds: a directory that is root-owned with a root-owned parent, entirely
# inside this container's own writable layer -- deliberately NOT a
# subdirectory of a host bind mount (`/run/ralphd`, `/config`, or the
# `run-secrets` mount `_bind_run_secrets_mount` builds), where chowning it
# root-owned from inside the container would ALSO chown the *host* file --
# there is no user-namespace remap here, so uid 0 in the container is real
# uid 0 on the host too -- locking the operator's own plain host user out
# of the path it separately needs to keep reading. That mount-overrides-
# intent trap is requirement C's own cautionary tale
# (`petitions.key_store_dir`'s docstring); this directory is never mounted
# at all, so it cannot fall into it.
CONTROL_CREDENTIALS_DIR = Path(os.environ.get(
    "RALPHD_CONTROL_CREDENTIALS_DIR", "/var/lib/ralphd/control"))


def provision_control_credentials() -> None:
    """Write `.control-token`/`.api-token` (whichever `RALPHD_*` env var is
    set) into `CONTROL_CREDENTIALS_DIR`, root-owned 0700 with a root-owned
    parent, entirely inside this container's own filesystem layer.

    Task 019 (STEER 002's generalised rule) confirmed the rest of that
    chain too, not merely the immediate parent: every ancestor of
    `CONTROL_CREDENTIALS_DIR` from the container root down --
    `/var/lib/ralphd`, `/var/lib`, `/var`, `/` -- measures root:root mode
    0755 live (via `docker exec` as root,
    `tests/test_control_plane_auth_docker.py`) and is unreachable by a
    dropped agent-uid child's `os.mkdir`/`os.chmod`/`os.rename` attempts
    against any of them. Every ancestor lies outside every agent-writable
    path, so the rename-a-directory-entry attack that rejected task 004's
    first attempt has no foothold here.

    Three of those four (`/var/lib`, `/var`, `/`) are base-image
    directories no ralphd code creates or chowns. `/var/lib/ralphd` is not:
    it exists in neither `python:3.12-slim-bookworm` nor the job image
    built from it, and is created at runtime, root-owned, by one of two
    creators -- the docker daemon materialising the `record`/`run-secrets`
    bind-mount points beneath it (0755, on the layout `ralphctl start`
    actually builds, before this function ever runs), or the
    `mkdir(parents=True)` below when neither mount is present. In that
    second case its mode is whatever `0o777 & ~umask` gives: 0755 at the
    umask the engine actually inherits in the job container (measured
    0022), but 0777 under `umask 000` -- a world-writable ancestor of this
    0700 directory. That residual is measured and pinned by the same docker
    module; closing it means setting the created parent's mode explicitly
    here (a product change task 019 proposes rather than makes), not
    reading this chain as protected by the image.

    Must be called before `separate_engine_identity()` -- while the process
    is still literally root (real, effective AND saved all 0), so the
    mkdir/chmod/write below need no privilege beyond what the process
    already holds and there is no window in which an unprivileged caller
    could race the write. A no-op when not running as root (the test
    suite's unprivileged engine, or `docker run --user 1000`): the
    documented degrade, not a second code path -- there is no boundary for
    this directory to be a defense IN DEPTH of, so skipping it changes
    nothing an unprivileged engine could not already see by reading its own
    (unelevated) `os.environ`.
    """
    if os.getuid() != 0:
        return
    CONTROL_CREDENTIALS_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(CONTROL_CREDENTIALS_DIR, 0o700)
    for env_name, file_name in (("RALPHD_CONTROL_TOKEN", ".control-token"),
                                 ("RALPHD_API_TOKEN", ".api-token")):
        value = os.environ.get(env_name)
        path = CONTROL_CREDENTIALS_DIR / file_name
        if value:
            path.write_text(value)
            os.chmod(path, 0o600)
        elif path.exists():
            path.unlink()


# --------------------------------------------------------------------------
# Task 105 (#60 requirement D): the authoritative task record, root-owned.
#
# `agent_child_kwargs()` above is one-directional -- it drops a *child*
# process (`pi`) all the way to the agent uid so an iteration can never climb
# back to root. The task record needs the opposite move made safely: the
# engine itself (already living at effective uid = agent, per
# `separate_engine_identity()`) has to write one specific file as *root* so
# that no process running at the agent uid -- including the very iteration
# whose status the file records -- can open it for writing afterwards. The
# engine's real and saved uid are already 0 (that is what `separated()`
# means), so raising the effective uid back to 0 for the duration of one
# write and dropping it again needs no privilege it does not already hold;
# there is no window in which an *iteration* gains anything, because the
# raise and the drop happen entirely inside the engine's own process, never
# crossing a fork.

_write_root_owned_json_warned = False

# H.2: the one lock and depth counter every `root_for_write()` window shares
# (see its body). `_window_depth` is only ever touched while `_window_lock`
# is held.
_window_lock = threading.RLock()
_window_depth = 0
# The agent uid the outermost open window restores on exit.
_window_restore_uid = -1


@contextlib.contextmanager
def root_for_write() -> Iterator[bool]:
    """Momentarily raise the engine's effective uid back to root, then drop
    it back to the agent's, for exactly the duration of one write.

    Yields `True` when the raise (and the guaranteed restore in `finally`)
    actually happened, `False` when there is no boundary to raise into
    (`separated()` is `False` -- an unprivileged engine, or no agent account)
    -- callers use the yielded flag to decide whether to log the documented
    degrade, never to skip the write itself: the file still gets written
    either way, just not root-owned when there was never a boundary raising
    it above the agent's own uid in the first place.

    Named for its first caller, but the window is not write-only: v0.19
    requirement E.4 reads one file through it too
    (`petitions._read_stored_key`, the per-run MAC key this module's own
    `write_root_owned_json` shape made root-owned 0600 in the first place --
    a file the engine's EFFECTIVE uid cannot open either, which is the whole
    reason the read has to borrow the same raise).
    """
    global _window_depth, _window_restore_uid
    # H.2: the effective uid is one value for the whole process, so a window
    # is a process-wide critical section. The re-entrant lock makes windows
    # on different threads run one after another (the second thread waits
    # for the first one's restore before it raises), and the depth counter
    # makes a window nested on the same thread restore the agent uid only at
    # the OUTERMOST exit -- an inner exit used to drop the uid out from under
    # the body that was still open. Nothing here widens who may be root: the
    # raise still happens only inside the engine process, never across a
    # fork, and the agent uid is restored the moment the last window closes.
    #
    # The separation check runs only AFTER the lock is held, and only for
    # the outermost window. `separated()` reads the live credentials, and
    # while any window is open the effective uid is 0, so it answers False:
    # checked before the lock, a second thread would skip the wait and run
    # its body unraised (then see the agent uid once the first window
    # closed), and a nested window would report `elevated=False`. Under the
    # lock at depth 0 no window is open, so the check sees the true resting
    # credentials; at depth > 0 this thread already holds the raise.
    with _window_lock:
        if _window_depth == 0:
            if not separated():
                raised = False
            else:
                agent = agent_identity()
                assert agent is not None  # separated() is False without one
                os.setresuid(0, 0, 0)
                _window_restore_uid = agent.uid
                raised = True
        else:
            raised = True  # nested inside this thread's open raised window
        if raised:
            _window_depth += 1
            try:
                yield True
            finally:
                _window_depth -= 1
                if _window_depth == 0:
                    os.setresuid(0, _window_restore_uid, 0)
            return
    # The documented degrade (no boundary): nothing is raised, so nothing
    # needs serialising, and the body runs outside the lock as it always did.
    yield False


def write_root_owned_json(path: Path, obj: Any) -> None:
    """Atomically write `obj` as JSON to `path`, root-owned when the uid
    boundary is in force -- this is the one write task 105 asks to be
    unreachable by the agent uid, so that hand-editing a live run's task
    record from inside a job container is no longer possible; `ralphctl
    steer` (a host-side channel) is the replacement for anything an operator
    used to do by hand-editing `tasks.json`.

    Degrades to an ordinary agent-owned write, with exactly one warning
    logged per process (never a second code path, never a hard failure), when
    there is no boundary to raise into (`privsep.separated()` is `False` --
    the test suite's own unprivileged engine, or `docker run --user 1000`
    with no root start). Self-contained (its own tmp-write + rename, not a
    call back into `engine.state.atomic_write_json`) so this module keeps no
    import edge onto `engine.state` -- the uid boundary is meant to be
    reasoned about on its own.
    """
    global _write_root_owned_json_warned
    tmp = path.with_suffix(path.suffix + ".tmp")
    text = json.dumps(obj, indent=2) + "\n"
    with root_for_write() as elevated:
        if not elevated and not _write_root_owned_json_warned:
            log.warning(
                "no uid boundary: %s is being written owned by the agent's "
                "own uid, not root (#60) -- this is the documented degrade "
                "(privsep.separated() is False here), not a second code path",
                path)
            _write_root_owned_json_warned = True
        tmp.write_text(text)
        os.replace(tmp, path)
        os.chmod(path, 0o644)


# --------------------------------------------------------------------------
# Task 004 (requirement B, #202): the authoritative task record, unreplaceable
# at the agent uid -- not merely root-owned (`write_root_owned_json` above
# already made the FILE that), but living in a directory the agent cannot
# write into either. `write_root_owned_json`'s own reproduction is exactly
# this gap: the file is root-owned 0644, but its directory
# (`run.root`, bind-mounted agent-owned) is not, so a dropped child cannot
# open the file for writing but CAN `os.replace()` a whole substituted
# document onto its path -- a directory-entry operation, gated by the
# PARENT's permissions, never the target's own.
#
# Unlike `CONTROL_CREDENTIALS_DIR` above (deliberately never bind-mounted,
# because a credential need not survive a container's death), the task
# record MUST survive a `resume`'s fresh container -- so it cannot live
# purely in this container's own writable layer either.
#
# ## Why a subdirectory of the run dir is NOT enough (this task's first
# ## attempt, and its rejection)
#
# Attempt 1 put the record in `PROTECTED_TASKS_DIRNAME` INSIDE the
# bind-mounted run dir, root-owned 0700, re-asserted on every write. That
# still failed B.1's "including every ancestor entry on the path, not only
# the file": the run root itself is agent-owned (it has to be -- the agent
# writes notes.md, artifacts and the whole iteration record into it), so a
# fully dropped child could `os.rename('.tasks-protected', ...)`, drop its
# OWN `.tasks-protected/tasks.json` in its place, and the engine's next
# `read_tasks()` returned that substituted document. Re-asserting
# protection on every WRITE cannot close that: a read between two writes
# resolves the name the attacker now owns. And no permission bit can
# separate the engine from the agent inside the run dir either -- the
# engine's EFFECTIVE uid *is* the agent's (that is what
# `separate_engine_identity` establishes), so any directory the agent
# cannot write to is one the engine cannot write to unelevated.
#
# ## Where the record lives instead
#
# `TASK_RECORD_DIR` -- a directory `ralphctl start`/`resume` bind-mount
# from the HOST (`cli.main.task_record_dir()`, under the run's own config
# dir, so it survives a `resume`'s fresh container and `ralphctl rm`
# removes it with the rest of the run's state) at a container path whose
# every ancestor is root-owned and agent-unwritable in the container's own
# namespace: `/var/lib/ralphd/record`, parented by the same root-owned
# `/var/lib/ralphd` that already parents `CONTROL_CREDENTIALS_DIR` and the
# run-secrets mount. The engine chowns/chmods the mount point itself
# root-owned 0700 (it is genuinely root here -- no user-namespace remap, so
# a `chown` from inside the container changes the HOST inode's ownership
# too, the same fact that made `tasks.json` root-owned before this task).
#
# So there is no directory entry on the authoritative path that a dropped
# child may modify: not the file, not its directory, and not one ancestor
# above it. It is also not aliased by any agent-writable path -- the host
# directory behind the mount lives under `config_root()`, which is
# bind-mounted READ-ONLY at `/config`, never under the run dir.
#
# The run-dir location stays in the code for exactly two jobs: the
# documented degrade (no mount at all -- a job started by a `ralphctl` that
# predates this task, or the test suite's own unprivileged engine), and the
# one-shot `migrate_task_record()` that lifts a pre-existing run's record
# out of it on the first start/resume under this build.
PROTECTED_TASKS_DIRNAME = ".tasks-protected"
TASK_RECORD_FILENAME = "tasks.json"
TASK_RECORD_DIR_ENV = "RALPHD_TASK_RECORD_DIR"
DEFAULT_TASK_RECORD_DIR = Path("/var/lib/ralphd/record")


def task_record_dir() -> Path | None:
    """The mounted, ancestor-protected directory holding the authoritative
    task record, or None when this container has none.

    Never created here, and that is deliberate: the directory exists only
    because `ralphctl start`/`resume` bind-mounted a host directory onto
    it, so "it exists" and "the record survives this container's death"
    are the same fact. Creating it ourselves would silently produce a
    record that lives in the container's own writable layer and vanishes
    at the next `resume` -- worse than the honest degrade below.
    Correspondingly the agent cannot conjure it either: `/var/lib/ralphd`
    is root-owned 0755, so no path under it can be created at the agent
    uid.

    `$RALPHD_TASK_RECORD_DIR` overrides the container path (the docker-tier
    tests' own seam, and an operator's escape hatch), exactly as
    `$RALPHD_RUN_SECRETS_DIR` does for the MAC key store.
    """
    override = os.environ.get(TASK_RECORD_DIR_ENV)
    candidate = Path(override) if override else DEFAULT_TASK_RECORD_DIR
    try:
        # `is_dir()` needs only `x` on the parent, which is 0755 root-owned
        # -- it answers truthfully even once this directory is 0700 root.
        return candidate if candidate.is_dir() else None
    except OSError:  # pragma: no cover - unreadable ancestor
        return None


def protected_tasks_dir(run_root: Path | str) -> Path:
    """THE directory the authoritative task record lives in: the mounted,
    ancestor-protected `task_record_dir()` when there is one, else the
    pre-mount run-dir location (the documented degrade -- see the module
    comment above). Every reader and writer of the record resolves it
    through this one function, so the two can never disagree."""
    d = task_record_dir()
    return d if d is not None else legacy_protected_tasks_dir(run_root)


def legacy_protected_tasks_dir(run_root: Path | str) -> Path:
    """Where this task's own first attempt put the record: inside the
    bind-mounted, agent-owned run dir. Read by `migrate_task_record()`,
    and still the write target when no mount exists at all."""
    return Path(run_root) / PROTECTED_TASKS_DIRNAME


_ABSENT = object()


def _record_presence(path: Path) -> bool | None:
    """Whether a record file is at `path`: True, False when it is KNOWN to be
    absent (the path, or a directory on it, does not exist), None when it
    cannot be told (any other error, such as an unreadable directory)."""
    try:
        os.stat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    return True


def _read_legacy_record(path: Path) -> Any:
    """The parsed run-dir record at `path`; `_ABSENT` only when it is known
    not to exist; None when it exists but cannot be read or parsed."""
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return _ABSENT
    except (OSError, ValueError):
        return None


def migrate_task_record(run) -> None:
    """Lift an existing run's authoritative record into
    `task_record_dir()`, once, at engine startup -- BEFORE the API is
    listening and before any iteration has been spawned, so no agent-uid
    process is alive while the two locations both exist.

    Three run dirs reach this: one whose record is still in the run-dir
    `PROTECTED_TASKS_DIRNAME` (started under this task's first attempt),
    one whose record is still the plain agent-owned `tasks.json` at the run
    root (started before this task at all -- task 105's layout), and a
    fresh one with no record yet (the overwhelmingly common case, a no-op).
    The migrated-from copy is REMOVED rather than left beside the
    authoritative one, so nothing can later read a stale record from a
    location the agent controls; the run-root `tasks.json` is not removed
    but rewritten as the agent-readable view copy every write refreshes.

    Because this runs exactly once per process start and every later read
    goes straight to `task_record_dir()`, the read path itself needs no
    fallback onto an agent-writable location -- the window in which a
    planted `.tasks-protected/tasks.json` could be believed is closed by
    construction rather than by ordering luck.

    Review cure (requirement B.5, #202's second hole): the paragraph above
    was true only for the branch that actually WRITES here -- a fresh
    migration protects `record_dir` as a side effect of `write_protected_
    tasks_json()` -> `_ensure_protected_tasks_dir()`. The far more common
    case, an already-migrated record (every RESUME, and every iteration of
    a run started under this build), took neither branch: `doc` stayed
    `None` and this function returned having asserted nothing about the
    directory's own ownership. That is a real window, on both starts this
    function has to cover:

    - **Resume of an existing record.** `release_protected_tasks_dir()`
      hands `record_dir` back to the agent's own uid at the PRIOR
      shutdown (mode 0755, so an unprivileged `ralphctl rm` can still
      remove it) -- so a resumed container begins with this directory
      agent-owned again, and nothing re-chowns it until the engine's own
      NEXT authoritative write, which is not this function and does not
      happen on the resume path itself. A plan-review hat child (a real
      agent-uid child, `agent_child_kwargs()`) spawned before that next
      write runs while the directory is still agent-writable, and can
      rename it aside and plant a substituted document
      (`tests/test_review_resume_boundary.py`).
    - **Fresh start, nothing to migrate yet.** The mount as `ralphctl
      start` builds it is agent-owned (mode 0700 only, never chowned
      root) until the very first write -- which does not land until
      AFTER the planner hat, itself a real agent-uid child, has already
      run and returned its plan. The same window exists here, one level
      earlier.

    H.3: the migration reads the authoritative record, never the view in its
    place. An unreadable legacy directory (a `record_write` fault leaves it
    so) is repaired before the read, and the agent-readable view seeds an
    empty mount only when the legacy record is known to be absent (its
    directory or file does not exist). A record that exists but cannot be
    read, does not parse, or is not a task record (no `tasks` list) is not
    absent: it leaves the mount unseeded and the legacy directory in place.
    A legacy repair that fails leaves the mount unseeded even when the
    record behind it is still readable (a mode-0100 directory): neither the
    legacy record nor the view seeds it, and the view is not refreshed.
    A mount whose own record cannot be ruled out (an unreadable mount
    directory that the repair could not fix) is never overwritten.

    Task 020: every one of those unseeded outcomes is a blocked migration,
    and it raises `RecordWriteFault` without touching either copy: the
    engine's startup (`engine.main.amain()`) ends the run `aborted` with
    fault class `record_write` before any hat runs, so no planner can write
    a replacement plan into the empty mount. The legacy directory is removed
    only once the mounted record is committed and verified -- it reads back
    as exactly the legacy record (or the legacy record is known absent); a
    legacy record that differs from the mounted one, or cannot be read, is
    kept.

    Both are closed the same way: whenever this function is not itself
    about to perform the migrating write (which already protects the
    directory), it re-protects `record_dir` directly before returning --
    still before the API listens and before any hat or iteration child
    exists, so no agent-uid process is ever alive while the directory is
    agent-writable.
    """
    record_dir = task_record_dir()
    if record_dir is None:
        # Degrade: nothing to migrate into. H.3: still re-assert the
        # run-dir record directory, when there is one, before anything reads
        # it -- a `record_write` fault may have left it unusable, and resume
        # continues from the record inside it.
        # H.3: a directory that cannot be re-asserted ends the start with the
        # same resumable `record_write` fault a mounted start's denied repair
        # does -- never a bare PermissionError out of startup. Nothing but the
        # directory's own owner and mode is touched, so the committed record
        # and the public view stay as they are and a later start whose repair
        # succeeds loads that record.
        # Every inspection of the directory is inside the fault handler:
        # a directory that cannot even be looked at (its `lstat` or `stat`
        # denied) is not one this start can re-assert either. Only a
        # directory KNOWN to be absent (nothing to re-assert: a fresh run)
        # or known not to be a directory starts without the repair; the
        # repair is then confirmed by the directory reading back as one.
        legacy_dir = legacy_protected_tasks_dir(run.root)
        try:
            st = os.lstat(legacy_dir)
        except (FileNotFoundError, NotADirectoryError):
            return
        except OSError:
            st = None
        if st is not None and not stat.S_ISDIR(st.st_mode):
            return
        try:
            _reassert_or_restore(legacy_dir)
        except OSError as exc:
            log.error("could not repair the task record dir %s: %r",
                      legacy_dir, exc)
            raise RecordWriteFault(
                legacy_dir / TASK_RECORD_FILENAME, exc, message=(
                    f"the task record directory {legacy_dir} could not be "
                    f"re-asserted at startup: {exc!r}")) from exc
        return
    target = record_dir / TASK_RECORD_FILENAME
    legacy_dir = legacy_protected_tasks_dir(run.root)
    sources = (legacy_dir / TASK_RECORD_FILENAME,
               Path(run.root) / TASK_RECORD_FILENAME)
    doc: Any = None
    # H.3: an authoritative record that a `record_write` fault left behind an
    # unreadable legacy directory is repaired BEFORE it is read, and the
    # public view seeds the mount only when the authoritative source is KNOWN
    # to be absent -- never when it merely could not be read. The view is the
    # agent's copy and may be stale: seeding from it would restore a deferral
    # the committed record had already released.
    # A repair that FAILS leaves the mount unseeded whatever the legacy
    # directory still lets this process read: a directory the repair could
    # not re-assert (mode 0100, say: searchable, its record still readable)
    # is not a source this start can vouch for, so neither it nor the view
    # seeds the mount, and the view is not refreshed. A later start whose
    # repair succeeds lifts the record then.
    repair_failed = False
    # What each record directory had when this start first re-asserted it:
    # the mount can be re-asserted twice in one start (repaired before an
    # unsearchable record is looked at again, then re-asserted below), and a
    # failed second re-assertion puts back these, not the first one's result.
    originals: dict[Path, os.stat_result] = {}
    try:
        if legacy_dir.is_dir() and not legacy_dir.is_symlink():
            _reassert_record_dir(legacy_dir, originals)
    except OSError as exc:
        repair_failed = True
        log.error("could not repair the legacy task record dir %s: %r",
                  legacy_dir, exc)
    unseeded = False
    with _startup_window(target, originals):
        present = _record_presence(target)
    if present is None:
        # The mount itself cannot be inspected (a fault left it unreadable):
        # repair it, then look again. A record that still cannot be ruled
        # out is never overwritten by a migration.
        # The repair runs in a window of its OWN, never nested inside the
        # look above: `_reassert_or_restore` then owns the window's closing
        # drop, so a drop refused after the repair landed is a failed
        # re-assertion it puts back and re-drops (nested, the drop belonged
        # to the outer window and its refusal escaped with the directory
        # left root-owned). A failed re-assertion of the mount ends the
        # start with the named fault, exactly as the resume branch below
        # does: the directory has its original metadata back, and neither
        # copy has been touched.
        try:
            _reassert_record_dir(record_dir, originals)
        except OSError as exc:
            log.error("could not repair the task record dir %s: %r",
                      record_dir, exc)
            raise RecordWriteFault(target, exc, message=(
                f"the task record directory {record_dir} could not be "
                f"re-asserted at startup: {exc!r}")) from exc
    with _startup_window(target, originals):
        if present is None:
            present = _record_presence(target)
        if present is None or (repair_failed and not present):
            unseeded = True
        elif not present:
            legacy = _read_legacy_record(sources[0])
            if legacy is _ABSENT:
                # Known absent: the run predates the protected record, so
                # the view is the only copy there is.
                try:
                    seed = json.loads(sources[1].read_text())
                except (OSError, ValueError):
                    seed = None
                if isinstance(seed, dict) and seed.get("tasks") is not None:
                    doc = seed
            elif (isinstance(legacy, dict)
                  and isinstance(legacy.get("tasks"), list)):
                doc = legacy
            else:
                # Present but unreadable, unparsable or not a task record:
                # not absent, so the view does not stand in for it.
                unseeded = True
    if unseeded and doc is None:
        # H.3 (task 020): a blocked migration ends this start. Startup does
        # not go on with an empty mount -- a planner would write a
        # replacement plan into it, and a later start would take that plan
        # for the migrated record. Neither copy is touched: the legacy
        # directory and the view stay exactly as they are, the mount stays
        # empty, and the caller (`engine.main.amain()`) ends the run
        # `aborted` with fault class `record_write`, before any hat runs.
        # `ralphctl resume` starts the migration again once the directory
        # can be repaired.
        log.error("the authoritative task record (%s or %s) could not be "
                  "read; the record mount stays unseeded rather than seeded "
                  "from the public view", target, sources[0])
        blocked = MigrationBlocked(
            f"the authoritative task record in {legacy_dir} could not be "
            f"migrated into {record_dir}"
            + (" (the legacy record directory could not be repaired)"
               if repair_failed else ""))
        raise RecordWriteFault(target, blocked, message=str(blocked))
    if doc is not None:
        # Outside the borrow above on purpose: `write_protected_tasks_json`
        # takes its own window (`root_for_write` is re-entrant since H.2, so
        # nesting would be safe too; this just keeps each window short).
        # This write already protects `record_dir`
        # itself (`_ensure_protected_tasks_dir`), so the `else` below is
        # deliberately skipped on this branch.
        write_protected_tasks_json(target, Path(run.root) / TASK_RECORD_FILENAME,
                                    doc)
        # H.3 (task 020): verify the committed copy before anything can
        # remove its source. A copy that does not read back as the document
        # just written is withdrawn, so the next start migrates again from
        # the untouched legacy record.
        with _startup_window(target):
            try:
                landed = json.loads(target.read_text())
            except (OSError, ValueError) as exc:
                landed = exc
            if landed != doc:
                with contextlib.suppress(OSError):
                    target.unlink()
                blocked = MigrationBlocked(
                    f"the migrated task record at {target} did not read "
                    f"back as written ({landed!r:.200})")
                raise RecordWriteFault(target, blocked, message=str(blocked))
        log.info("migrated the authoritative task record into %s", target)
    else:
        # Either the record is already migrated (the ordinary resume case)
        # or there is genuinely nothing to migrate yet (a truly fresh run)
        # -- either way nobody has asserted this directory's ownership in
        # THIS process yet, so do it now, unconditionally, before this
        # function returns and anything else gets a chance to run.
        # H.3: the repair a failed write's retry runs (owner and mode;
        # without a boundary, the mode alone), so a directory a
        # `record_write` fault left unusable is usable again on resume. A
        # directory that cannot be re-asserted ends the start the same way a
        # blocked migration does (task 020).
        try:
            _reassert_record_dir(record_dir, originals)
        except OSError as exc:
            raise RecordWriteFault(target, exc, message=(
                f"the task record directory {record_dir} could not be "
                f"re-asserted at startup: {exc!r}")) from exc
    if not legacy_dir.exists():
        return
    with _startup_window(target):
        # H.3 (task 020): the legacy directory is removed only when what it
        # holds is already safe in the mount -- its record is known absent,
        # or it reads as exactly the committed, verified mounted record.
        # A legacy record that cannot be read (a repair that failed), or
        # that differs from the mounted one, stays where it is.
        legacy = _read_legacy_record(sources[0])
        try:
            mounted = json.loads(target.read_text())
        except (OSError, ValueError):
            mounted = None
        if repair_failed or mounted is None or (
                legacy is not _ABSENT and legacy != mounted):
            log.warning("kept the legacy record dir %s: its record is not "
                        "known to match the mounted record at %s",
                        legacy_dir, target)
            return
        try:
            shutil.rmtree(legacy_dir)
        except OSError as exc:  # pragma: no cover - best effort
            log.warning("could not remove the superseded record dir %s: %r",
                        legacy_dir, exc)


@contextlib.contextmanager
def _startup_window(target: Path,
                    originals: dict[Path, os.stat_result] | None = None
                    ) -> Iterator[bool]:
    """A `root_for_write()` window of the startup migration whose closing
    drop back to the agent uid, when refused, ends the start with the named
    `record_write` fault instead of a bare `OSError` (H.3). The drop is
    re-applied first (`_restore_after_failed_drop`, nothing to put back:
    these windows only look, read or remove the superseded legacy copy), so
    the engine is back at the agent uid rather than left at root. A failure
    of the window's own body is raised unchanged -- unless the drop closing
    the window is refused while it propagates, which is the same refused
    drop and ends the start the same way.

    The raise that OPENS the window can be refused too (an EAGAIN from
    `setresuid`): the same fault. When `originals` is given -- the start's
    record of what each record directory had before this start's first
    re-assertion of it -- a refused raise or drop puts those directories
    back (`_put_back_directories`, in windows of their own once privilege
    is available again), so a start that ends on the fault after an earlier
    successful repair leaves them as it found them, not root-owned 0700."""
    body_failure: BaseException | None = None
    try:
        with root_for_write() as elevated:
            try:
                yield elevated
            except BaseException as exc:
                body_failure = exc
                raise
    except OSError as exc:
        if exc is body_failure:
            raise
        _restore_after_failed_drop(target.parent, None)
        if originals:
            _put_back_directories(originals)
        raise RecordWriteFault(target, exc, message=(
            f"the engine could not raise to, or drop back from, root around "
            f"reading the task record at {target} during startup: "
            f"{exc!r}")) from exc


class MigrationBlocked(OSError):
    """H.3 (task 020): the cause a blocked startup migration carries inside
    its `RecordWriteFault` -- the authoritative record could not be lifted
    into the record mount, and nothing was changed."""


def _reject_planted_entry(path: Path) -> None:
    """If something already sits at `path` and it is not a genuine
    directory -- a file precreated at this name, or (never followed,
    `lstat` does not dereference) a symlink planted there before the
    boundary could protect it -- discard it rather than trust or open
    through it. Never `Path.mkdir(exist_ok=True)`, whose own existence
    check follows a symlink's target and would silently accept one."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
        return
    if stat.S_ISDIR(st.st_mode):
        shutil.rmtree(path)
    else:
        path.unlink()


def _ensure_protected_tasks_dir(path: Path, *, elevated: bool) -> None:
    """Create `path` if missing, discarding anything planted at that name
    that is not a real directory, then (when `elevated`) pin it root-owned
    0700. Called at the top of every authoritative write -- see the module
    comment above for why this has to be unconditional, not merely
    creation-time.
    """
    _reject_planted_entry(path)
    path.mkdir(parents=True, exist_ok=True)
    if elevated:
        os.chown(path, 0, 0)
        os.chmod(path, 0o700)


class RecordWriteFault(BaseException):
    """H.3: the protected task record could not be written even after the
    directory's owner and mode were re-asserted and the write retried once.

    A `BaseException` on purpose (the precedent is the loop's own
    `_SpendCapSpent`): the record is the run's authoritative state, so no
    `except Exception`/`except OSError` between the write and `run_job()` may
    swallow the failure and carry on as if the plan had been saved.
    `run_job()` ends the run `aborted` with fault class `record_write`, a
    resumable infrastructure fault.
    """

    FAULT_CLASS = "record_write"

    def __init__(self, path: Path, cause: BaseException, *,
                 message: str | None = None) -> None:
        self.path = Path(path)
        self.cause = cause
        super().__init__(message or (
            f"the protected task record at {self.path} could not be "
            f"written after one repair and retry: {cause!r}"))


_record_commit = threading.local()


@contextlib.contextmanager
def on_record_commit(callback):
    """While active on THIS thread, `write_protected_tasks_json` calls
    `callback(rewritten)` at the last moment before the authoritative
    record is replaced: the new record's temp file is already written, and
    the `os.replace` that commits it is the next step -- nothing else runs
    between the call returning False and that replacement. The caller
    samples its clock there and may change the document being written (in
    place: the same object `write_protected_tasks_json` was handed) -- the
    moment this record commits, stamped into it. When `callback()` returns
    True the temp file is rewritten from the changed document and
    `callback(True)` is asked again, after that rewrite, at the new last
    moment before the same replacement; the replacement runs once a call
    returns False. So the change and the rest of the record commit together
    in ONE replacement (no interruption, failed retry or slow view refresh
    can leave the record holding the new content without the change, or
    the change without the content), and what the caller stamped is judged
    against the clock as it stands at the commit boundary itself, not
    before the rewrite that carried the stamp. `rewritten` is False on an
    attempt's first call and True after a rewrite this write made for it;
    the caller must return False once nothing it would stamp has changed,
    or the rewrites never end. Once a replacement of this write has landed,
    a repair-and-retry of the same write (its chmod or anything after
    failed) does not call `callback()` again: that content already stood,
    at the moment already stamped. Nests and restores the previous
    callback."""
    previous = getattr(_record_commit, "callback", None)
    _record_commit.callback = callback
    try:
        yield
    finally:
        _record_commit.callback = previous


def write_protected_tasks_json(protected_path: Path, view_path: Path,
                                obj: Any) -> None:
    """Write `obj` as JSON to `protected_path` -- the authoritative task
    record -- inside `_ensure_protected_tasks_dir`'s self-healing
    directory, root-owned 0600 under the uid boundary; then refresh the
    agent-readable VIEW copy at `view_path` (task 004, requirement B.3),
    root-owned 0644 exactly as `write_root_owned_json` left it before this
    task, for every reader that is not the engine itself:
    `ralphctl tasks`, the hub's task table, the worker/steer prompts, the
    steer hat's `context-read` tool. The engine's own reads
    (`RunDir.read_tasks_result`) never go through `view_path` -- only
    through `protected_path`, elevated the same way this write is.

    Both temp files are created fresh every call and both are
    `_reject_planted_entry`-checked -- B.2's "a precreated path or a
    symlink at the temp name cannot redirect the write": once the
    directory itself denies the agent write access at all, no name inside
    it -- predictable or not -- is a surface the agent can act on, and the
    one window that predates that protection (the very first write ever
    made into a directory an attacker got to before the engine did) is
    closed by `_ensure_protected_tasks_dir` discarding anything not a
    genuine directory before trusting it.
    Degrades to an ordinary, unprotected pair of writes (still two files,
    still atomic) when there is no boundary to raise into
    (`privsep.separated()` is False) -- the test suite's own unprivileged
    engine, exactly like `write_root_owned_json`'s documented degrade.
    """
    landed_before = getattr(_record_commit, "landed", None)
    _record_commit.landed = False   # no replacement of THIS write yet
    try:
        _write_protected_tasks_json(protected_path, view_path, obj)
    finally:
        _record_commit.landed = landed_before


def _write_protected_tasks_json(protected_path: Path, view_path: Path,
                                 obj: Any) -> None:
    try:
        _write_protected_once(protected_path, view_path, obj)
        return
    except PermissionError as first:
        log.warning("protected record write to %s met %r; re-asserting the "
                    "directory's owner and mode and retrying once",
                    protected_path, first)
        cause: PermissionError = first
    try:
        _repair_protected_tasks_dir(protected_path.parent)
        _write_protected_once(protected_path, view_path, obj)
    except PermissionError as second:
        raise RecordWriteFault(protected_path, second) from cause
    except OSError as second:
        # The repair itself failed (a chown the kernel refused): same fault.
        raise RecordWriteFault(protected_path, second) from cause


def write_protected_json(path: Path, obj: Any) -> None:
    """Replace `path`, a second record in the task record's directory,
    protected as the task record is: root-owned 0600 in that root-owned 0700
    directory under the uid boundary. It has no view copy. A write that stays
    refused after one repair is a `RecordWriteFault`, as for the task record."""
    def write() -> None:
        with root_for_write() as elevated:
            _ensure_protected_tasks_dir(path.parent, elevated=elevated)
            tmp = path.with_suffix(path.suffix + ".tmp")
            _reject_planted_entry(tmp)
            tmp.write_text(json.dumps(obj, indent=2) + "\n")
            os.chmod(tmp, 0o600 if elevated else 0o644)
            os.replace(tmp, path)

    try:
        write()
    except PermissionError:
        try:
            _repair_protected_tasks_dir(path.parent)
            write()
        except OSError as second:
            raise RecordWriteFault(path, second) from second


def _repair_protected_tasks_dir(path: Path) -> None:
    """Re-assert the record directory's owner and mode (root, 0700 under the
    uid boundary) -- the repair the one retry of a failed record write runs.
    Without a boundary there is no owner to assert; the directory is only
    made writable for the process's own uid."""
    with root_for_write() as elevated:
        # Recreates a missing or planted entry, then (elevated) chowns root
        # and chmods 0700 -- the same assertion every write starts with.
        _ensure_protected_tasks_dir(path, elevated=elevated)
        if not elevated:
            os.chmod(path, 0o700)


def _reassert_record_dir(path: Path,
                         originals: dict[Path, os.stat_result] | None = None
                         ) -> None:
    """The startup re-assertion of a record directory the migration reads or
    writes (the record mount, or the legacy run-directory one beside it):
    all or nothing for the directory's own metadata, exactly as
    `_reassert_or_restore` makes it for the no-mount start (H.3).

    A denied chmod after the chown landed (or the other way round) is put
    back on that directory in the same window before the failure is raised,
    so a start that ends on a `record_write` fault leaves the directory's
    owner, group and mode as it found them, mount or no mount -- unless the
    restore is itself refused on every pass (`_restore_dir_metadata`), which
    is logged and leaves what the failed step left. A directory
    that is absent, or an entry that is not a directory (a planted file or
    link), has no metadata to put back: the ordinary repair recreates it.

    `originals` is the start's own record of what each directory had when
    the start first re-asserted it (see `_reassert_or_restore`)."""
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        _repair_protected_tasks_dir(path)
        return
    except OSError:
        st = None   # uninspectable: _reassert_or_restore faults, untouched
    if st is not None and not stat.S_ISDIR(st.st_mode):
        _repair_protected_tasks_dir(path)
        return
    _reassert_or_restore(path, originals)


def _reassert_or_restore(path: Path,
                         originals: dict[Path, os.stat_result] | None = None
                         ) -> None:
    """The no-mount startup's re-assertion of the record directory, all or
    nothing for the directory's own metadata (H.3).

    The directory's owner, group and mode are read first, inside the same
    protected window the repair runs in; if the repair, or the check that it
    left a directory behind, then fails, whatever part of the change already
    landed (the chown to root before a denied chmod, the chmod before a
    verification stat that is refused) is put back on that same directory in
    that same window, and the original failure is raised. A directory that
    cannot be looked at is never changed at all. Restoring is best effort and
    only widens nothing: it re-applies what the directory had, never more.
    The record and the public view are not touched on any path.

    The window's own exit is part of the re-assertion too: when the drop
    back to the agent uid that closes it is refused (an EAGAIN from
    `setresuid`), the repair has landed but the re-assertion has still
    failed, so the directory is put back all the same -- under the raise
    the failed drop left held, which is then dropped again, or (when the
    agent uid is already back in effect) in a window of its own.

    One start can re-assert the same directory twice -- a record mount whose
    record could not be looked at is repaired before the look is retried,
    then re-asserted again before the start goes on. `originals` (one dict
    per start, keyed by directory) keeps what the directory had when the
    start FIRST re-asserted it, so a later re-assertion that fails puts back
    those original owner, group and mode, never the intermediate state an
    earlier, successful re-assertion of this same start left behind; a later
    re-assertion that cannot even look at the directory, or whose privilege
    raise is refused before it can, puts them back too before it raises. Without `originals` the directory gets back what this
    re-assertion found."""
    restore_to: os.stat_result | None = None
    elevated = False
    entered = False
    body_failure: BaseException | None = None
    try:
        with root_for_write() as elevated:
            entered = True
            try:
                before = os.lstat(path)
            except BaseException as exc:
                # Uninspectable: this re-assertion changes nothing. An
                # earlier re-assertion of this same start may have, and
                # that is put back.
                body_failure = exc
                restore_to = (originals or {}).get(path)
                if restore_to is not None:
                    _restore_dir_metadata(path, restore_to,
                                          elevated=elevated)
                raise
            restore_to = (before if originals is None
                          else originals.setdefault(path, before))
            try:
                _repair_protected_tasks_dir(path)
                if not stat.S_ISDIR(os.stat(path).st_mode):
                    raise NotADirectoryError(
                        20, "not a directory after its repair", str(path))
            except BaseException as exc:
                # Any failure, not only an OSError: whatever ended the
                # repair (an interrupt included), the directory gets back
                # what it had.
                body_failure = exc
                _restore_dir_metadata(path, restore_to, elevated=elevated)
                raise
    except BaseException as exc:
        if not entered:
            # The raise that opens the window was refused: this
            # re-assertion changed nothing, but an earlier one of this same
            # start may have (the repair that let the record be looked at).
            # Its directory gets back what the start found, in a fresh
            # window once privilege is available again.
            earlier = (originals or {}).get(path)
            if earlier is not None:
                _put_back_directories({path: earlier})
            raise
        if exc is body_failure or restore_to is None or not elevated:
            raise   # restored above, or nothing was ever changed
        # Only the window's exit raises here: the drop that closes it.
        _restore_after_failed_drop(
            path, None if body_failure is not None else restore_to)
        raise


def _restore_after_failed_drop(path: Path,
                               before: os.stat_result | None) -> None:
    """A raised window's closing drop to the agent uid was refused after a
    re-assertion changed `path` (H.3). Put the directory back to `before`
    (when given -- None: it was already put back inside the window) and
    leave the engine at the agent uid again, never at the root the refused
    drop left in effect: the uid boundary is restored, not widened.

    The refused drop leaves the credentials as they were (real, effective
    and saved uid 0), so the restore runs under that still-held raise and
    the drop is re-applied, up to `_RESTORE_PASSES` times; when the
    effective uid is already the agent's, the restore borrows an ordinary
    window of its own."""
    agent = agent_identity()
    with _window_lock:
        if (_window_depth == 0 and agent is not None
                and os.getresuid() == (0, 0, 0)):
            try:
                if before is not None:
                    _restore_dir_metadata(path, before, elevated=True)
            finally:
                _drop_to_agent_uid(agent.uid)
            return
    if before is not None:
        with root_for_write() as elevated:
            _restore_dir_metadata(path, before, elevated=elevated)


def _put_back_directories(originals: dict[Path, os.stat_result]) -> None:
    """Put each record directory in `originals` back to the owner, group and
    mode the start found it with, in a raised window of its own (H.3).

    For a start that ends on a `record_write` fault whose own window could
    not be opened or closed: the directory's earlier, successful
    re-assertion in this same start has landed, and nothing else is going to
    undo it. Each directory gets up to `_RESTORE_PASSES` attempts, never
    slept, so a raise or drop that is refused once is cured by the next one
    (privilege available again). An attempt that ends with the engine left at
    root -- the closing drop refused -- re-drops it (`_restore_after_failed_
    drop`), so this never ends with the effective uid raised. Best effort:
    the start's own fault is what the caller raises, and an unconfirmed
    restore is logged."""
    for path, before in originals.items():
        errors: list[OSError] = []
        for _ in range(_RESTORE_PASSES):
            try:
                with root_for_write() as elevated:
                    confirmed = _restore_dir_metadata(
                        path, before, elevated=elevated)
                if confirmed:
                    break
            except OSError as exc:
                errors.append(exc)
                try:
                    _restore_after_failed_drop(path, before)
                    break
                except OSError as again:
                    errors.append(again)
        else:
            log.error("could not put the record directory %s back to its "
                      "pre-start owner, group and mode: %r", path, errors)


def _drop_to_agent_uid(agent_uid: int) -> bool:
    """Re-apply the drop a raised window failed to make: effective uid back
    to the agent's, real and saved uid kept root. Immediate passes, never
    slept; returns whether the agent uid reads back in effect. Called with
    `_window_lock` held."""
    errors: list[OSError] = []
    for _ in range(_RESTORE_PASSES):
        try:
            os.setresuid(0, agent_uid, 0)
        except OSError as exc:
            errors.append(exc)
        if os.getresuid() == (0, agent_uid, 0):
            return True
    log.error("could not drop the engine's effective uid back to the agent "
              "uid %d after %d passes: %r", agent_uid, _RESTORE_PASSES,
              errors)
    return False


# How many passes `_restore_dir_metadata` makes at putting a failed
# re-assertion's directory back: each pass re-reads the directory and
# re-applies only what still differs, so a one-off refusal (an EAGAIN or
# EINTR from the kernel, a briefly busy filesystem) on one pass is cured by
# the next one. Immediate, never slept: the window stays as short as it was.
_RESTORE_PASSES = 3


def _restore_dir_metadata(path: Path, before: os.stat_result, *,
                          elevated: bool) -> bool:
    """Put `path`'s owner, group and mode back to `before`'s, changing only
    what no longer matches, and confirm it by reading the directory back.

    A pass whose chown or chmod (or the look at the directory that precedes
    them) is refused does not end the restore: up to `_RESTORE_PASSES`
    passes run, each re-reading the directory and re-applying only what
    still differs, until it reads back as `before`. When the directory
    cannot be looked at, both are re-applied: what it had is known, what it
    has is not. Returns whether the restore was confirmed; an unconfirmed
    one is logged, and the caller's own failure is what it raises."""
    owner = (before.st_uid, before.st_gid)
    mode = stat.S_IMODE(before.st_mode)
    errors: list[OSError] = []

    def look() -> os.stat_result | None:
        try:
            return os.lstat(path)
        except OSError as exc:
            errors.append(exc)
            return None

    def restored(now: os.stat_result | None) -> bool:
        return now is not None and stat.S_IMODE(now.st_mode) == mode and (
            not elevated or (now.st_uid, now.st_gid) == owner)

    for _ in range(_RESTORE_PASSES):
        now = look()
        if restored(now):
            return True
        chowned = False
        if elevated and (now is None or (now.st_uid, now.st_gid) != owner):
            chowned = True
            try:
                os.chown(path, *owner)
            except OSError as exc:
                errors.append(exc)
        # After the chown, which can clear mode bits: the mode is re-applied
        # whenever it differs, cannot be seen, or a chown was just tried.
        if chowned or now is None or stat.S_IMODE(now.st_mode) != mode:
            try:
                os.chmod(path, mode)
            except OSError as exc:
                errors.append(exc)
    if restored(look()):
        return True
    log.error("could not restore the owner, group and mode of %s to "
              "%d:%d %o after %d passes: %r", path, owner[0], owner[1], mode,
              _RESTORE_PASSES, errors)
    return False


def _write_protected_once(protected_path: Path, view_path: Path,
                          obj: Any) -> None:
    """One attempt at `write_protected_tasks_json`'s writes. `obj` is
    serialised here, per attempt, so a retry lands whatever an earlier
    attempt's `on_record_commit` callback changed in it."""
    global _write_root_owned_json_warned
    text = json.dumps(obj, indent=2) + "\n"
    protected_dir = protected_path.parent
    tmp = protected_path.with_suffix(protected_path.suffix + ".tmp")
    with root_for_write() as elevated:
        if not elevated and not _write_root_owned_json_warned:
            log.warning(
                "no uid boundary: %s is being written owned by the agent's "
                "own uid, not root (#202) -- this is the documented "
                "degrade (privsep.separated() is False here), not a second "
                "code path", protected_path)
            _write_root_owned_json_warned = True
        _ensure_protected_tasks_dir(protected_dir, elevated=elevated)
        _reject_planted_entry(tmp)
        tmp.write_text(text)
        commit = getattr(_record_commit, "callback", None)
        if commit is not None and not getattr(_record_commit, "landed", False):
            rewritten = False
            while commit(rewritten):
                # The callback stamped the moment this record commits into
                # the document: rewrite the temp file so the stamp rides the
                # SAME replacement as the rest of the record -- never a
                # second one that could fail or be interrupted after the
                # first landed -- then ask again: the rewrite took time, and
                # the commit boundary is after it, not where the stamp was
                # read.
                text = json.dumps(obj, indent=2) + "\n"
                _reject_planted_entry(tmp)
                tmp.write_text(text)
                rewritten = True
        os.replace(tmp, protected_path)
        _record_commit.landed = True
        os.chmod(protected_path, 0o600 if elevated else 0o644)
        # The agent-readable view, refreshed INSIDE the same elevated
        # window so it keeps `write_root_owned_json`'s pre-task-004
        # ownership exactly: root-owned 0644, world-readable and
        # agent-UNWRITABLE. Read-only for the agent is all a view has to
        # be, and keeping that bit costs nothing while preserving two
        # things: task 013's invariant that the steer hat's own uid cannot
        # open `/run/ralphd/tasks.json` for writing at all
        # (`tests/test_steer.py::test_the_hat_uid_cannot_write_tasks_json_
        # and_the_engine_owns_it`), and the weaker but real property that
        # what `ralphctl tasks`/the hub render is the engine's own bytes
        # rather than something an iteration hand-edited. (Only the
        # authoritative record is protected against a directory-entry
        # REPLACEMENT -- the view lives in the agent-owned run root, whose
        # parent permissions no file mode can override; that is precisely
        # why the engine's own reads never touch it.)
        # Best-effort: a viewer that misses one refresh sees
        # `read_tasks_doc()`'s own stale-read fallback on its next poll,
        # never a hard failure of the authoritative write above.
        try:
            view_tmp = view_path.with_suffix(view_path.suffix + ".viewtmp")
            if view_tmp.is_dir() and not view_tmp.is_symlink():
                shutil.rmtree(view_tmp)   # not a name the agent may squat
            else:
                _reject_planted_entry(view_tmp)
            view_tmp.write_text(text)
            os.replace(view_tmp, view_path)
            os.chmod(view_path, 0o644)
        except OSError:
            log.warning("could not refresh the agent-readable view copy "
                        "at %s", view_path)


def release_protected_tasks_dir(run) -> None:
    """Hand the authoritative record's directory (`protected_tasks_dir`,
    i.e. the mounted `task_record_dir()` or -- degraded -- the run-dir
    location) back to the agent's own uid, called once from
    `engine.main.amain()`'s single shutdown funnel, after the job has
    already reached a terminal (or idle-then-signalled) outcome.

    Protection matters while the container is alive -- an iteration might
    still run and attack the record. Once the process is exiting there is
    no further write or read this protection could still be defending,
    so releasing it here is what lets `ralphctl rm`/the hub's `DELETE
    /api/runs/<id>` (both host-side, no root available there) delete a
    finished run's directories exactly as they could before this task --
    the root-owned directory this module created would otherwise be the one
    thing plain `shutil.rmtree(..., ignore_errors=True)` cannot remove. A
    `resume`'s fresh container re-protects it before anything reads or
    writes tasks.json again (every write does, see
    `write_protected_tasks_json`). A no-op when there is no boundary to
    release, or nothing was ever protected.
    """
    if not separated():
        return
    agent = agent_identity()
    if agent is None:
        return
    protected_dir = protected_tasks_dir(run.root)
    try:
        if not protected_dir.is_dir():
            return
    except OSError as exc:
        # H.3: a directory this process cannot even look at is not one it
        # can hand back either -- best effort at exit, never a bare error
        # out of the shutdown funnel.
        log.warning("could not inspect %s to release it to the agent uid: "
                    "%r", protected_dir, exc)
        return
    with root_for_write():
        try:
            for child in protected_dir.iterdir():
                os.chown(child, agent.uid, agent.gid)
                os.chmod(child, 0o644)
            os.chown(protected_dir, agent.uid, agent.gid)
            os.chmod(protected_dir, 0o755)
        except OSError as exc:  # pragma: no cover - best effort at exit
            log.warning("could not release %s back to the agent uid: %r",
                        protected_dir, exc)


def release_unseeded_record_mount(run) -> None:
    """The release a start whose record migration was blocked
    (`RecordWriteFault` out of `migrate_task_record`) runs instead of
    `release_protected_tasks_dir`: it hands back the record MOUNT only, and
    only while it holds no record file -- an unseeded mount the migration may
    have re-protected, so a host-side `ralphctl rm` can still remove it.

    H.3: a blocked start leaves the committed record exactly as it found it.
    Without a record mount the record's directory IS the run-dir location,
    and handing it back would chown the record to the agent and widen both
    modes (0600 -> 0644, 0700 -> 0755); a mount that still holds a record
    (one the start could not rule out) is the record's directory too. Neither
    is touched here. Best effort and never raises: a mount that cannot be
    inspected is left alone.
    """
    if not separated() or agent_identity() is None:
        return
    record_dir = task_record_dir()
    if record_dir is None:
        return
    with root_for_write():
        try:
            if any(True for _ in record_dir.iterdir()):
                return
        except OSError as exc:
            log.warning("could not inspect the record mount %s; left as it "
                        "is: %r", record_dir, exc)
            return
    release_protected_tasks_dir(run)


# --------------------------------------------------------------------------
# Task 005 (requirement C, #202's third instance): the petition MAC key
# store's mount point.
#
# `cli.main._bind_run_secrets_mount` binds a HOST directory
# (`cli.main.run_secrets_dir(run_id)`, `mkdir`'d by whatever uid ran
# `ralphctl start`/`resume` -- the agent's own uid on the standard
# uid-1000-both-sides configuration) straight onto `petitions.
# DEFAULT_RUN_SECRETS_DIR` (`/var/lib/ralphd/run-secrets`) inside the
# container. There is no user-namespace remap here, so the directory
# ENTRY presented at that container path is the HOST directory's own
# inode, owned by that uid -- agent-writable, listable and replaceable,
# exactly the hole `_bind_task_record_mount`'s sibling closed for the task
# record, and exactly what PRD requirement C measured live: `docstring`
# claimed the store was "created root-owned 0700 ... because its PARENT
# is root-owned too", which is true of `/var/lib/ralphd` (root-owned 0755
# in the image, and by `provision_control_credentials()`'s own
# `mkdir(parents=True)` before this ever runs) but false of the mount
# point itself, which chmod alone (what `petitions._persist_key` did
# before this task) cannot fix: chmod never changes an owner, and the
# agent remains the OWNER of its own mount point regardless of mode bits.
#
# `protect_run_secrets_dir()` below chowns the mount point root-owned at
# container startup -- before any iteration can run, closing the window
# between container start and the first key being minted -- and
# `petitions._persist_key` does the identical chown on every write, for
# the same self-healing reason `_ensure_protected_tasks_dir` re-asserts
# ownership on every authoritative tasks.json write rather than only at
# creation time.
def protect_run_secrets_dir() -> None:
    """Chown/chmod the petition MAC key store's mount point root-owned,
    called once from `engine.main.amain()` before anything else runs --
    before the API is listening and long before any iteration exists to
    race this call.

    A no-op when there is no boundary to raise into, when an operator's
    own `$RALPHD_RUN_SECRETS_DIR` override is in play (their own choice of
    ownership -- `petitions.key_store_dir()`'s own docstring, never this
    function's to override), or when there is no mount at all (a
    container started by a pre-task-005 build, or the unprivileged test
    suite's own engine -- the documented degrade).
    """
    from ralphd.engine import petitions
    if not separated():
        return
    if os.environ.get(petitions.RUN_SECRETS_DIR_ENV):
        return
    store = petitions.DEFAULT_RUN_SECRETS_DIR
    with root_for_write():
        if not store.is_dir():
            return
        try:
            os.chown(store, 0, 0)
            os.chmod(store, 0o700)
        except OSError as exc:  # pragma: no cover - best effort
            log.warning("could not protect the run-secrets mount at %s: %r",
                        store, exc)


def release_run_secrets_dir() -> None:
    """The run-secrets mount's own release-at-shutdown, symmetric with
    `release_protected_tasks_dir` above and for the identical reason:
    `ralphctl rm`/the hub's `DELETE /api/runs/<id>` (both host-side,
    unprivileged) must still be able to remove `cli.main.run_secrets_dir
    (run_id)` -- this mount's own host source, under `config_root(run_id)`
    -- after the run ends. A resumed container's own `protect_run_secrets_
    dir()` call (and every later `_persist_key` write) re-protects it on
    its very next start, exactly like the task record's own
    re-protect-on-first-write.

    A no-op with no boundary, an operator override in play (never touched
    by this module either way), or nothing mounted at all.
    """
    from ralphd.engine import petitions
    if not separated():
        return
    if os.environ.get(petitions.RUN_SECRETS_DIR_ENV):
        return
    agent = agent_identity()
    if agent is None:
        return
    store = petitions.DEFAULT_RUN_SECRETS_DIR
    with root_for_write():
        if not store.is_dir():
            return
        try:
            for child in store.iterdir():
                os.chown(child, agent.uid, agent.gid)
                os.chmod(child, 0o600)
            os.chown(store, agent.uid, agent.gid)
            os.chmod(store, 0o755)
        except OSError as exc:  # pragma: no cover - best effort at exit
            log.warning("could not release %s back to the agent uid: %r",
                        store, exc)


# --------------------------------------------------------------------------
# Task cure-01-02 (PRD requirement I.1, DoD 9, #210 -- review finding R2):
# the git-sink hook directory (`commit_scan.install_push_gate`) is where the
# gate an agent-uid `git push`/`git commit` is SUBJECT to lives -- and until
# this task it lived at `run.root / "commit-scan-hooks"`, inside the
# bind-mounted, agent-owned run directory. `install_push_gate` already wrote
# every hook file 0o555 (no write bit for anyone, owner included) and the
# scan-base note 0o444, but neither bit protects a DIRECTORY ENTRY: an
# `os.rename`/`os.unlink`/`os.replace` against a name inside a directory is
# gated by that directory's OWN permissions, never the target file's, and
# the hooks directory itself -- like every file the un-elevated engine
# creates -- was owned by the agent's own uid (the engine's EFFECTIVE uid
# under `separate_engine_identity()` IS the agent's; only a write performed
# through `root_for_write()` is ever genuinely root-owned). Review's own
# probe measured exactly that: `agent_euid=1000 hook_uid=1000`, and a
# dropped child freely `chmod`-and-wrote or unlinked-and-replaced the
# installed hook.
#
# The fix is the same shape as `CONTROL_CREDENTIALS_DIR` above, not the task
# record's bind-mounted layout: `commit_scan_hooks_dir()` never needs to
# survive a container restart -- `LoopSupervisor._install_commit_scan_push_
# gate` reinstalls it fresh before EVERY worker iteration -- so it lives
# entirely inside this container's own writable layer, parented by the same
# root-owned `/var/lib/ralphd` that already parents `CONTROL_CREDENTIALS_DIR`
# and the run-secrets mount (see `provision_control_credentials`'s own
# docstring for the proof that every ancestor from the container root down
# is root-owned and agent-unwritable). `loop.py` writes through this
# directory only inside `root_for_write()`, so every file `install_push_
# gate` creates there is genuinely root-owned when the boundary is active --
# `mkdir`/`chmod` performed at effective uid 0 needs no separate `chown`,
# unlike a directory a lower-privileged process created first and an
# elevated caller only re-chmods afterwards.
#
# Mode is 0o755, not `CONTROL_CREDENTIALS_DIR`'s 0o700: the agent's own git
# subprocess (spawned from the WORKER's shell, at the agent uid, when it
# runs `git push`/`git commit`) must be able to traverse into this directory
# and read+execute the hook scripts inside it -- `0o755` grants exactly
# "other" read+execute, no write, which is the one bit that matters here.
# The keyed-hash snapshot files (`commit_scan.KNOWN_SECRETS_FILENAME`,
# `commit_scan.KNOWN_SECRETS_PEPPER_FILENAME`) are correspondingly 0o644
# rather than 0o600 under this boundary: the hook process that reads them
# back runs at the agent uid too, and a keyed HMAC digest table together
# with its own pepper leaks nothing about a secret's VALUE (that is the
# entire point of hashing rather than storing the value, task cure-01-01's
# own docstring) -- read access was never the property being protected,
# only write.
COMMIT_SCAN_HOOKS_DIR_ENV = "RALPHD_COMMIT_SCAN_HOOKS_DIR"
DEFAULT_COMMIT_SCAN_HOOKS_DIR = Path("/var/lib/ralphd/commit-scan-hooks")


def commit_scan_hooks_dir() -> Path:
    """Where the engine installs the git-sink `pre-push`/`commit-msg`/
    `pre-commit` hooks under the uid boundary: parented by the same
    root-owned `/var/lib/ralphd` as `CONTROL_CREDENTIALS_DIR` and the
    run-secrets mount, so no directory-entry operation from the agent uid
    can reach the hooks, the directory holding them, or any ancestor above
    it. `$RALPHD_COMMIT_SCAN_HOOKS_DIR` overrides it, the same escape hatch
    every other protected path here carries (tests, and an operator's own
    choice).

    Callers (`LoopSupervisor._install_commit_scan_push_gate`) use this path
    only when `separated()` is true; the documented degrade -- no boundary,
    so no directory-entry protection is possible anyway -- keeps installing
    into the run directory exactly as before this task, with the one-line
    warning every other degrade here already carries.
    """
    override = os.environ.get(COMMIT_SCAN_HOOKS_DIR_ENV)
    return Path(override) if override else DEFAULT_COMMIT_SCAN_HOOKS_DIR
