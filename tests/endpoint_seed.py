"""The endpoint record (PRD A.2) for a hand-built run that a test talks to.

`ralphctl start` writes a run's records itself. A fixture that lays out a run by hand and puts a
listener behind it calls `seed_endpoint` with the listener's address, beside the `host.json` it
writes.
"""

from __future__ import annotations

import json
import re
import socket
from contextlib import contextmanager
from pathlib import Path

#: the invented job container id of a run whose namespace record names no full one
CONTAINER_ID = "c" * 64


@contextmanager
def refusing_port():
    """A loopback port that refuses every connect for the length of the body: for a run whose
    record is good and whose engine does not answer."""
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))  # bound and not listening
        yield held.getsockname()[1]


def seed_endpoint(registry: Path, run_id: str, port: int, *, bind: str = "127.0.0.1",
                  container: str | None = None) -> None:
    """Write run `run_id`'s `namespace.json` and `endpoint.json` for `bind` and `port`. The job
    container is `container`; without one it is the full id the namespace record already holds,
    else `CONTAINER_ID`. A recorded label prefix stays."""
    from ralphd.cli.endpoint import write_endpoint
    from ralphd.engine.state import (
        DEFAULT_LABEL_PREFIX,
        NAMESPACE_FILE,
        write_run_namespace,
    )

    cdir = Path(registry) / "configs" / run_id
    cdir.mkdir(parents=True, exist_ok=True)
    path = cdir / NAMESPACE_FILE
    recorded = json.loads(path.read_text()) if path.exists() else {}
    if container is None:
        held = recorded.get("containerId")
        full = isinstance(held, str) and re.fullmatch(r"[0-9a-f]{64}", held)
        container = held if full else CONTAINER_ID
    write_run_namespace(cdir, recorded.get("labelPrefix") or DEFAULT_LABEL_PREFIX, container)
    write_endpoint(cdir, run_id, container, bind, port)
