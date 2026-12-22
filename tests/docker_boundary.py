"""An in-process `docker` for component tests of `ralphctl`: no process is started, no `STUB_*`
variable is set, and nothing depends on whether the host carries a docker client.

`ralphctl` reaches docker through one function, `cli.main.sh` (and `shutil.which` to tell "docker
said no" from "no docker at all"). `FakeDocker` answers that function's docker argv from a small
in-memory daemon -- which containers exist and run, every argv it was asked -- and
`install_fake_docker` swaps it in for one test. A docker argv that is not answered here is a
failed test, never a silent success.

A start of the docker client by any other road -- any module, `subprocess` with an argv or a
shell command line, `os.system`, `os.exec*`, `os.posix_spawn` -- is refused by a `sys.audit` hook
with `DockerLaunched` and recorded; a start by a child process runs a canary `docker` put first
on PATH, which only writes down that it ran. Either fails the test, so a change that goes around
`sh` cannot start a client unseen.
"""

from __future__ import annotations

import filecmp
import hashlib
import os
import re
import shutil
import subprocess
import sys
import types
from contextlib import contextmanager
from pathlib import Path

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
        self.records: set[str] = set()    # names a plain `docker inspect <name>` finds
        self.listed: list[str] = []       # ids `docker ps -aq` prints
        self.launches: list[tuple] = []       # client starts the audit hook refused
        self.canary_log: Path | None = None             # what the PATH canary saw run
        # The image cache. None: every image exists (what most tests need); a set: exactly those
        # refs exist, and a successful `docker build -t <ref>` adds its tag (an honest cache).
        self.images: set[str] | None = None
        self.image_ids: dict[str, str] = {}   # a ref's content id; a ref not here answers fake_image_id
        self.build_lines = 3                  # how many lines of output a build prints
        self.build_fails = False              # a build prints its output and exits 1, without its tag
        self.dockerfiles: list[str] = []      # the text of each build's `-f` file, read as it ran
        self.exit_code = "0"                  # what `inspect --format {{.State.ExitCode}}` answers
        self.logs_out = ""                    # what `docker logs` prints on stdout
        self.logs_err = ""                    # ... and on stderr
        self.inspect_error: str | bytes | None = None  # a daemon that refuses every inspect with this stderr
        self.running_reply: str | bytes | None = None  # what `inspect --format {{.State.Running}}` prints for a known container, whatever its state
        self.rm_error: str | None = None      # `docker rm` exits 1 with this stderr (the container stays)

    def canary_runs(self) -> list[str]:
        """Every start of the PATH canary `docker`, by any process."""
        log = self.canary_log
        return log.read_text().splitlines() if log is not None and log.exists() else []

    def assert_no_launch(self) -> None:
        """Fail unless the docker client was never started, in process or by a child."""
        assert not self.launches, f"the docker client was started below e2e: {self.launches}"
        assert not self.canary_runs(), f"a child process started docker: {self.canary_runs()}"

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(list(argv))
        out, rc = self._answer(argv)
        err = self._tail(argv, self.logs_err) if argv[:1] == ["logs"] else ""
        if rc and argv[:1] == ["inspect"]:
            # What a daemon says for a name it has no container by (or why it will not look).
            err = self.inspect_error or f"Error response from daemon: No such object: {argv[-1]}"
        if rc and argv[:1] == ["rm"]:
            err = self.rm_error or ""
        return subprocess.CompletedProcess([DOCKER_NAME, *argv], rc, out, err)

    @staticmethod
    def _tail(argv: list[str], stream):
        """A `docker logs` stream as docker selects it: only its last N lines under `--tail N`,
        the whole stream without it."""
        if "--tail" not in argv or not isinstance(stream, str):
            return stream
        n = int(argv[argv.index("--tail") + 1])
        lines = stream.splitlines(keepends=True)
        return "".join(lines[-n:]) if n > 0 else ""

    def has_image(self, ref: str) -> bool:
        return self.images is None or ref in self.images

    def build(self, argv: list[str]) -> "FakeBuild":
        """The `docker build` the CLI streams: its output lines, then its exit status. A build that
        succeeds makes its `-t` tag exist; one that fails does not."""
        self.calls.append(list(argv))
        if "-f" in argv:
            self.dockerfiles.append(Path(argv[argv.index("-f") + 1]).read_text())
        tag = argv[argv.index("-t") + 1] if "-t" in argv else None
        lines = [f"Step {i + 1}/{self.build_lines} : RUN true" for i in range(self.build_lines)]
        if self.build_fails:
            return FakeBuild(lines + ["The command '/bin/sh -c false' returned a non-zero code: 1"], 1)
        if tag and self.images is not None:
            self.images.add(tag)
        return FakeBuild(lines + [f"Successfully tagged {tag}"], 0)

    def _answer(self, argv: list[str]) -> tuple[str, int]:
        cmd = argv[0] if argv else ""
        if cmd == "run":
            return ("f" * 64 + "\n", 0) if "-d" in argv else ("", 0)
        if cmd == "inspect":
            if self.inspect_error is not None:
                return "", 1
            if "--format" not in argv:
                return ("", 0) if argv[-1] in self.records else ("", 1)
            fmt, name = argv[argv.index("--format") + 1], argv[-1]
            if fmt == "{{.State.Running}}":
                known = self.live | self.exited | self.records
                if self.running_reply is not None and name in known:
                    return self.running_reply, 0
                return (("true\n" if name in self.live else "false\n"), 0) if name in known else ("", 1)
            if fmt == "{{.State.ExitCode}}":
                return (f"{self.exit_code}\n", 0) if name in self.live | self.exited | self.records else ("", 1)
            if fmt == "{{.Image}}":
                runs = [c for c in self.calls if c[:1] == ["run"]]
                return (self.image_id(runs[-1][-1]) + "\n", 0) if runs else ("", 1)
            return "", 1
        if cmd == "image" and argv[1:2] == ["inspect"]:
            if not self.has_image(argv[-1]):
                return "", 1
            if "--format" in argv and argv[argv.index("--format") + 1] == "{{.Id}}":
                return self.image_id(argv[-1]) + "\n", 0
            return "", 0
        if cmd == "version":
            return "29.5.3\n", 0
        if cmd == "ps":
            return "".join(f"{i}\n" for i in self.listed), 0
        if cmd == "logs":
            return self._tail(argv, self.logs_out), 0
        if cmd == "rm" and self.rm_error is not None:
            return "", 1
        if cmd in ("rm", "stop", "kill", "network", "volume"):
            return "", 0
        raise AssertionError(f"FakeDocker does not answer `docker {' '.join(argv)}`")

    def calls_of(self, verb: str) -> list[list[str]]:
        """The argv of one docker verb (`build`, `run`, ...), in the order it was asked."""
        return [a for a in self.calls if a[:1] == [verb]]

    def image_id(self, ref: str) -> str:
        return self.image_ids.get(ref) or fake_image_id(ref)

    def run_argvs(self) -> list[list[str]]:
        """Every `docker run -d` argv, the job containers `start`/`resume` created."""
        return [a for a in self.calls if a[:2] == ["run", "-d"]]


class FakeBuild:
    """The process `cli.main._build_image` reads a build from: merged output lines, then the status."""

    def __init__(self, lines: list[str], returncode: int) -> None:
        self.stdout = iter(f"{ln}\n" for ln in lines)
        self.returncode = returncode

    def wait(self) -> int:
        return self.returncode


class _SubprocessSeam:
    """`cli.main.subprocess`, except that a `docker build` is answered by the `FakeDocker`."""

    def __init__(self, real, fake: "FakeDocker") -> None:
        self._real, self._fake = real, fake

    def Popen(self, cmd, *args, **kwargs):
        if list(cmd[:2]) == [DOCKER_NAME, "build"]:
            return self._fake.build(list(cmd[1:]))
        return self._real.Popen(cmd, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._real, name)


# Process launches Python reports through `sys.audit`: where each event keeps the program it
# runs (None: the argv's first word, or the shell), the argv it hands that program, the
# environment the start is given (None: this process's own), whose PATH a bare name is found on,
# and the working directory the child is started in (None: this process's own), where a relative
# program is found.
_LAUNCH_EVENTS = {"subprocess.Popen": (0, 1, 3, 2), "os.system": (None, 0, None, None),
                  "os.exec": (0, 1, 2, None), "os.posix_spawn": (0, 1, 2, None),
                  "os.spawn": (1, 2, 3, None)}
_SHELLS = {"sh", "bash", "dash", "zsh", "ksh", "ash"}
_WORD = re.compile(r"[^\s;&|`()<>'\"$]+")
# The fakes a test has installed; the audit hook is inert while this is empty.
_ACTIVE: list["FakeDocker"] = []
# The host's own docker client(s), read before any test puts the canary on PATH: a program that
# is that file under another name (a link to it, a hard link, a renamed copy) is still the client.
_HOST_DOCKERS = [p for p in {shutil.which(DOCKER_NAME)} if p]


def _text(part) -> str:
    return os.fsdecode(part) if isinstance(part, (str, bytes, os.PathLike)) else ""


def _names_docker(word: str) -> bool:
    return os.path.basename(word) == DOCKER_NAME


def _under(cwd: str | None, word: str) -> str:
    """`word` (a relative path) as the child finds it: relative to the `cwd` it is started in."""
    return word if not cwd or os.path.isabs(word) else os.path.join(cwd, word)


def _path_under(cwd: str | None, path: str | None) -> str | None:
    """`path` (a PATH) with each relative entry -- the empty one is the working directory --
    taken relative to the `cwd` the child is started in, where it searches it."""
    if not cwd:
        return path
    entries = (os.environ.get("PATH", os.defpath) if path is None else path).split(os.pathsep)
    return os.pathsep.join(e if os.path.isabs(e) else os.path.join(cwd, e) for e in entries)


def runs_docker(program, path: str | None = None, cwd: str | None = None) -> bool:
    """Whether starting `program` (a path, or a name looked up on PATH) starts the docker client:
    it is called `docker`, or it resolves -- through PATH and symlinks -- to a file called
    `docker`, or to the host's own docker client (the same file or the same bytes) by any name.
    `path` is the PATH a bare name is looked up on (None: this process's own); `cwd` is the
    directory the child is started in, where a relative program or PATH entry is found."""
    word = _text(program)
    if not word or _names_docker(word):
        return bool(word)
    found = _under(cwd, word) if os.sep in word else shutil.which(word, path=_path_under(cwd, path))
    if not found or not os.path.exists(found):
        return False
    real = os.path.realpath(found)
    if _names_docker(real):
        return True
    for host in _HOST_DOCKERS:
        try:
            if os.path.samefile(real, host) or (
                    os.path.getsize(real) == os.path.getsize(host)
                    and filecmp.cmp(real, host, shallow=False)):
                return True
        except OSError:
            continue
    return False


def launches_docker(argv, program=None, path: str | None = None, cwd: str | None = None) -> bool:
    """Whether a process start runs the docker client: as the program itself (`program`, the
    `executable=`/path a start names apart from its argv, or else the argv's first word), as a
    word handed to a wrapper (`env docker ps`), or as a word of a shell command line
    (`sh -c "docker version"`, `os.system("docker ps")`). A program or word resolves through
    PATH (`path`, else this process's own) and symlinks, so a renamed link to the client is still
    the client. A relative program or word is found where the child looks: under `cwd`, the
    directory the start names for it (a link in that directory is the client all the same)."""
    if runs_docker(program, path, cwd):
        return True
    if isinstance(argv, (str, bytes)):
        return any(runs_docker(w, path, cwd) for w in _WORD.findall(_text(argv)))
    words = [_text(a) for a in (argv or ())]
    if any(runs_docker(w, path, cwd) for w in words):
        return True
    shell = os.path.basename(_text(program) or (words[0] if words else ""))
    if words and shell in _SHELLS:
        flags = [i for i, w in enumerate(words[1:], 1) if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", w)]
        return bool(flags) and any(launches_docker(w, path=path, cwd=cwd) for w in words[flags[0] + 1:][:1])
    return False


def _audit(event: str, args) -> None:
    if not _ACTIVE or event not in _LAUNCH_EVENTS:
        return
    at_program, at_argv, at_env, at_cwd = _LAUNCH_EVENTS[event]
    program = args[at_program] if at_program is not None else None
    argv = args[at_argv]
    env = args[at_env] if at_env is not None else None
    path = None
    if isinstance(env, dict):
        found = env.get("PATH", env.get(b"PATH"))
        path = _text(found) if found is not None else os.defpath
    cwd = _text(args[at_cwd]) if at_cwd is not None and args[at_cwd] is not None else None
    if launches_docker(argv, program, path, cwd):
        _ACTIVE[-1].launches.append((event, program, argv))
        raise DockerLaunched(f"a test below e2e started the docker client: {event} "
                             f"{program!r} {argv!r}")


sys.addaudithook(_audit)


def _canary_bin(fake: "FakeDocker", tmp: Path) -> Path:
    """A directory holding a `docker` that only writes down that it ran: put first on PATH, it
    catches a client started by a child process, where the in-process audit hook cannot see."""
    bindir = tmp / "docker-canary-bin"
    bindir.mkdir(exist_ok=True)
    fake.canary_log = tmp / "docker-canary.log"
    canary = bindir / DOCKER_NAME
    canary.write_text(f'#!/bin/sh\necho "$0 $*" >> "{fake.canary_log}"\nexit 127\n')
    canary.chmod(0o755)
    return bindir


class _WhichShutil:
    """`cli.main.shutil` that always finds the (fake) docker client."""

    def __init__(self, real) -> None:
        self._real = real

    def which(self, name, *a, **kw):
        return f"/fake/{name}" if name == DOCKER_NAME else self._real.which(name, *a, **kw)

    def __getattr__(self, name):
        return getattr(self._real, name)


@contextmanager
def fake_docker_installed(monkeypatch, tmp: Path):
    """Answer every `sh([DOCKER, ...])` of `cli.main` from a `FakeDocker` for the body, refuse
    every other start of the docker client (any module, any road: `subprocess`, `os.system`,
    `os.exec*`, `os.posix_spawn`, a shell command line), and put a canary `docker` first on PATH
    for starts made by child processes. The body fails on leaving if the client was started,
    even when the code under test swallowed the `DockerLaunched` it raised."""
    from ralphd.cli import main as cli_main

    fake = FakeDocker()
    real_sh = cli_main.sh

    def sh(cmd, **kw):
        if cmd and cmd[0] == cli_main.DOCKER:
            # Through the product's own decoder, as `sh` reads a real client: an answer set as
            # bytes (`running_reply`, `inspect_error`) is decoded exactly as real output would be.
            return cli_main.decoded_process(
                fake(list(cmd[1:])), keep_line_ends=kw.get("keep_line_ends", False))
        return real_sh(cmd, **kw)

    monkeypatch.setenv("PATH", f"{_canary_bin(fake, tmp)}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("RALPHD_DOCKER", DOCKER_NAME)
    monkeypatch.setattr(cli_main, "DOCKER", DOCKER_NAME)
    monkeypatch.setattr(cli_main, "sh", sh)
    monkeypatch.setattr(cli_main, "shutil", _WhichShutil(shutil))
    monkeypatch.setattr(cli_main, "subprocess", _SubprocessSeam(subprocess, fake))
    _ACTIVE.append(fake)
    try:
        yield fake
    finally:
        _ACTIVE.remove(fake)
    fake.assert_no_launch()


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
            **{k: v for k, v in os.environ.items() if k != "RALPHD_IMAGE"},
            "RALPHD_DOCKER": DOCKER_NAME,
            "RALPHD_REGISTRY": str(self.registry),
            **(env or {}),
        })
        with live_containers(self.fake, live):
            return call_ralphctl_in_process(list(argv), env=full_env, capsys=self.capsys)

    def start(self, run_id: str, *argv: str, env: dict | None = None) -> subprocess.CompletedProcess:
        return self.run("start", "--prd", str(self.prd), "--llm", "none", "--run-id", run_id,
                        *argv, env=env)

    def recorded(self) -> list[list[str]]:
        return [list(a) for a in self.fake.calls]

    def of(self, verb: str) -> list[list[str]]:
        """The docker argv of one verb (`build`, `run`, `image inspect`, ...), in order."""
        if verb == "image inspect":
            return [a for a in self.recorded() if a[:2] == ["image", "inspect"]]
        return [a for a in self.recorded() if a[:1] == [verb]]

    def host_json(self, run_id: str) -> dict:
        import json

        return json.loads((self.registry / "runs" / run_id / "host.json").read_text())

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
