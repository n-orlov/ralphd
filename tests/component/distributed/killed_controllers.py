"""Stores that `--init` made and the product's own controllers on them, one after another, with the journal
and the mark on a `CrashFilesystem` that the next process goes on from.

A controller that is to be killed is a process of its own that SIGKILL ends (PRD P.14): `killed` runs a
function of a test module in one. That function starts a controller with `Stores.start` and arms the crash.
"""

from __future__ import annotations

import functools
import os
import signal
import subprocess
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from ralphd.dist.controller import start
from ralphd.dist.controller.controller import Controller
from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.protocol import codec
from ralphd.dist.protocol.durable import REAL, Filesystem
from ralphd.testing.distfake import crashes
from ralphd.testing.distfake.crashes import KILL, LOST, CrashFilesystem, Loss
from tests.event_wait import wait_bound

ROOT = Path(__file__).parents[3]

# the kills of P.2.2 that a change of F is judged at: (the point, what the power loses, whether the entry
# of the change survives)
KILLS = {
    "before-the-append": (crashes.DECIDED, None, False),
    "inside-the-append": (crashes.APPENDED, Loss("torn"), False),
    "whole-entry-fsync-lost": (crashes.APPENDED, LOST, False),
    "whole-entry-fsync-lost-and-kept": (crashes.APPENDED, Loss("kept"), True),
    "whole-entry-process-alone": (crashes.APPENDED, None, True),
    "after-the-mark": (crashes.MARKED, None, True),
    "after-the-mark-power-loss": (crashes.MARKED, LOST, True),
}

Serve = Callable[[Controller, Ledger], Awaitable[Any]]


class Stores:
    """The stores of a controller under `root`, made by `--init` where there are none."""

    def __init__(self, root: Path, *, auth: str = "none", node_auth: str = "key", made: bool = False) -> None:
        self.root = root
        self.disk = root / "disk"  # the journal and the mark: what a power loss takes from
        self.catalogue = root / "state" / "catalogue.db"
        self.files = root / "secrets"
        self.first_admin = self.files / "first-admin"
        self.config = root / "controller.json"
        if made:
            return
        for directory in (self.disk, self.catalogue.parent, self.files):
            directory.mkdir(mode=0o700)
        self.configure(auth=auth, node_auth=node_auth)
        assert start.main(["--init", str(self.config)]) == 0

    def configure(self, *, auth: str, node_auth: str = "key", first_admin: Path | None = None) -> None:
        self.config.write_bytes(codec.canonical_dumps({
            "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": str(self.catalogue),
            "journal_dir": str(self.disk / "journal"), "marks_dir": str(self.disk / "marks"),
            "admin_socket": str(self.root / "admin.sock"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
            "auth": auth, "node_auth": node_auth, "first_admin_file": str(first_admin or self.first_admin),
        }))

    @property
    def journal(self) -> Path:
        return self.disk / "journal" / crashes.JOURNAL

    @property
    def mark(self) -> Path:
        return self.disk / "marks" / crashes.MARK

    def filesystem(self, kind: type[CrashFilesystem] = CrashFilesystem) -> CrashFilesystem:
        """The journal's and the mark's filesystem of the next process."""
        return kind(self.disk, self.root / "unsynced")

    def start(self, serve: Serve | None = None, *, fs: Filesystem = REAL) -> int:
        """One ordinary start, with `serve` in the place of serving: the exit code."""

        async def served(controller, config, ledger) -> None:
            if serve is not None:
                await serve(controller, ledger)

        return start.main([str(self.config)], serve=served, fs=fs)

    def recover(self, token_file: Path, *, fs: Filesystem = REAL) -> int:
        """``--new-admin-token``: the exit code."""
        return start.main(["--new-admin-token", str(self.config), "--token-file", str(token_file)], fs=fs)

    def held(self) -> dict[str, bytes]:
        """The bytes of the catalogue, its -wal, the journal and the mark, of those that are there."""
        paths = (self.catalogue, Path(f"{self.catalogue}-wal"), self.journal, self.mark)
        return {path.name: path.read_bytes() for path in paths if path.exists()}


def die_here() -> None:
    """The end of this process, now: nothing is closed and nothing tidied up."""
    os.kill(os.getpid(), signal.SIGKILL)


def arm(fs: CrashFilesystem, kill: str) -> None:
    point, loss, _ = KILLS[kill]
    fs.arm(point, loss, end=KILL)


def killed(function: Callable[..., None], *args: object) -> str:
    """Run `function` of a test module with `args`, as strings, in a process of its own, which has to end
    by SIGKILL; what it printed."""
    # by its path: pytest's own name for a test module is not one that another process imports
    module = ".".join(Path(function.__code__.co_filename).relative_to(ROOT).with_suffix("").parts)
    name = function.__name__
    code = f"import sys; from {module} import {name}; {name}(*sys.argv[1:])"
    done = subprocess.run(
        [sys.executable, "-c", code, *map(str, args)],
        cwd=ROOT, capture_output=True, text=True, timeout=wait_bound(), check=False,
    )
    assert done.returncode == -signal.SIGKILL, (done.returncode, done.stderr)
    return done.stdout


def patched(module: Any, name: str, around: Callable[..., Any]) -> None:
    """In a process that is to die: `module.name` runs as `around(real, ...)` from here on."""
    setattr(module, name, functools.partial(around, getattr(module, name)))
