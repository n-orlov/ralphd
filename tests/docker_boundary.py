"""An in-process `docker` for component tests of `ralphctl`: no process is started, no `STUB_*`
variable is set, and nothing depends on whether the host carries a docker client.

`ralphctl` reaches docker through one function, `cli.main.sh` (and `shutil.which` to tell "docker
said no" from "no docker at all"). `FakeDocker` answers that function's docker argv from a small
in-memory daemon -- which containers exist and run, every argv it was asked -- and
`install_fake_docker` swaps it in for one test. A docker argv that is not answered here is a
failed test, never a silent success.

A launch of the docker binary by any other road (`subprocess.run`/`Popen` inside `cli.main`)
raises `DockerLaunched`, so a change that goes around `sh` cannot start a real client unseen.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import types
from contextlib import contextmanager

# The binary name `ralphctl` is pointed at. It is never started: `sh` answers for it.
DOCKER_NAME = "docker"


class DockerLaunched(AssertionError):
    """A test below e2e tried to start the docker client itself."""


def fake_image_id(ref: str) -> str:
    return "sha256:" + hashlib.sha256(ref.encode()).hexdigest()


class FakeDocker:
    """The daemon's answers to the docker argv `ralphctl` sends, and the argv it was sent."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.live: set[str] = set()       # containers that exist and run
        self.exited: set[str] = set()     # containers that exist and have stopped

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(list(argv))
        out, rc = self._answer(argv)
        return subprocess.CompletedProcess([DOCKER_NAME, *argv], rc, out, "")

    def _answer(self, argv: list[str]) -> tuple[str, int]:
        cmd = argv[0] if argv else ""
        if cmd == "run":
            return ("f" * 64 + "\n", 0) if "-d" in argv else ("", 0)
        if cmd == "inspect":
            if "--format" not in argv:
                return "", 1                      # no such container
            fmt, name = argv[argv.index("--format") + 1], argv[-1]
            if fmt == "{{.State.Running}}":
                known = self.live | self.exited
                return (("true\n" if name in self.live else "false\n"), 0) if name in known else ("", 1)
            if fmt == "{{.State.ExitCode}}":
                return ("0\n", 0) if name in self.live | self.exited else ("", 1)
            if fmt == "{{.Image}}":
                runs = [c for c in self.calls if c[:1] == ["run"]]
                return (fake_image_id(runs[-1][-1]) + "\n", 0) if runs else ("", 1)
            return "", 1
        if cmd == "image" and argv[1:2] == ["inspect"]:
            if "--format" in argv and argv[argv.index("--format") + 1] == "{{.Id}}":
                return fake_image_id(argv[-1]) + "\n", 0
            return "", 0                          # every image exists
        if cmd == "version":
            return "29.5.3\n", 0
        if cmd in ("ps", "logs", "rm", "stop", "kill", "network", "volume"):
            return "", 0
        raise AssertionError(f"FakeDocker does not answer `docker {' '.join(argv)}`")

    def run_argvs(self) -> list[list[str]]:
        """Every `docker run -d` argv, the job containers `start`/`resume` created."""
        return [a for a in self.calls if a[:2] == ["run", "-d"]]


class _GuardedSubprocess:
    """`cli.main.subprocess` with the docker client made unstartable."""

    def __init__(self, real, docker_name: str) -> None:
        self._real, self._docker = real, docker_name

    def _check(self, cmd) -> None:
        first = cmd if isinstance(cmd, str) else (list(cmd)[:1] or [""])[0]
        if first == self._docker or str(first).endswith("/docker"):
            raise DockerLaunched(f"a test below e2e started `{first}`")

    def run(self, cmd, *a, **kw):
        self._check(cmd)
        return self._real.run(cmd, *a, **kw)

    def Popen(self, cmd, *a, **kw):  # noqa: N802 (the stdlib's name)
        self._check(cmd)
        return self._real.Popen(cmd, *a, **kw)

    def __getattr__(self, name):
        return getattr(self._real, name)


class _WhichShutil:
    """`cli.main.shutil` that always finds the (fake) docker client."""

    def __init__(self, real) -> None:
        self._real = real

    def which(self, name, *a, **kw):
        return f"/fake/{name}" if name == DOCKER_NAME else self._real.which(name, *a, **kw)

    def __getattr__(self, name):
        return getattr(self._real, name)


def install_fake_docker(monkeypatch) -> FakeDocker:
    """Answer every `sh([DOCKER, ...])` of `cli.main` from a `FakeDocker`, for this test."""
    from ralphd import siblings
    from ralphd.cli import main as cli_main

    fake = FakeDocker()
    real_sh = cli_main.sh

    def sh(cmd, **kw):
        if cmd and cmd[0] == cli_main.DOCKER:
            return fake(list(cmd[1:]))
        return real_sh(cmd, **kw)

    monkeypatch.setenv("RALPHD_DOCKER", DOCKER_NAME)
    monkeypatch.setattr(cli_main, "DOCKER", DOCKER_NAME)
    monkeypatch.setattr(cli_main, "sh", sh)
    monkeypatch.setattr(cli_main, "shutil", _WhichShutil(shutil))
    monkeypatch.setattr(cli_main, "subprocess", _GuardedSubprocess(subprocess, DOCKER_NAME))
    monkeypatch.setattr(siblings, "subprocess", _GuardedSubprocess(subprocess, DOCKER_NAME))
    return fake


def frozen_datetime_module(module, today):
    """`module` (a `datetime` import) whose `datetime.now()` reads `today` (a `date`) at noon UTC."""
    real = module.datetime

    class Frozen(real):
        @classmethod
        def now(cls, tz=None):
            moment = real(today.year, today.month, today.day, 12, tzinfo=module.UTC)
            return moment.astimezone(tz) if tz is not None else moment.replace(tzinfo=None)

    return types.SimpleNamespace(**{**vars(module), "datetime": Frozen})


@contextmanager
def live_containers(fake: FakeDocker, names):
    """`names` exist and run for the body, as `Ctl.run(live=...)` stated them."""
    before = set(fake.live)
    fake.live |= set(names)
    try:
        yield fake
    finally:
        fake.live = before


class InProcessCtl:
    """`ralphctl` over a `FakeDocker` and a temp registry: the runner every spend CLI test uses.

    `run` drives `cli.main.main()` in this process (`call_ralphctl_in_process`); `recorded` is the
    docker argv the fake was asked, in order."""

    def __init__(self, tmp, capsys, fake: FakeDocker) -> None:
        self.tmp, self.capsys, self.fake = tmp, capsys, fake
        self.registry = tmp / "registry"
        self.registry.mkdir()
        self.prd = tmp / "prd.md"
        self.prd.write_text("# Test PRD\n\nDo the thing.\n")

    def run(self, *argv: str, env: dict | None = None,
            live: tuple[str, ...] = ()) -> subprocess.CompletedProcess:
        """`live` names containers the fake docker reports as existing and running."""
        import os

        from tests.conftest import call_ralphctl_in_process, with_ralphd_importable

        full_env = with_ralphd_importable({
            **os.environ,
            "RALPHD_DOCKER": DOCKER_NAME,
            "RALPHD_REGISTRY": str(self.registry),
            **(env or {}),
        })
        with live_containers(self.fake, live):
            return call_ralphctl_in_process(list(argv), env=full_env, capsys=self.capsys)

    def recorded(self) -> list[list[str]]:
        return [list(a) for a in self.fake.calls]

    def config_dir(self, run_id: str):
        return self.registry / "configs" / run_id

    def write_profile(self, name: str, doc: dict):
        import yaml

        d = self.registry / "llm-profiles"
        d.mkdir(exist_ok=True)
        path = d / f"{name}.yaml"
        path.write_text(yaml.safe_dump(doc))
        return path

    def forget(self) -> None:
        """Drop the argv recorded so far (what unlinking the stub's log did)."""
        self.fake.calls.clear()
