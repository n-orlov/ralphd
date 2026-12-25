"""Credential placement: read /config/creds and place files under
$HOME/.creds (and conventional extras), entirely inside the engine.

This replaces the shell placement that used to live in
container/entrypoint.sh -- doing it here means it happens under the same
process that already promises never to leak secret *values* into the run
dir, events, stdout, or the job config: we only ever log file *names*, never
contents, and we never call RunDir.emit()/print() with file contents.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path

from . import docker_access, privsep
from .config import OVERLAY_DIR

log = logging.getLogger("ralphd.creds")

EXTRA_NAMES = ("gitconfig", "git-credentials", "netrc")

# The two kinds of `<name>.<kind>` credential file: `env` holds secrets (every
# value is scrubbed), `vars` holds non-secret values a `.env` may source (a
# server URL, a user name) and is never value-scrubbed (#314).
CRED_KINDS = ("env", "vars")


def api_creds_dir() -> Path:
    """Container-local writable overlay location for runtime `PUT
    /config/creds/{name}` bodies -- mirrors skills.api_skills_dir(). Never
    under the read-only-mounted /config, never under the run dir."""
    return OVERLAY_DIR / "creds"


def creds_deleted_dir() -> Path:
    return OVERLAY_DIR / "creds-deleted"


def clear_creds_tombstone(name: str, kind: str = "env") -> None:
    """Remove a delete-tombstone for cred `name` of `kind` (`env` or `vars`),
    if any (called by PUT so a re-added cred isn't immediately suppressed
    again)."""
    marker = creds_deleted_dir() / f"{name}.{kind}"
    if marker.exists():
        marker.unlink()


def _deleted_names(kind: str) -> set[str]:
    ddir = creds_deleted_dir()
    if not ddir.is_dir():
        return set()
    return {p.stem for p in ddir.iterdir() if p.name.endswith(f".{kind}")}


def _deleted_env_names() -> set[str]:
    return _deleted_names("env")


def _env_sources(config_dir: Path, kind: str = "env"
                 ) -> tuple[dict[str, Path], dict[str, Path]]:
    """Return (mounted, api) cred-name -> `<name>.<kind>` path maps, `kind`
    being `env` (secret) or `vars` (non-secret values, #314).

    Task 024 (#180 class, requirement E.2's own docker test surfaced this):
    `config_dir` is the same host directory `JobConfig.load()` (task 023,
    E.1) had to borrow `privsep.root_for_write()` to read under a uid
    mismatch -- listing `<config_dir>/creds` is exactly as blocked as
    reading `<config_dir>/job.yaml` was, for the same reason (the 0700 mount
    is owned by the invoking host uid, not the engine's effective uid), so
    the same borrow applies here.
    """
    mounted: dict[str, Path] = {}
    mdir = config_dir / "creds"
    with privsep.root_for_write():
        if mdir.is_dir():
            for p in sorted(mdir.glob(f"*.{kind}")):
                mounted[p.stem] = p
    api: dict[str, Path] = {}
    adir = api_creds_dir()
    if adir.is_dir():
        for p in sorted(adir.glob(f"*.{kind}")):
            api[p.stem] = p
    return mounted, api


def effective_env_source(config_dir: Path, name: str, kind: str = "env"
                         ) -> tuple[Path, str] | None:
    """The `<name>.<kind>` file + origin ("api"/"mounted") that is/would be
    placed at `~/.creds/<name>.<kind>` (`kind` is `env` or `vars`), or None
    if not visible (deleted or never existed)."""
    if name in _deleted_names(kind):
        return None
    mounted, api = _env_sources(config_dir, kind)
    if name in api:
        return api[name], "api"
    if name in mounted:
        return mounted[name], "mounted"
    return None


def list_creds(config_dir: Path, kind: str = "env") -> list[dict]:
    """Effective credential inventory for `GET /config/creds`: name, size,
    mtime -- never values. Deterministic (sorted by name). `kind` selects
    the `*.env` (default) or `*.vars` inventory."""
    mounted, api = _env_sources(config_dir, kind)
    deleted = _deleted_names(kind)
    names = sorted((set(mounted) | set(api)) - deleted)
    out = []
    for name in names:
        src, _origin = effective_env_source(config_dir, name, kind)  # type: ignore[misc]
        st = src.stat()
        out.append({"name": name, "size": st.st_size, "mtime": st.st_mtime})
    return out


def _extra_source(config_dir: Path, name: str) -> Path | None:
    """An overlay (api) override wins over the mounted extra file, mirroring
    the env-cred precedence.

    Task 024 (#180 class): the mounted-path check below reads under
    `config_dir` exactly like `_env_sources()` above -- same borrow, same
    reason.
    """
    api_path = api_creds_dir() / name
    if api_path.is_file():
        return api_path
    mounted_path = config_dir / "creds" / name
    with privsep.root_for_write():
        mounted_is_file = mounted_path.is_file()
    if mounted_is_file:
        return mounted_path
    return None


def place_creds(config_dir: Path, *, home: Path) -> list[str]:
    """Place effective `*.env` and `*.vars` creds at `$HOME/.creds/<name>.env`
    / `<name>.vars` (0600) plus recognized extras (gitconfig, git-credentials, netrc, ssh/,
    setup.sh). Mounted (`<config_dir>/creds`) and api-added (runtime `PUT
    /config/creds/{name}`, in the writable overlay) sources are merged --
    api wins on name collision, tombstoned names (`DELETE`) are omitted.
    `~/.creds/*.env` and `~/.creds/*.vars` are fully rebuilt on every call (so a DELETE actually
    removes the file, not just stops re-adding it) -- safe/cheap, mirrors
    skills.place_skills(). Returns the list of placed cred *names* (never
    values) for logging by the caller.

    `home` is required and keyword-only (task 006, #83 class, same refusal
    `place_skills()` already enforces): this used to default a missing
    `home` to the process's own ambient `$HOME`, which every real call site
    (`engine/main.py`'s startup, `engine/api.py`'s creds PUT/DELETE
    handlers) already has available as `skills.ambient_home()` -- passing
    it explicitly means a caller that forgets it gets a loud `TypeError`
    instead of a silent, unreviewed fallback.
    """
    placed: list[str] = []

    dest_creds = home / ".creds"
    # `*.env` (secret) and `*.vars` (non-secret values, #314) are placed the
    # same way: merged mounted + api, tombstones omitted, rebuilt in full.
    per_kind: dict[str, tuple[list[str], dict[str, Path], dict[str, Path]]] = {}
    for kind in CRED_KINDS:
        mounted, api = _env_sources(config_dir, kind)
        names = sorted((set(mounted) | set(api)) - _deleted_names(kind))
        per_kind[kind] = (names, mounted, api)
    if any(n for n, _m, _a in per_kind.values()) or dest_creds.is_dir():
        dest_creds.mkdir(parents=True, exist_ok=True)
        for kind, (names, mounted, api) in per_kind.items():
            desired_files = {f"{n}.{kind}" for n in names}
            for existing in dest_creds.glob(f"*.{kind}"):
                if existing.name not in desired_files:
                    existing.unlink()
            for name in names:
                src = api.get(name) or mounted[name]
                dest = dest_creds / f"{name}.{kind}"
                dest.write_bytes(src.read_bytes())
                dest.chmod(0o600)
                placed.append(f"{name}.{kind}")

    creds_dir = config_dir / "creds"

    # Task 024 (#180 class): `ssh_src.is_dir()` / `setup.is_file()` below
    # read under `config_dir` too -- same borrow as `_env_sources()` /
    # `_extra_source()` above, scoped to exactly the existence checks (the
    # deeper copy/exec bodies only run when a mounted `creds/ssh` or
    # `creds/setup.sh` is actually present, which a uid-mismatch docker run
    # combined with `--creds` -- unlike this task's own test -- would still
    # need a matching borrow inside; not exercised here, left as a known
    # gap rather than silently declared fixed).
    gitconfig = _extra_source(config_dir, "gitconfig")
    if gitconfig:
        shutil.copy(gitconfig, home / ".gitconfig")
        placed.append("gitconfig")

    git_credentials = _extra_source(config_dir, "git-credentials")
    if git_credentials:
        dest = home / ".git-credentials"
        shutil.copy(git_credentials, dest)
        dest.chmod(0o600)
        subprocess.run(
            ["git", "config", "--global", "credential.helper", "store"],
            check=False, env={**os.environ, "HOME": str(home)},
        )
        placed.append("git-credentials")

    netrc = _extra_source(config_dir, "netrc")
    if netrc:
        dest = home / ".netrc"
        shutil.copy(netrc, dest)
        dest.chmod(0o600)
        placed.append("netrc")

    ssh_src = creds_dir / "ssh"
    with privsep.root_for_write():
        ssh_src_is_dir = ssh_src.is_dir()
    if ssh_src_is_dir:
        ssh_dest = home / ".ssh"
        ssh_dest.mkdir(parents=True, exist_ok=True)
        for item in ssh_src.iterdir():
            target = ssh_dest / item.name
            if item.is_dir():
                shutil.copytree(item, target, dirs_exist_ok=True)
            else:
                shutil.copy(item, target)
        os.chmod(ssh_dest, 0o700)
        for root, dirs, files in os.walk(ssh_dest):
            for d in dirs:
                os.chmod(os.path.join(root, d), 0o700)
            for f in files:
                os.chmod(os.path.join(root, f), 0o600)
        placed.append("ssh/")

    setup = creds_dir / "setup.sh"
    with privsep.root_for_write():
        setup_runnable = setup.is_file() and os.access(setup, os.X_OK)
    if setup_runnable:
        # PRD A.3: beside the docker proxy the script runs as the agent in
        # full. With the engine's real uid 0 kept, a shell takes it back, and
        # the script would open the raw docker socket.
        drop = privsep.agent_child_kwargs() if docker_access.wanted() else {}
        subprocess.run(
            [str(setup)], check=False, cwd=str(home),
            env={**os.environ, "HOME": str(home)}, **drop,
        )
        placed.append("setup.sh")

    if placed:
        log.info("placed creds: %s", ", ".join(placed))
    return placed
