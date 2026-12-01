"""Helpers shared by the prototype's processes (controller, worker, engine, proxy)."""
from __future__ import annotations

import ctypes
import json
import os
import signal
import socket

HOST = __import__("os").environ.get("PROTO_HOST", "127.0.0.1")


def bind_socket(port: int = 0) -> socket.socket:
    """Bind a listening TCP socket on 127.0.0.1 (port 0 = ephemeral)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((HOST, port))
    sock.listen(128)
    sock.setblocking(False)
    return sock


def write_ready(path: str | None, info: dict) -> None:
    """Atomically publish {pid, ports...} so the parent can find an ephemeral port."""
    if not path:
        return
    info = {"pid": os.getpid(), **info}
    tmp = f"{path}.tmp"
    with open(tmp, "w") as fh:
        json.dump(info, fh)
    os.replace(tmp, path)


def die_with_parent() -> None:
    """Linux PDEATHSIG: this process gets SIGTERM if its parent dies (even by SIGKILL)."""
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        libc.prctl(1, signal.SIGTERM, 0, 0, 0)  # PR_SET_PDEATHSIG
    except OSError:
        pass



# S3: what a worker's hello says it holds. ``inventory.runs`` is the worker's manifest -- every run
# it has (each run dir, each held job, each buffer) -- and ``inventory.digest`` seals that list as
# the worker BUILT it, before any other field could be torn or emptied on the way (an older or buggy
# worker, a fault). An intact manifest names every run whose report the controller must accept
# before the worker's inventory is authoritative; a missing or torn one leaves the inventory unknown.


INVENTORY_KEYS = ("held", "acked", "last_seq", "summaries", "unreadable")


def manifest_digest(runs) -> str:
    import hashlib
    return hashlib.sha256(json.dumps(sorted(runs), separators=(",", ":")).encode()).hexdigest()


def seal_inventory(hello: dict, runs=()) -> dict:
    """Add ``inventory`` ({runs, digest}) to a hello: the manifest is ``runs`` plus every run the
    hello's inventory fields name as built."""
    manifest = set(runs)
    for k in INVENTORY_KEYS:
        manifest |= set(hello.get(k) or ())
    hello["inventory"] = {"runs": sorted(manifest), "digest": manifest_digest(manifest)}
    return hello


def intact_manifest(hello: dict) -> set[str] | None:
    """The hello's manifest when its seal matches it as received, else None (no or a torn one)."""
    inv = hello.get("inventory")
    if not isinstance(inv, dict) or not isinstance(inv.get("runs"), list) \
            or not all(isinstance(r, str) for r in inv["runs"]) \
            or inv.get("digest") != manifest_digest(inv["runs"]):
        return None
    return set(inv["runs"])
