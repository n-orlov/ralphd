"""The engine's half of docker access: it starts the labelling proxy (PRD A.3).

With ``RALPHD_HOST_DOCKER_PROXY_DIR`` set, the launcher mounted the host daemon's socket at
``/run/ralphd-docker/host.sock`` and a directory of this run's own at ``/run/ralphd-docker-proxy``.
The engine opens the listening socket ``docker.sock`` in that directory and hands it to
`ralphd.docker_proxy`, which runs as a process of its own.

With real uid 0 the run is ``enforced``: the proxy runs as root, started inside `privsep`'s raised
window, and the raw socket's directory is root's with mode ``0700``, so nothing that runs as the
agent can open it. Without it the run is ``unprotected``: the proxy runs as the container's user.

A proxy that cannot start is `ProxyStartError`. There is no fallback to the raw socket.
"""

from __future__ import annotations

import os
import select
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

from .. import docker_proxy, siblings
from . import privsep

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


class DockerProxy:
    """A running proxy. `labels` is what the run's ``docker_access.labels`` event says."""

    def __init__(self, process: subprocess.Popen, listener: socket.socket, labels: dict):
        self.process = process
        self.listener = listener
        self.labels = labels

    def stop(self) -> None:
        self.process.terminate()
        try:
            self.process.wait(_STOP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.listener.close()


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
    try:
        # The window covers the spawn alone: the child keeps root, the engine drops it at once.
        with privsep.root_for_write():
            process = subprocess.Popen(argv, pass_fds=(listener.fileno(),), cwd="/",
                                       stdin=subprocess.DEVNULL, start_new_session=True,
                                       env={"PATH": os.defpath})
    except OSError as exc:
        listener.close()
        raise ProxyStartError(f"the docker proxy cannot be run: {exc}") from exc
    started = DockerProxy(process, listener,
                          {"mode": mode(), "labelPrefix": prefix, "reap": reap})
    try:
        _await_answer(process, path)
    except ProxyStartError:
        started.stop()
        raise
    return started
