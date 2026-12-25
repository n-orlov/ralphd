"""An in-process `docker` for component tests of `ralphctl`: no process is started, no `STUB_*`
variable is set, and nothing depends on whether the host carries a docker client.

`ralphctl` reaches docker through one function, `cli.main.sh` (and `shutil.which` to tell "docker
said no" from "no docker at all"). `FakeDocker` answers that function's docker argv from a small
in-memory daemon -- its containers (id, name, state, labels, image, binds) and every argv it was
asked -- and `fake_docker_installed` swaps it in for one test. A docker argv that is not answered
here is a failed test, never a silent success.

`docker run` creates a container and `docker rm` forgets it; `ps` (label filters, `-a`,
`--format`) and `inspect` (by id or name) read the same containers. A test seeds others with
`add_container`, or by name through `live`, `exited` and `records`.

A start of the docker client by any other road -- any module, `subprocess` with an argv or a
shell command line, `os.system`, `os.exec*`, `os.posix_spawn` -- is refused by a `sys.audit` hook
with `DockerLaunched` and recorded; a start by a child process runs a canary `docker` put first
on PATH, which only writes down that it ran. Either fails the test, so a change that goes around
`sh` cannot start a client unseen.
"""

from __future__ import annotations

import filecmp
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import types
from collections.abc import MutableSet
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

# The binary name `ralphctl` is pointed at. It is never started: `sh` answers for it.
DOCKER_NAME = "docker"


def job_container_id(name: str) -> str:
    """The id `add_job_container` gives the container of this name."""
    return hashlib.sha256(f"job container {name}".encode()).hexdigest()


def add_job_container(fake: "FakeDocker", registry: Path, run_id: str, *, state: str = "exited",
                      prefix: str = "ralphd") -> "FakeContainer":
    """The job container that `start` of this registry left for `run_id`: its name, its labels and
    its /run/ralphd bind, which are what the owner check reads."""
    name = f"{prefix}-{run_id}"
    return fake.add_container(
        name, state=state, cid=job_container_id(name),
        labels={f"{prefix}.run": run_id, f"{prefix}.role": "job"},
        binds=[f"{registry}/runs/{run_id}:/run/ralphd"])


def reap_listing(run_id: str, prefix: str = "ralphd") -> list[str]:
    """The listing of a host-side reap by label: it filters on the run label alone and prints each
    container's id, its role and reap labels and its name."""
    return ["ps", "-a", "--no-trunc", "--filter", f"label={prefix}.run={run_id}", "--format",
            f'{{{{.ID}}}}\t{{{{.Label "{prefix}.role"}}}}\t{{{{.Label "{prefix}.reap"}}}}\t{{{{.Names}}}}']


def stray_listing(prefix: str = "ralphd") -> list[str]:
    """The listing of `doctor`'s stray search: every container with the installation's run label,
    its id, the run id it carries and its reap label."""
    return ["ps", "-a", "--filter", f"label={prefix}.run", "--format",
            f'{{{{.ID}}}}\t{{{{.Label "{prefix}.run"}}}}\t{{{{.Label "{prefix}.reap"}}}}']


# The three ways a job's caller labels a sibling of its own (PRD A.5): in full, not at all, and with
# the role only. Each sibling is named after its way, and its name is its id.
_SIBLINGS = ("full", "bare", "role")

# (the docker_reap whose proxy handed the creates on, None for no proxy; labels the caller put on all
# three; the siblings a reap of the run then removes)
REAP_CASES = {
    "all": ("all", {}, set(_SIBLINGS)),
    "all, keep=1": ("all", {"ralphd.keep": "1"}, set(_SIBLINGS)),
    "all-but-kept": ("all-but-kept", {}, set(_SIBLINGS)),
    "all-but-kept, keep=1": ("all-but-kept", {"ralphd.keep": "1"}, set()),
    "caller, its own reap=no": ("caller", {"ralphd.reap": "no"}, {"full"}),
    "all, its own reap=no": ("all", {"ralphd.reap": "no"}, set(_SIBLINGS)),
    "no proxy, its own reap=no": (None, {"ralphd.reap": "no"}, set()),
}


def add_siblings(fake: "FakeDocker", run_id: str, reap: str | None = None, *,
                 extra: dict[str, str] | None = None) -> set[str]:
    """Running siblings `full`, `bare` and `role` of the run's job, labelled as the proxy under
    `docker_reap` `reap` hands their creates on (`docker_proxy`'s own rewrite, from an image without
    labels). `reap` None: as their caller gave them -- an older image, or a container from before the
    proxy. `extra` labels are the caller's, on all three. Returns their ids."""
    from ralphd import docker_proxy

    given = {"full": {"ralphd.run": run_id, "ralphd.role": "sibling"}, "bare": {},
             "role": {"ralphd.role": "sibling"}}
    for name in _SIBLINGS:
        body = {"Image": "toolchain", "Labels": {**given[name], **(extra or {})}}
        if reap is not None:
            rules = docker_proxy.Rules(run_id, "/run/proxy.sock", reap=reap)
            docker_proxy._set_labels(body, rules, lambda image: {})
        fake.add_container(name, cid=name, labels=body["Labels"])
    return set(_SIBLINGS)


class DockerLaunched(AssertionError):
    """A test below e2e tried to start the docker client itself."""


def fake_image_id(ref: str) -> str:
    return "sha256:" + hashlib.sha256(ref.encode()).hexdigest()


@dataclass(eq=False)
class FakeContainer:
    """One container of the fake daemon."""

    id: str
    name: str
    state: str = "running"                              # running | exited | created
    labels: dict[str, str] = field(default_factory=dict)
    image: str = ""                                     # the ref it was created from
    binds: list[str] = field(default_factory=list)      # `-v` values, as `HostConfig.Binds`


class _Names(MutableSet):
    """The names of the daemon's containers in one state (`state` None: in any state), as a set.
    Adding a name creates the container, or moves it to that state; discarding it removes it."""

    def __init__(self, fake: "FakeDocker", state: str | None) -> None:
        self._fake, self._state = fake, state

    @classmethod
    def _from_iterable(cls, names):
        return set(names)

    def _container(self, name) -> FakeContainer | None:
        c = self._fake.named(name)
        return c if c is not None and self._state in (None, c.state) else None

    def __contains__(self, name) -> bool:
        return self._container(name) is not None

    def __iter__(self):
        return iter([c.name for c in self._fake.containers if self._state in (None, c.state)])

    def __len__(self) -> int:
        return sum(1 for _ in self)

    def add(self, name: str) -> None:
        c = self._fake.named(name)
        if c is None:
            self._fake.add_container(name, state=self._state or "exited")
        elif self._state is not None:
            c.state = self._state

    def discard(self, name: str) -> None:
        c = self._container(name)
        if c is not None:
            self._fake.containers.remove(c)


class _NameSet:
    """A `FakeDocker` attribute that reads as the `_Names` of one state; assigning a set of
    names replaces the containers of that state."""

    def __init__(self, state: str | None) -> None:
        self._state = state

    def __get__(self, fake, owner=None):
        return self if fake is None else _Names(fake, self._state)

    def __set__(self, fake, names) -> None:
        view, wanted = _Names(fake, self._state), set(names)
        for name in set(view) - wanted:
            view.discard(name)
        for name in wanted - set(view):
            view.add(name)


# The `docker run` options `ralphctl` and ralphd's skills send; another one fails the test.
_RUN_SWITCHES = {"-d", "--detach", "--init", "--rm", "-i", "--interactive", "--privileged",
                 "--read-only"}
_RUN_OPTIONS = {"--name", "--cidfile", "--label", "-l", "-v", "--volume", "-e", "--env",
                "--env-file", "-p", "--publish", "--network", "--ulimit", "--user", "-u",
                "--entrypoint", "--group-add", "--mount", "-w", "--workdir", "--add-host",
                "-m", "--memory", "--cpus", "--shm-size", "--cap-add", "--security-opt",
                "--tmpfs", "--device", "--pids-limit", "--restart", "-h", "--hostname"}
# One `{{...}}` of an `--format` template, as far as the fake renders them.
_TEMPLATE = re.compile(r"\{\{(.*?)\}\}")


def _options(args: list[str], switches: set[str], valued: set[str], verb: str):
    """`args` of one docker verb as `([(option, value)], positionals)`; options end at the first
    positional, and `--option=value` is read as docker reads it."""
    found: list[tuple[str, str]] = []
    i = 0
    while i < len(args) and args[i].startswith("-"):
        option, eq, value = args[i].partition("=")
        if option in switches and not eq:
            found.append((option, ""))
        elif option in valued:
            if not eq:
                i += 1
                value = args[i]
            found.append((option, value))
        else:
            raise AssertionError(f"FakeDocker does not know `docker {verb} {args[i]}`")
        i += 1
    return found, args[i:]


class FakeDocker:
    """The daemon's answers to the docker argv `ralphctl` sends, and the argv it was sent."""

    live = _NameSet("running")     # names of the containers that exist and run
    exited = _NameSet("exited")    # ... that exist and have stopped
    records = _NameSet(None)       # ... that exist at all (a plain `inspect <name>` finds them)

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.containers: list[FakeContainer] = []     # oldest first
        self._made = 0                                # ids handed out; none is used twice
        # When set, what `docker ps` prints, whatever it was asked to filter.
        self.listed: list[str] = []
        self.launches: list[tuple] = []       # client starts the audit hook refused
        self.canary_log: Path | None = None             # what the PATH canary saw run
        # The image cache. None: every image exists (what most tests need); a set: exactly those
        # refs exist, and a successful `docker build -t <ref>` adds its tag (an honest cache).
        self.images: set[str] | None = None
        self.image_ids: dict[str, str] = {}   # a ref's content id; a ref not here answers fake_image_id
        self.image_labels: dict[str, dict[str, str]] = {}  # a ref's labels; a ref not here has none
        self.pull_error: str | None = None    # `docker pull` exits 1 with this stderr
        self.build_lines = 3                  # how many lines of output a build prints
        self.build_fails = False              # a build prints its output and exits 1, without its tag
        self.dockerfiles: list[str] = []      # the text of each build's `-f` file, read as it ran
        self.exit_code = "0"                  # what `inspect --format {{.State.ExitCode}}` answers
        self.logs_out = ""                    # what `docker logs` prints on stdout
        self.logs_err = ""                    # ... and on stderr
        self.ps_error: str | None = None      # `docker ps` exits 1 with this stderr
        self.inspect_error: str | bytes | None = None  # a daemon that refuses every inspect with this stderr
        # what `inspect` of a known container prints instead, whatever its state: the
        # `{{.State.Running}}` form and the whole description alike
        self.running_reply: str | bytes | None = None
        self.rm_error: str | None = None      # `docker rm` exits 1 with this stderr (the container stays)

    def add_container(self, name: str, *, state: str = "running",
                      labels: dict[str, str] | None = None, image: str = "",
                      binds: list[str] | tuple = (), cid: str | None = None) -> FakeContainer:
        """A container the daemon holds; its id is new unless `cid` states it."""
        assert self.named(name) is None, f"the name {name} is already in use"
        if cid is None:
            self._made += 1
            cid = "f" * 64 if self._made == 1 else hashlib.sha256(
                f"container {self._made}".encode()).hexdigest()
        c = FakeContainer(cid, name, state, dict(labels or {}), image, list(binds))
        self.containers.append(c)
        return c

    def named(self, name: str) -> FakeContainer | None:
        return next((c for c in self.containers if c.name == name), None)

    def container(self, ref: str) -> FakeContainer | None:
        """The container `ref` means to docker: its id, its name, or the start of its id."""
        for c in self.containers:
            if ref in (c.id, c.name, f"/{c.name}"):
                return c
        matches = [c for c in self.containers if len(ref) >= 12 and c.id.startswith(ref)]
        return matches[0] if len(matches) == 1 else None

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
        out, rc, err = self._answer(argv)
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

    def _answer(self, argv: list[str]) -> tuple[str, int, str | bytes]:
        """`(stdout, exit status, stderr)` of one docker argv."""
        cmd = argv[0] if argv else ""
        if cmd == "run":
            return self._run(argv[1:])
        if cmd == "ps":
            return self._ps(argv[1:])
        if cmd == "inspect":
            return self._inspect(argv[1:])
        if cmd == "rm":
            return self._rm(argv[1:])
        if cmd == "image" and argv[1:2] == ["inspect"]:
            if not self.has_image(argv[-1]):
                return "", 1, f"Error response from daemon: No such image: {argv[-1]}\n"
            if "--format" in argv and argv[argv.index("--format") + 1] == "{{.Id}}":
                return self.image_id(argv[-1]) + "\n", 0, ""
            if "--format" in argv and argv[argv.index("--format") + 1] == "{{json .Config.Labels}}":
                return json.dumps(self.image_labels.get(argv[-1])) + "\n", 0, ""
            return "", 0, ""
        if cmd == "pull":
            if self.pull_error is not None:
                return "", 1, self.pull_error
            if self.images is not None:
                self.images.add(argv[-1])
            return f"{argv[-1]}\n", 0, ""
        if cmd == "version":
            return "29.5.3\n", 0, ""
        if cmd == "logs":
            return self._tail(argv, self.logs_out), 0, self._tail(argv, self.logs_err)
        if cmd in ("stop", "kill", "network", "volume"):
            return "", 0, ""
        raise AssertionError(f"FakeDocker does not answer `docker {' '.join(argv)}`")

    def _run(self, args: list[str]) -> tuple[str, int, str]:
        given, words = _options(args, _RUN_SWITCHES, _RUN_OPTIONS, "run")
        assert words, f"`docker run {' '.join(args)}` names no image"
        opts = {option: value for option, value in given}
        cidfile = Path(opts["--cidfile"]) if "--cidfile" in opts else None
        if cidfile is not None and cidfile.exists():
            return "", 125, (f"docker: container ID file found, make sure the other container "
                             f"isn't running or delete {cidfile}.")
        holder = self.named(opts.get("--name", ""))
        if holder is not None:
            return "", 125, (f'docker: Error response from daemon: Conflict. The container name '
                             f'"/{holder.name}" is already in use by container "{holder.id}".')
        labels = dict(v.partition("=")[::2] for o, v in given if o in ("--label", "-l"))
        detached = "-d" in opts or "--detach" in opts
        c = self.add_container(
            opts.get("--name") or f"fake_{self._made + 1}", labels=labels, image=words[0],
            state="running" if detached else "exited",
            binds=[v for o, v in given if o in ("-v", "--volume")])
        if cidfile is not None:
            cidfile.write_text(c.id)
        if "--rm" in opts and not detached:
            self.containers.remove(c)      # it has run and is gone
        return (c.id + "\n" if detached else ""), 0, ""

    def _ps(self, args: list[str]) -> tuple[str, int, str]:
        given, words = _options(args, {"-a", "--all", "-q", "--quiet", "-aq", "-qa",
                                       "--no-trunc"}, {"--filter", "-f", "--format"}, "ps")
        assert not words, f"`docker ps` takes no argument: {words}"
        flags = {option for option, _ in given}
        if self.ps_error is not None:
            return "", 1, self.ps_error
        if self.listed:
            return "".join(f"{i}\n" for i in self.listed), 0, ""
        found = list(reversed(self.containers))          # newest first, as docker lists them
        if not flags & {"-a", "--all", "-aq", "-qa"}:
            found = [c for c in found if c.state == "running"]
        for option, value in given:
            if option not in ("--filter", "-f"):
                continue
            kind, _, label = value.partition("=")
            assert kind == "label", f"FakeDocker does not filter `docker ps` by {value}"
            key, eq, want = label.partition("=")
            found = [c for c in found if key in c.labels and (not eq or c.labels[key] == want)]
        short = (lambda c: c.id) if "--no-trunc" in flags else (lambda c: c.id[:12])
        if flags & {"-q", "--quiet", "-aq", "-qa"}:
            return "".join(f"{short(c)}\n" for c in found), 0, ""
        fmt = next((v for o, v in given if o == "--format"), None)
        assert fmt is not None, "FakeDocker does not print the `docker ps` table"
        fmt = fmt.replace("\\t", "\t").replace("\\n", "\n")

        def line(c: FakeContainer) -> str:
            fields = {".ID": short(c), ".Names": c.name, ".Image": c.image, ".State": c.state}

            def value(match) -> str:
                expr = match.group(1).strip()
                label = re.fullmatch(r'\.Label\s+"([^"]*)"', expr)
                if label:
                    return c.labels.get(label.group(1), "")
                assert expr in fields, f"FakeDocker does not print `{{{{{expr}}}}}` of `docker ps`"
                return fields[expr]

            return _TEMPLATE.sub(value, fmt) + "\n"

        return "".join(line(c) for c in found), 0, ""

    def inspection(self, c: FakeContainer) -> dict:
        """What `docker inspect` says of a container: the parts ralphd reads."""
        running = c.state == "running"
        return {"Id": c.id, "Name": f"/{c.name}", "Image": self._image_of(c),
                "State": {"Status": c.state, "Running": running,
                          "ExitCode": 0 if running else int(self.exit_code)},
                "Config": {"Image": c.image, "Labels": dict(c.labels)},
                "HostConfig": {"Binds": list(c.binds)}}

    def _image_of(self, c: FakeContainer) -> str:
        """The image id of a container; one seeded without an image ran the last `docker run`'s."""
        runs = self.calls_of("run")
        ref = c.image or (runs[-1][-1] if runs else "")
        return self.image_id(ref) if ref else ""

    def _inspect(self, args: list[str]) -> tuple[str, int, str | bytes]:
        given, refs = _options(args, set(), {"--format", "-f", "--type"}, "inspect")
        assert refs, "`docker inspect` names no container"
        fmt = next((v for o, v in given if o in ("--format", "-f")), None)
        if self.inspect_error is not None:
            return "", 1, self.inspect_error
        found, errors = [], []
        for ref in refs:
            c = self.container(ref)
            if c is None:
                errors.append(f"Error response from daemon: No such object: {ref}")
            else:
                found.append(c)
        if fmt is None and found and self.running_reply is not None:
            out = self.running_reply
        elif fmt is None:
            out = json.dumps([self.inspection(c) for c in found], indent=4) + "\n"
        else:
            answers = [self._render(fmt, c) for c in found]
            # one answer is handed on as it is: `running_reply` may be bytes
            out = answers[0] if len(answers) == 1 else "".join(answers)
        return out, 1 if errors else 0, "\n".join(errors)

    def _render(self, fmt: str, c: FakeContainer) -> str | bytes:
        if fmt == "{{.State.Running}}" and self.running_reply is not None:
            return self.running_reply
        if fmt == "{{.State.ExitCode}}":
            return f"{self.exit_code}\n"

        def value(match) -> str:
            expr = match.group(1).strip()
            verb, _, rest = expr.partition(" ")
            index = re.fullmatch(r'index\s+(\.[\w.]+)\s+"([^"]*)"', expr)
            path = index.group(1) if index else rest.strip() if verb == "json" else expr
            got: object = self.inspection(c)
            for part in path.lstrip(".").split("."):
                assert isinstance(got, dict) and part in got, \
                    f"FakeDocker does not answer `docker inspect --format {fmt}`"
                got = got[part]
            if index:
                return str(got.get(index.group(2), ""))
            if verb == "json":
                return json.dumps(got)
            return str(got).lower() if isinstance(got, bool) else str(got)

        return _TEMPLATE.sub(value, fmt) + "\n"

    def _rm(self, args: list[str]) -> tuple[str, int, str]:
        given, refs = _options(args, {"-f", "--force", "-v", "--volumes", "-fv"}, set(), "rm")
        force = bool({o for o, _ in given} & {"-f", "--force", "-fv"})
        if self.rm_error is not None:
            return "", 1, self.rm_error
        out, errors = "", []
        for ref in refs:
            c = self.container(ref)
            if c is None:
                if not force:                      # `rm -f` of no container succeeds
                    errors.append(f"Error response from daemon: No such container: {ref}")
            elif c.state == "running" and not force:
                errors.append(f'Error response from daemon: cannot remove container "/{c.name}": '
                              "container is running: stop the container before removing or "
                              "force remove")
            else:
                self.containers.remove(c)
                out += f"{ref}\n"
        return out, 1 if errors else 0, "\n".join(errors)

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
    """`names` exist and run for the body, as `Ctl.run(live=...)` stated them; after it each is
    as it was before, unless the body removed it."""
    before = {name: getattr(fake.named(name), "state", None) for name in names}
    for name in names:
        fake.live.add(name)
    stated = {name: fake.named(name) for name in names}
    try:
        yield fake
    finally:
        for name, c in stated.items():
            if c not in fake.containers:
                continue
            if before[name] is None:
                fake.containers.remove(c)
            else:
                c.state = before[name]


class InProcessCtl:
    """`ralphctl` over a `FakeDocker` and a temp registry: the runner every spend CLI test uses.

    `run` drives `cli.main.main()` in this process (`call_ralphctl_in_process`); `recorded` is the
    docker argv the fake was asked, in order. A job this runner launches has ended, and its
    container is gone, once the command returns -- so that a later `resume` or `status` meets a
    run with no container. A test about what a command leaves behind sets `keep_containers`."""

    keep_containers = False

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
            held = list(self.fake.containers)
            try:
                return call_ralphctl_in_process(list(argv), env=full_env, capsys=self.capsys)
            finally:
                if not self.keep_containers:
                    self.fake.containers[:] = [c for c in self.fake.containers if c in held]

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
