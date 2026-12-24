"""The callback process as a service of the user: `on-event install` and
`uninstall` (PRD E.4).

`install` writes a definition for the systemd user manager, or on macOS for
launchd, and has it started. The definition runs the command line that
`ralphctl` itself starts the process with, at login, again only after a failure,
and it holds no registered command and no environment. Nothing depends on it:
without it `ralphctl` starts the process on demand.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .callbacks_process import process_command

UNIT = "ralphd-callbacks.service"
LABEL = "ralphd.callbacks"
PLATFORM = sys.platform
LIMIT_S = 60.0  # for one command of the service manager
UNLOAD_S = 10.0  # for launchd to end the process of an unloaded agent
NOT_LOADED = 113  # `launchctl list <label>`: could not find the service

SYSTEMD = "systemd"
LAUNCHD = "launchd"

NO_MANAGER = ("neither a systemd user manager nor launchd is here, so nothing is "
              "installed; callbacks continue with the next `ralphctl` command")
LINGERING = ("a systemd user service starts at boot, without a login, only with "
             "lingering enabled (`loginctl enable-linger`); it is not enabled here")


class ServiceError(Exception):
    """The service cannot be installed or uninstalled."""


def _run(*argv: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, errors="replace", timeout=LIMIT_S)
    except subprocess.TimeoutExpired:
        raise ServiceError(f"{argv[0]} did not answer within {LIMIT_S:g} s") from None


def _must(*argv: str, or_exit: int = 0) -> int:
    """The exit code, which is 0 or `or_exit`; any other is an error."""
    result = _run(*argv)
    if result.returncode not in (0, or_exit):
        said = result.stderr.strip().splitlines()
        raise ServiceError(f"`{' '.join(argv)}` exited {result.returncode}"
                           + (f": {said[-1]}" if said else ""))
    return result.returncode


def manager() -> str | None:
    """The service manager that can be asked here, or None."""
    if PLATFORM == "darwin":
        return LAUNCHD if shutil.which("launchctl") else None
    # fails without a user manager to talk to; what it prints is not used
    if shutil.which("systemctl") and not _run(
            "systemctl", "--user", "show-environment").returncode:
        return SYSTEMD
    return None


def _definition_path(kind: str) -> Path:
    home = Path.home()
    if kind == LAUNCHD:
        return home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    config = os.environ.get("XDG_CONFIG_HOME", "")
    base = Path(config) if os.path.isabs(config) else home / ".config"
    return base / "systemd" / "user" / UNIT


def _quoted(argument: str) -> str:
    """One argument of `ExecStart=:`, which substitutes no variables."""
    escaped = argument.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{escaped}"'


def _unit() -> bytes:
    command = " ".join(map(_quoted, process_command()))
    # KillMode=process: systemd otherwise kills, when the process ends, whatever
    # a command left running outside its own process group
    return os.fsencode(f"""[Unit]
Description=ralphd run callbacks

[Service]
Type=simple
ExecStart=:{command}
Restart=on-failure
RestartSec=10
KillMode=process

[Install]
WantedBy=default.target
""")


def _agent() -> bytes:
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": process_command(),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
    })


def _write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}")
    try:
        temporary.write_bytes(content)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _loaded() -> bool:
    """Whether launchd has the agent. A `launchctl` that fails in another way than
    by not finding it has not answered, which is an error."""
    return _must("launchctl", "list", LABEL, or_exit=NOT_LOADED) == 0


def _unload(*options: str) -> None:
    path = _definition_path(LAUNCHD)
    _must("launchctl", "unload", *options, str(path))
    # `unload` exits 0 also when it unloads nothing
    deadline = time.monotonic() + UNLOAD_S
    while _loaded():
        if time.monotonic() >= deadline:
            raise ServiceError(f"launchctl did not unload {path}")
        time.sleep(0.1)


def install() -> tuple[str, Path]:
    """Write the definition, enable it and start it: the manager and the file.
    A repeat leaves a running service alone unless its definition changed. When a
    step fails, a definition that was there is put back, so that a repeat sees the
    change again."""
    kind = manager()
    if kind is None:
        raise ServiceError(NO_MANAGER)
    path = _definition_path(kind)
    content = _unit() if kind == SYSTEMD else _agent()
    try:
        before = path.read_bytes()
    except FileNotFoundError:
        before = None
    loaded = kind == LAUNCHD and _loaded()  # an error leaves everything as it is
    _write(path, content)
    try:
        if kind == SYSTEMD:
            _must("systemctl", "--user", "daemon-reload")
            _must("systemctl", "--user", "enable", UNIT)
            verb = "start" if before in (None, content) else "restart"
            _must("systemctl", "--user", verb, UNIT)
        else:
            if loaded and before != content:
                _unload()
                loaded = False
            if not loaded:
                _must("launchctl", "load", "-w", str(path))
                if not _loaded():  # `load` exits 0 also when it loads nothing
                    raise ServiceError(f"launchctl did not load {path}")
    except ServiceError:
        if before is not None:
            _write(path, before)
        raise
    return kind, path


def uninstall() -> Path | None:
    """Disable the service and remove its definition: the removed file, or None
    when there is none. The file stays when the service cannot be disabled."""
    kind = LAUNCHD if PLATFORM == "darwin" else SYSTEMD
    path = _definition_path(kind)
    if not os.path.lexists(path):
        return None
    if manager() is None:
        missing = "launchctl" if kind == LAUNCHD else "the systemd user manager"
        raise ServiceError(f"{missing} cannot be reached to disable {path}, "
                           "which stays")
    if kind == SYSTEMD:
        _must("systemctl", "--user", "disable", "--now", UNIT)
        path.unlink()
        _must("systemctl", "--user", "daemon-reload")
    else:
        if _loaded():
            _unload("-w")
        path.unlink()
    return path
