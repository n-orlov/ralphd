"""The engine starts the docker proxy (PRD A.3): when, as whom, on which socket, and exit code 6.

The engine is its own entry point, `amain()`, run in this process with scripted hats; the proxy is
the real module in a process of its own, or a stub command where a start has to fail. The raw docker
socket is a unix socket of this process. Real uid 0 is simulated as
`tests/component/container/test_engine_uid_boundary.py` does, with a stand-in for the kernel's part.
"""

from __future__ import annotations

import asyncio
import errno
import fcntl
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from ralphd.engine import config as config_mod
from ralphd.engine import docker_access, privsep
from ralphd.engine import main as main_mod
from ralphd.engine import skills as skills_mod
from ralphd.engine import state as state_mod
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.state import RunDir
from tests.component.engine.test_engine_finishing_state import _events, _finish_task, _plan, _review_ok
from tests.conftest import DEFAULT_SUPERVISOR_CFG, ScriptedRunner, _patch_sleep_for_this_test, attach_runner
from tests.docker_proxy_rig import BOUND_S, FakeDaemon, Stream
from tests.event_wait import scaled

AGENT_UID, AGENT_GID = os.getuid(), os.getgid()
RUN_ID = "r-proxy"
HOST_DIR = "/srv/sockets/r-proxy"
HOST_SOCK = "/srv/host/docker.sock"
#: A group that is not this process's, for the runs whose user has no second group to give.
FOREIGN_GID = 4242


def _connect(path: Path) -> socket.socket:
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(scaled(BOUND_S))
    try:
        client.connect(str(path))
    except OSError:
        client.close()
        raise
    return client


def _state_of(path: Path) -> str:
    """What a client finds at ``path``: "answers", or why not."""
    try:
        client = _connect(path)
    except OSError as exc:
        return errno.errorcode[exc.errno]
    with client:
        stream = Stream(client)
        stream.send(b"OPTIONS * HTTP/1.1\r\nHost: docker\r\n\r\n")
        head, _ = stream.message()
    return "answers" if head.startswith(b"HTTP/1.1 400 ") else head.decode()


class Box:
    """One job container as the engine sees it: config, run directory, workspace and, with docker
    access, the two socket directories."""

    def __init__(self, root: Path, monkeypatch):
        self.monkeypatch = monkeypatch
        self.cfg, self.run_dir, self.ws, self.home = (root / n for n in ("cfg", "run", "ws", "home"))
        self.raw_dir, self.proxy_dir = root / "raw", root / "proxy"
        for d in (self.cfg, self.run_dir, self.ws, self.home, self.raw_dir, self.proxy_dir):
            d.mkdir()
        self.raw, self.socket = self.raw_dir / "host.sock", self.proxy_dir / "docker.sock"
        self.daemon = FakeDaemon(str(self.raw))
        (self.cfg / "prd.md").write_text("# PRD\n\nDo the thing.\n")
        (self.cfg / "job.yaml").write_text(json.dumps({
            "run_id": RUN_ID, "on_complete": "exit", "iterations": 10, "max_approaches": 1,
            "vigilant": False, "infra_outage_budget_s": 1000.0, **DEFAULT_SUPERVISOR_CFG}))
        for mod in (config_mod, main_mod, skills_mod):
            monkeypatch.setattr(mod, "CONFIG_DIR", self.cfg)
        monkeypatch.setattr(docker_access, "RAW_SOCKET_DIR", self.raw_dir)
        monkeypatch.setattr(docker_access, "PROXY_DIR", self.proxy_dir)
        for var, value in {
                "HOME": self.home, "RALPHD_RUN_DIR": self.run_dir, "RALPHD_WORKSPACE_DIR": self.ws,
                "RALPHD_PORT": "0", "RALPHD_BIND": "127.0.0.1",
                "RALPHD_TASK_RECORD_DIR": root / "no-record-mount",
                "RALPHD_RUN_SECRETS_DIR": root / "secrets",
                "RALPHD_HOST_DOCKER_PROXY_DIR": HOST_DIR}.items():
            monkeypatch.setenv(var, str(value))
        #: What each look at a moment of the run found, in the order the moments came.
        self.seen: list[tuple[str, str]] = []
        self.at_first_hat = lambda: None
        self.spawned: list[subprocess.Popen] = []
        real_popen = subprocess.Popen

        def popen(argv, *args, **kwargs):
            process = real_popen(argv, *args, **kwargs)
            if "--listen-fd" in argv:
                self.spawned.append(process)
            return process

        monkeypatch.setattr(subprocess, "Popen", popen)
        real_update = RunDir.update_status

        def update_status(run, **patch):
            if "createdAt" in patch:
                self.seen.append(("createdAt", _state_of(self.socket)))
            return real_update(run, **patch)

        monkeypatch.setattr(RunDir, "update_status", update_status)
        box = self

        def first_hat(sup, prompt):
            box.seen.append(("planning", _state_of(box.socket)))
            box.at_first_hat()
            return _plan(sup)

        class Scripted(LoopSupervisor):
            def __init__(self, cfg, run, workspace):
                super().__init__(cfg, run, workspace)
                attach_runner(self, ScriptedRunner({
                    "planning": [first_hat],
                    "worker": [lambda sup, prompt: _finish_task(sup)],
                    "review": [lambda sup, prompt: _review_ok(sup)]}))

        monkeypatch.setattr(main_mod, "LoopSupervisor", Scripted)
        _patch_sleep_for_this_test()

    def engine(self) -> int:
        return asyncio.run(asyncio.wait_for(main_mod.amain(), scaled(60.0)))

    def stale_socket(self) -> None:
        """What an earlier engine leaves: a socket file nothing listens on."""
        with socket.socket(socket.AF_UNIX) as left:
            left.bind(str(self.socket))

    def events(self, type_: str) -> list[dict]:
        return _events(self.run_dir, type_)

    def status(self) -> dict:
        path = self.run_dir / "status.json"
        return json.loads(path.read_text()) if path.exists() else {}


@pytest.fixture
def box(monkeypatch):
    root = Path(tempfile.mkdtemp(prefix="de-"))  # a unix socket's path is short
    made = Box(root, monkeypatch)
    try:
        yield made
        assert all(p.poll() is not None for p in made.spawned), "a proxy outlived its engine"
        os.chmod(made.raw_dir, 0o700)
        made.daemon.close()
        assert made.daemon.errors == []
    finally:
        for process in made.spawned:
            if process.poll() is None:
                process.kill()
                process.wait()
        os.chmod(made.raw_dir, 0o700)
        shutil.rmtree(root, ignore_errors=True)


class Root:
    """Real uid 0, as far as the engine can tell: the uid triple it switches, and a raw socket
    directory that the agent's uid cannot enter once it is root's with mode 0700."""

    def __init__(self, box: Box):
        self.ruid, self.euid, self.suid = 0, AGENT_UID, 0
        self.raw_dir, self.roots, self.mode = box.raw_dir, False, 0o755
        #: The order of the raised window and of what happens in and around it.
        self.log: list[str] = []
        monkeypatch = box.monkeypatch
        real_chown, real_chmod = os.chown, os.chmod
        self._chmod = real_chmod

        def chown(path, uid, gid, **kwargs):
            if uid != 0:
                return real_chown(path, uid, gid, **kwargs)
            if Path(path) == self.raw_dir:
                self.roots = True
                self.log.append("raw directory to root")

        def chmod(path, mode, **kwargs):
            if isinstance(path, int) or Path(path) != self.raw_dir:
                return real_chmod(path, mode, **kwargs)
            self.mode = mode
            self.log.append(f"raw directory mode {mode:o}")
            self._enforce()

        monkeypatch.setattr(os, "chown", chown)
        monkeypatch.setattr(os, "chmod", chmod)
        monkeypatch.setattr(os, "getuid", lambda: self.ruid)
        monkeypatch.setattr(os, "geteuid", lambda: self.euid)
        monkeypatch.setattr(os, "getresuid", lambda: (self.ruid, self.euid, self.suid))
        monkeypatch.setattr(os, "setresuid", self.setresuid)
        monkeypatch.setattr(privsep, "agent_identity",
                            lambda: privsep.AgentIdentity("agent", AGENT_UID, AGENT_GID))

    def setresuid(self, ruid, euid, suid):
        if euid != self.euid:
            self.euid = euid
            self.log.append("raised" if euid == 0 else "lowered")
            self._enforce()

    def _enforce(self):
        if self.roots:
            self._chmod(self.raw_dir, self.mode if self.euid == 0 or self.mode & 0o007 else 0)


# --- when ----------------------------------------------------------------------------------------

def test_the_proxy_is_up_before_created_at_and_before_the_first_hat(box):
    box.stale_socket()
    assert _state_of(box.socket) == "ECONNREFUSED"

    assert box.engine() == 0

    assert box.seen[:2] == [("createdAt", "answers"), ("planning", "answers")]
    assert len(box.spawned) == 1
    assert _state_of(box.socket) == "ECONNREFUSED"  # gone with the engine


def test_the_proxy_runs_under_the_runs_rules(box):
    box.monkeypatch.setenv("RALPHD_RUN_LABEL_PREFIX", "other")
    box.monkeypatch.setenv("RALPHD_DOCKER_REAP", "all")
    box.monkeypatch.setenv("RALPHD_HOST_DOCKER_SOCK", HOST_SOCK)
    create = json.dumps({"Image": "x", "HostConfig": {"Binds": [f"{HOST_SOCK}:/s.sock"]}}).encode()
    answered = []

    def send():
        with _connect(box.socket) as client:
            stream = Stream(client)
            stream.send(b"POST /containers/create HTTP/1.1\r\nHost: docker\r\n"
                        + f"Content-Length: {len(create)}\r\n\r\n".encode() + create)
            answered.append(stream.message()[0].split(b"\r\n")[0])

    box.at_first_hat = send

    assert box.engine() == 0

    assert answered == [b"HTTP/1.1 200 OK"]
    sent = json.loads(box.daemon.requests[-1].partition(b"\r\n\r\n")[2])
    assert sent["Labels"]["other.run"] == RUN_ID and sent["Labels"]["other.role"] == "sibling"
    assert sent["HostConfig"]["Binds"] == [f"{HOST_DIR}/docker.sock:/s.sock"]
    assert [(e["mode"], e["labelPrefix"], e["reap"]) for e in box.events("docker_access.labels")] \
        == [("unprotected", "other", "all")]


def test_an_engine_refused_the_lock_leaves_the_socket_alone(box):
    box.stale_socket()
    before = box.socket.lstat()
    box.monkeypatch.setattr(state_mod, "ACQUIRE_LOCK_TIMEOUT_S", 0.0)
    with open(box.run_dir / ".lock", "a+") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)

        assert box.engine() == main_mod.EXIT_RUN_DIR_LOCKED

    after = box.socket.lstat()
    assert (after.st_ino, after.st_mode, after.st_gid, after.st_ctime_ns) == \
        (before.st_ino, before.st_mode, before.st_gid, before.st_ctime_ns)
    assert box.spawned == []


# --- the listening socket ------------------------------------------------------------------------

@pytest.mark.parametrize("enforced", [False, True], ids=["unprotected", "enforced"])
def test_the_socket_is_the_agents_with_the_raw_sockets_group_and_mode_0660(box, enforced):
    monkeypatch = box.monkeypatch
    group = next((g for g in os.getgroups() if g != os.getegid()), None)
    if group is None:  # this user can give a file no other group: the raw socket reports one
        group, real_stat = FOREIGN_GID, os.stat

        def stat_(path, *args, **kwargs):
            found = real_stat(path, *args, **kwargs)
            if not isinstance(path, int) and os.fspath(path) == str(box.raw):
                return os.stat_result(tuple(found[:5]) + (FOREIGN_GID,) + tuple(found[6:]))
            return found

        monkeypatch.setattr(os, "stat", stat_)
    else:
        os.chown(box.raw, -1, group)
    assert group != os.getegid()
    calls, real_lchown = [], os.lchown

    def lchown(path, uid, gid):
        calls.append((Path(path), uid, gid))
        if gid != FOREIGN_GID:
            real_lchown(path, uid, gid)

    monkeypatch.setattr(os, "lchown", lchown)
    if enforced:
        Root(box)
    found = []

    def look():
        found.append(box.socket.lstat())

    box.at_first_hat = look

    assert box.engine() == 0

    assert calls == [(box.socket, AGENT_UID, group)]
    socket_at = found[0]
    assert stat.S_ISSOCK(socket_at.st_mode)
    assert stat.S_IMODE(socket_at.st_mode) == 0o660
    assert socket_at.st_uid == AGENT_UID
    if group != FOREIGN_GID:
        assert socket_at.st_gid == group


# --- as whom -------------------------------------------------------------------------------------

#: A credentials setup script: what it can reach of the two sockets, and as whom it runs.
SETUP = """#!{python}
import json, socket
found = {{}}
for name, path in (("raw", {raw!r}), ("proxy", {proxy!r})):
    client = socket.socket(socket.AF_UNIX)
    try:
        client.connect(path)
        found[name] = "open"
    except OSError as exc:
        found[name] = type(exc).__name__
json.dump(found, open("reached.json", "w"))
"""


def _setup_script(box: Box) -> list[dict]:
    """Give the run a setup script; the returned list gets the arguments it is started with."""
    script = box.cfg / "creds" / "setup.sh"
    script.parent.mkdir()
    script.write_text(SETUP.format(python=sys.executable, raw=str(box.raw), proxy=str(box.socket)))
    script.chmod(0o755)
    started, real_run = [], subprocess.run

    def run(argv, *args, **kwargs):
        if argv[0] == str(script):
            started.append(kwargs)
        return real_run(argv, *args, **kwargs)

    box.monkeypatch.setattr(subprocess, "run", run)
    return started


def test_enforced_shuts_the_raw_socket_before_the_setup_script_and_spawns_as_root(box):
    box.stale_socket()
    started = _setup_script(box)
    root = Root(box)
    real_popen, real_await = subprocess.Popen, docker_access._await_answer

    def popen(argv, *args, **kwargs):
        if "--listen-fd" in argv:
            root.log.append(f"spawn with euid {root.euid}")
        elif str(argv[0]).endswith("setup.sh"):
            root.log.append("setup script")
        return real_popen(argv, *args, **kwargs)

    def awaited(process, path):
        root.log.append(f"wait with euid {'0' if root.euid == 0 else 'agent'}")
        return real_await(process, path)

    box.monkeypatch.setattr(subprocess, "Popen", popen)
    box.monkeypatch.setattr(docker_access, "_await_answer", awaited)

    assert box.engine() == 0

    log = root.log
    shut = log.index("raw directory mode 700")
    assert log[shut - 1] == "raw directory to root" and shut < log.index("setup script")
    assert (root.roots, root.mode) == (True, 0o700)
    spawn = log.index("spawn with euid 0")
    assert log[spawn - 1:spawn + 3] == ["raised", "spawn with euid 0", "lowered", "wait with euid agent"]
    # The script: denied the raw socket, no proxy yet, and dropped to the agent in full.
    assert json.loads((box.home / "reached.json").read_text()) == \
        {"raw": "PermissionError", "proxy": "ConnectionRefusedError"}
    assert [(k.get("user"), k.get("group")) for k in started] == [(AGENT_UID, AGENT_GID)]
    assert [e["mode"] for e in box.events("docker_access.labels")] == ["enforced"]


def test_unprotected_runs_the_proxy_as_the_containers_user(box):
    started = _setup_script(box)
    box.daemon.handle = lambda stream: None  # the script connects and says nothing
    mode = stat.S_IMODE(box.raw_dir.stat().st_mode)

    assert box.engine() == 0

    assert json.loads((box.home / "reached.json").read_text())["raw"] == "open"

    assert stat.S_IMODE(box.raw_dir.stat().st_mode) == mode  # nothing is shut
    assert [("user" in k, "group" in k) for k in started] == [(False, False)]
    assert len(box.spawned) == 1
    assert [e["mode"] for e in box.events("docker_access.labels")] == ["unprotected"]


# --- a proxy that cannot start -------------------------------------------------------------------

def _stub(box: Box, program: str) -> None:
    box.monkeypatch.setattr(docker_access, "PROXY_COMMAND", [sys.executable, "-I", "-c", program])


def _no_raw_socket(box):
    box.monkeypatch.setattr(docker_access, "RAW_SOCKET_NAME", "absent.sock")


def _raw_is_a_file(box):
    (box.raw_dir / "file").write_text("")
    box.monkeypatch.setattr(docker_access, "RAW_SOCKET_NAME", "file")


def _unknown_reap(box):
    box.monkeypatch.setenv("RALPHD_DOCKER_REAP", "some")


def _bad_prefix(box):
    box.monkeypatch.setenv("RALPHD_RUN_LABEL_PREFIX", "No Such")


def _no_program(box):
    box.monkeypatch.setattr(docker_access, "PROXY_COMMAND", [str(box.ws / "absent")])


def _ends_at_once(box):
    _stub(box, "import sys; sys.exit(3)")


def _never_answers(box):
    box.monkeypatch.setattr(docker_access, "READY_TIMEOUT_S", 0.2)
    _stub(box, "import signal; signal.pause()")


def _no_socket_directory(box):
    box.monkeypatch.setattr(docker_access, "PROXY_DIR", box.proxy_dir / "absent")


@pytest.mark.parametrize(("break_it", "says"), [
    (_no_raw_socket, "docker socket cannot be read"),
    (_raw_is_a_file, "is not a socket"),
    (_unknown_reap, "RALPHD_DOCKER_REAP"),
    (_bad_prefix, "RALPHD_RUN_LABEL_PREFIX"),
    (_no_socket_directory, "cannot listen at"),
    (_no_program, "cannot be run"),
    (_ends_at_once, "ended with status 3"),
    (_never_answers, "did not answer"),
], ids=["no_raw_socket", "raw_is_a_file", "unknown_reap", "bad_prefix", "no_socket_directory",
        "no_program", "ends_at_once", "never_answers"])
def test_a_proxy_that_cannot_start_ends_the_engine_with_code_6(box, capsys, break_it, says):
    break_it(box)

    assert box.engine() == main_mod.EXIT_DOCKER_PROXY == 6

    reason = capsys.readouterr().err
    assert "the docker proxy could not start" in reason and says in reason, reason
    assert [e for e in box.events("log")
            if e.get("level") == "error" and says in e["message"]], box.events("log")
    assert box.seen == []  # no hat, and not the write that sets createdAt
    assert "createdAt" not in box.status()
    assert not (box.run_dir / "iterations").exists() or not list((box.run_dir / "iterations").iterdir())
    assert box.events("state") == []
    assert box.events("docker_access.labels") == []


def test_a_raw_socket_directory_that_cannot_be_shut_ends_before_the_setup_script(box, capsys):
    started = _setup_script(box)
    Root(box)
    box.monkeypatch.setattr(docker_access, "RAW_SOCKET_DIR", box.raw_dir / "absent")

    def chown(path, uid, gid, **kwargs):
        raise OSError(errno.ENOENT, "No such file or directory", str(path))

    box.monkeypatch.setattr(os, "chown", chown)

    assert box.engine() == 6

    assert "cannot be made root's alone" in capsys.readouterr().err
    assert started == [] and box.spawned == [] and "createdAt" not in box.status()


# --- without docker access -----------------------------------------------------------------------

def test_a_run_without_docker_access_starts_no_proxy_and_writes_no_event(box):
    box.monkeypatch.delenv("RALPHD_HOST_DOCKER_PROXY_DIR")
    mode = stat.S_IMODE(box.raw_dir.stat().st_mode)
    Root(box)

    assert box.engine() == 0

    assert box.spawned == [] and not box.socket.exists()
    assert box.events("docker_access.labels") == []
    assert stat.S_IMODE(box.raw_dir.stat().st_mode) == mode
