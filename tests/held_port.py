"""A port for a real engine that a test starts through the stub docker.

`ralphctl start` picks a port by binding port 0 and closing the socket again. A docker daemon that
finds the port taken by then refuses, and the CLI tries another. The stub docker takes any port and
the engine binds it a moment later, so any process that the kernel gives that port in between (a
parallel test's client connection is enough) leaves the run without an API.

`held_port` hands out a port the kernel gives to nobody: one outside its range for port 0 and
outgoing connections. The port is held against other test processes by a lock on a file, for as long
as this process lives, so no two tests get the same one either.
"""

from __future__ import annotations

import fcntl
import os
import socket
import tempfile
from pathlib import Path

LOWEST = 10000  # above the ports that services on a host commonly use
_RANGE_FILE = Path("/proc/sys/net/ipv4/ip_local_port_range")
_held: list[int] = []  # the lock files' descriptors, open until the process ends


def kernel_range() -> range:
    """The ports the kernel picks from by itself (Linux's default where it does not say)."""
    try:
        low, high = map(int, _RANGE_FILE.read_text().split())
    except (OSError, ValueError):
        low, high = 32768, 60999
    return range(low, high + 1)


def _free(port: int) -> bool:
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("0.0.0.0", port))
        except OSError:
            return False
    return True


def held_port() -> int:
    locks = Path(tempfile.gettempdir()) / f"ralphd-test-ports-{os.getuid()}"
    locks.mkdir(exist_ok=True)
    kernels = kernel_range()
    for port in range(LOWEST, 65536):
        if port in kernels:
            continue
        fd = os.open(locks / str(port), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            continue
        if _free(port):
            _held.append(fd)
            return port
        os.close(fd)
    raise RuntimeError(f"no free port outside the kernel's own range {kernels}")
