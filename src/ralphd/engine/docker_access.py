"""The engine's half of docker access: it starts the labelling proxy (PRD A.3).

With ``RALPHD_HOST_DOCKER_PROXY_DIR`` set, the launcher mounted the host daemon's socket at
``/run/ralphd-docker/host.sock`` and a directory of this run's own at ``/run/ralphd-docker-proxy``.
The engine opens the listening socket ``docker.sock`` in that directory and hands it to
`ralphd.docker_proxy`, which runs as a process of its own. The proxy inherits that socket and the
write end of a pipe, nothing else. It reports on the pipe, the engine writes the events, and the
pipe's end is how the engine learns that the proxy died and starts another on the same socket.

With real uid 0 the run is ``enforced``: the proxy runs as root, started inside `privsep`'s raised
window, and the raw socket's directory is root's with mode ``0700``, so nothing that runs as the
agent can open it. Without it the run is ``unprotected``: the proxy runs as the container's user.

A proxy that cannot start is `ProxyStartError`. There is no fallback to the raw socket.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import select
import socket
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from .. import docker_proxy, siblings
from . import privsep
from .redact import scrub_text

log = logging.getLogger("ralphd.docker_access")

#: Where the launcher mounts the raw socket, and the directory the proxy listens in.
RAW_SOCKET_DIR = Path("/run/ralphd-docker")
RAW_SOCKET_NAME = "host.sock"
PROXY_DIR = Path("/run/ralphd-docker-proxy")
PROXY_SOCKET_NAME = "docker.sock"
#: The proxy's command line, before its arguments. ``-I``: neither the current directory, a
#: ``PYTHON*`` variable nor the user's site-packages may choose what runs, perhaps as root.
PROXY_COMMAND = [sys.executable, "-I", "-m", "ralphd.docker_proxy"]
#: How long a started proxy may take to answer its first request.
READY_TIMEOUT_S = 30.0
_STOP_TIMEOUT_S = 5.0
#: A replacement that lasted this long was no part of a crash loop.
STEADY_S = 60.0
#: The longest wait before the next replacement in a crash loop.
MAX_RESTART_DELAY_S = 30.0
#: The longest line of the pipe that is kept, and the longest value of a report that is written.
_MAX_LINE_BYTES = 8192
_MAX_VALUE_CHARS = 512
#: The reports the engine writes as events, with the fields it takes from each: never more.
_REPORTS = {"docker_proxy.unlabelled": ("route", "reason")}
#: Answered by the proxy itself (the target does not start with "/"), whatever the daemon does.
_READY_PROBE = b"OPTIONS * HTTP/1.1\r\nHost: docker\r\nConnection: close\r\n\r\n"


class ProxyStartError(Exception):
    """The docker proxy could not be started; the message says why."""


def wanted() -> bool:
    """Did the launcher ask this engine to run the proxy?"""
    return bool(os.environ.get("RALPHD_HOST_DOCKER_PROXY_DIR"))


def mode() -> str:
    return "enforced" if os.getuid() == 0 else "unprotected"


def shut_raw_socket_dir() -> None:
    """In an ``enforced`` run, make the raw socket's directory root's alone. Has to run before the
    first process that runs as the agent."""
    if mode() != "enforced":
        return
    try:
        with privsep.root_for_write():
            os.chown(RAW_SOCKET_DIR, 0, 0)
            os.chmod(RAW_SOCKET_DIR, 0o700)
    except OSError as exc:
        raise ProxyStartError(f"{RAW_SOCKET_DIR} cannot be made root's alone: {exc}") from exc


def _clock():
    """What times the restarts: an object with ``time()`` and ``call_later()``."""
    return asyncio.get_running_loop()


class DockerProxy:
    """The run's proxy: the listening socket and the process that serves it now. `labels` is what
    the run's ``docker_access.labels`` event says.

    After `supervise`, a proxy that dies is replaced on the same socket, so a mount that holds the
    socket file keeps working. The first death in a while is answered at once, further ones after
    1, 2, 4 and up to `MAX_RESTART_DELAY_S` seconds. Everything here runs on the engine's event
    loop: a raised window is the whole process's, so no other thread may open this one.
    """

    def __init__(self, argv: list[str], listener: socket.socket, labels: dict):
        self.argv = argv  # all but the pipe's descriptor, which is new for every process
        self.listener = listener
        self.labels = labels
        self.process: subprocess.Popen | None = None
        self._pipe: int | None = None  # the read end
        self._partial = b""
        self._emit: Callable[..., object] | None = None
        self._clock = None
        self._pending = None  # the timer of a delayed restart
        self._spawned_at = 0.0
        self._quick_deaths = 0

    def spawn(self) -> None:
        """Start a process on the listening socket. ``OSError`` if it cannot be run."""
        read_fd, write_fd = os.pipe()
        try:
            # The window covers the spawn alone: the child keeps root, the engine drops it at once.
            with privsep.root_for_write():
                self.process = subprocess.Popen(
                    [*self.argv, "--report-fd", str(write_fd)],
                    pass_fds=(self.listener.fileno(), write_fd), cwd="/", start_new_session=True,
                    # What it prints goes down the pipe too: no descriptor of the engine's own.
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=write_fd,
                    env={"PATH": os.defpath})
        except OSError:
            os.close(read_fd)
            raise
        finally:
            os.close(write_fd)
        os.set_blocking(read_fd, False)
        self._pipe, self._partial = read_fd, b""

    def supervise(self, emit: Callable[..., object]) -> None:
        """Write the proxy's reports with ``emit`` and replace a proxy that dies."""
        self._emit = emit
        self._clock = _clock()
        self._spawned_at = self._clock.time()
        self._watch()

    def stop(self) -> None:
        """End the process, write what it still reported and close the socket. Safe to repeat."""
        if self._pending is not None:
            self._pending.cancel()
            self._pending = None
        if self._pipe is not None and self._emit is not None:
            asyncio.get_running_loop().remove_reader(self._pipe)
        if self.process is not None:
            self.process.terminate()
            self._wait()
        if self._pipe is not None:
            while self._read():
                pass
            self._close_pipe()
        self.listener.close()

    def _watch(self) -> None:
        asyncio.get_running_loop().add_reader(self._pipe, self._on_readable)

    def _on_readable(self) -> None:
        if self._read() is None:  # the pipe's end: only the proxy held the other one
            asyncio.get_running_loop().remove_reader(self._pipe)
            self._close_pipe()
            self._died()

    def _read(self) -> bool | None:
        """Take in one block of the pipe: True if there was one, False if nothing is there now,
        None at the pipe's end."""
        try:
            data = os.read(self._pipe, 65536)
        except BlockingIOError:
            return False
        if not data:
            return None
        *lines, rest = (self._partial + data).split(b"\n")
        self._partial = rest[-_MAX_LINE_BYTES:]
        for line in lines:
            self._relay(line)
        return True

    def _relay(self, line: bytes) -> None:
        """A report becomes its event; any other line is the proxy's own output, for the log."""
        try:
            report = json.loads(line)
            event, data = report["event"], report["data"]
            fields = {name: data[name][:_MAX_VALUE_CHARS] for name in _REPORTS[event]
                      if isinstance(data.get(name), str)}
        except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
            if line.strip():
                log.warning("docker proxy: %s", scrub_text(line.decode("utf-8", "replace")))
            return
        self._write(event, **fields)

    def _write(self, event: str, **fields) -> None:
        if self._emit is None:
            return
        try:
            self._emit(event, **fields)
        except OSError as exc:  # supervision goes on without the event
            log.error("cannot write the %s event: %s", event, exc)

    def _close_pipe(self) -> None:
        if self._partial:
            self._relay(self._partial)
            self._partial = b""
        os.close(self._pipe)
        self._pipe = None

    def _wait(self) -> int:
        try:
            return self.process.wait(_STOP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            self.process.kill()
            return self.process.wait()

    def _died(self) -> None:
        status = self._wait()
        log.warning("the docker proxy ended with status %d", status)
        if self._clock.time() - self._spawned_at >= STEADY_S:
            self._quick_deaths = 0
        self._restart_later(status)

    def _restart_later(self, status: int) -> None:
        delay = (min(2.0 ** (self._quick_deaths - 1), MAX_RESTART_DELAY_S)
                 if self._quick_deaths else 0.0)
        self._quick_deaths += 1
        if delay:
            self._pending = self._clock.call_later(delay, self._restart, status)
        else:
            self._restart(status)

    def _restart(self, status: int) -> None:
        """Start the replacement of a proxy that ended with ``status``."""
        self._pending = None
        try:
            self.spawn()
        except OSError as exc:
            log.error("the docker proxy cannot be run again: %s", exc)
            self._restart_later(status)
            return
        self._spawned_at = self._clock.time()
        self._write("docker_proxy.restarted", exitStatus=status)
        self._watch()


def _raw_socket_group(path: Path) -> int:
    try:
        with privsep.root_for_write():
            found = os.stat(path)
    except OSError as exc:
        raise ProxyStartError(f"the host's docker socket cannot be read: {exc}") from exc
    if not stat.S_ISSOCK(found.st_mode):
        raise ProxyStartError(f"{path} is not a socket")
    return found.st_gid


def _listen(path: Path, group: int) -> socket.socket:
    """The listening socket at ``path``, owned by the agent's user, with ``group`` and mode 0660."""
    owner = os.geteuid()  # the agent's uid: read outside a raised window
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        path.unlink(missing_ok=True)  # an earlier engine's
        umask = os.umask(0o117)  # the socket is born 0660: no chmod that could follow a link
        try:
            listener.bind(str(path))
        finally:
            os.umask(umask)
        listener.listen(128)
        with privsep.root_for_write():
            os.lchown(path, owner, group)
    except OSError as exc:
        listener.close()
        raise ProxyStartError(f"cannot listen at {path}: {exc}") from exc
    return listener


def _await_answer(process: subprocess.Popen, path: Path) -> None:
    """Return once the proxy behind ``path`` answers a request."""
    deadline = time.monotonic() + READY_TIMEOUT_S
    answer = b""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        try:
            client.settimeout(READY_TIMEOUT_S)
            client.connect(str(path))
            client.sendall(_READY_PROBE)
            while not answer.startswith(b"HTTP/1."):
                if select.select([client], [], [], 0.05)[0]:
                    data = client.recv(64)
                    if not data:
                        raise ProxyStartError("the docker proxy closed without an answer")
                    answer += data
                    continue
                if process.poll() is not None:
                    raise ProxyStartError(f"the docker proxy ended with status {process.returncode} "
                                          "before it answered")
                if time.monotonic() >= deadline:
                    raise ProxyStartError(
                        f"the docker proxy did not answer within {READY_TIMEOUT_S:g} s")
        except OSError as exc:
            raise ProxyStartError(f"the docker proxy does not answer: {exc}") from exc


def start(run_id: str) -> DockerProxy:
    """Start the proxy and wait until it answers."""
    env = os.environ
    prefix = siblings.job_label_prefix()
    reap = env.get("RALPHD_DOCKER_REAP") or docker_proxy.REAP_VALUES[0]
    if not siblings.valid_label_prefix(prefix):
        raise ProxyStartError(f"RALPHD_RUN_LABEL_PREFIX is not a label prefix: {prefix!r}")
    if reap not in docker_proxy.REAP_VALUES:
        raise ProxyStartError(f"RALPHD_DOCKER_REAP is none of "
                              f"{', '.join(docker_proxy.REAP_VALUES)}: {reap!r}")
    upstream = RAW_SOCKET_DIR / RAW_SOCKET_NAME
    path = PROXY_DIR / PROXY_SOCKET_NAME
    listener = _listen(path, _raw_socket_group(upstream))
    argv = [*PROXY_COMMAND,
            "--listen-fd", str(listener.fileno()),
            "--upstream", str(upstream),
            "--run-id", run_id,
            "--proxy-socket",
            os.path.join(env["RALPHD_HOST_DOCKER_PROXY_DIR"], PROXY_SOCKET_NAME),
            "--prefix", prefix,
            "--reap", reap]
    if env.get("RALPHD_HOST_DOCKER_SOCK"):
        argv += ["--host-socket", env["RALPHD_HOST_DOCKER_SOCK"]]
    started = DockerProxy(argv, listener,
                          {"mode": mode(), "labelPrefix": prefix, "reap": reap})
    try:
        started.spawn()
    except OSError as exc:
        listener.close()
        raise ProxyStartError(f"the docker proxy cannot be run: {exc}") from exc
    try:
        _await_answer(started.process, path)
    except ProxyStartError:
        started.stop()
        raise
    return started
