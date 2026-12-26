"""The endpoint record: the host's own note of where a run's API is (`SPEC.md` §3.2).

`endpoint.json` lives in the run's config directory, which only the host writes.
`write_endpoint` is its writer and `run_endpoint` its one reader, for the CLI,
the hub and the callbacks alike. Neither needs a docker client. `open_engine`
sends a request to the address a record gives."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import stat
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from ..engine.state import NAMESPACE_FILE, atomic_write_json

ENDPOINT_FILE = "endpoint.json"
ENDPOINT_SCHEMA = 1
ENDPOINT_MAX_BYTES = 4096
_NAMESPACE_MAX_BYTES = 64 * 1024

#: why a run has no endpoint
MISSING = "missing"
INVALID = "invalid"
STALE = "stale"

_KEYS = frozenset(("schema", "runId", "container", "bind", "port"))
_FULL_ID = re.compile(r"[0-9a-f]{64}")
_PORT = re.compile(r"[0-9]{1,5}")
_HOST_LABEL = r"[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?"
_HOST_NAME = re.compile(rf"(?:{_HOST_LABEL}\.)*{_HOST_LABEL}\.?")


@dataclass(frozen=True)
class Endpoint:
    run_id: str
    container: str
    bind: str
    port: int

    @property
    def url(self) -> str:
        host = f"[{self.bind}]" if ":" in self.bind else self.bind
        return f"http://{host}:{self.port}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Leaves a 3xx answer as it is, so that it reaches the caller as an
    `HTTPError`; its `Location` is not looked at."""

    def http_error_302(self, req, fp, code, msg, headers):
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def open_engine(request: urllib.request.Request, timeout: float):
    """`urlopen` for a request to a run's engine: no redirect is followed. The
    user's proxy settings apply as they do to `urlopen`."""
    return urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout)


def is_full_id(container: object) -> bool:
    """A full container id: 64 hex digits."""
    return isinstance(container, str) and _FULL_ID.fullmatch(container) is not None


def no_endpoint_message(run_id: str, reason: str) -> str:
    """What `ralphctl` and the hub say for a run without a usable record, with
    the way out."""
    return (f"no API endpoint for run {run_id}: its endpoint record is {reason}; "
            f"to record the address: ralphctl repair {run_id} --record-address")


def write_endpoint(cdir: Path, run_id: str, container: str, bind: str, port: int) -> None:
    """Replace the endpoint record in the config directory `cdir`, atomically.
    `container` is the full id of the run's job container."""
    atomic_write_json(Path(cdir) / ENDPOINT_FILE,
                      {"schema": ENDPOINT_SCHEMA, "runId": run_id, "container": container,
                       "bind": bind, "port": port})


def usable_address(bind: object, port: object) -> tuple[str, int] | None:
    """`(bind, port)` as the record holds them, from the texts docker gives for
    a published binding or a configured environment; None unless both are
    usable. An IPv6 address may have brackets, as `--api-bind` may."""
    if not (isinstance(bind, str) and isinstance(port, str)):
        return None
    bind = bind.removeprefix("[").removesuffix("]")
    if not (_is_host(bind) and _PORT.fullmatch(port) and 1 <= int(port) <= 65535):
        return None
    return bind, int(port)


def run_endpoint(root: Path, run_id: str) -> tuple[Endpoint | None, str | None]:
    """`(endpoint, None)` for run `run_id` of the state directory `root`, else
    `(None, reason)` with the reason `MISSING`, `INVALID` or `STALE`."""
    if run_id in ("", ".", "..") or "/" in run_id or "\0" in run_id:
        return None, MISSING
    try:
        record = _read_object(root, run_id, ENDPOINT_FILE, ENDPOINT_MAX_BYTES)
    except FileNotFoundError:
        return None, MISSING
    except (OSError, ValueError, RecursionError):
        return None, INVALID
    if not _well_formed(record, run_id):
        return None, INVALID
    try:
        namespace = _read_object(root, run_id, NAMESPACE_FILE, _NAMESPACE_MAX_BYTES)
    except (OSError, ValueError, RecursionError):
        return None, INVALID
    container = namespace.get("containerId")
    if not (is_full_id(container) and record["container"] == container):
        return None, STALE
    return Endpoint(run_id, container, record["bind"], record["port"]), None


def _read_object(root: Path, run_id: str, name: str, limit: int) -> dict:
    """The JSON object in `<root>/configs/<run_id>/<name>`, a regular file of at
    most `limit` bytes reached through no link below `root`. Raises `OSError`
    or `ValueError` for anything else."""
    at = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in ("configs", run_id):
            below = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=at)
            os.close(at)
            at = below
        # O_NONBLOCK: a FIFO in the file's place must not hang the caller
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=at)
    finally:
        os.close(at)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{name} is not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as f:
            data = f.read(limit + 1)
    finally:
        os.close(fd)
    if len(data) > limit:
        raise ValueError(f"{name} is over {limit} bytes")
    doc = json.loads(data.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError(f"{name} does not hold a JSON object")
    return doc


def _well_formed(record: dict, run_id: str) -> bool:
    if record.keys() != _KEYS:
        return False
    schema, port = record["schema"], record["port"]
    # `type`, not `isinstance`: a boolean is no number here
    if type(schema) is not int or schema != ENDPOINT_SCHEMA:
        return False
    if record["runId"] != run_id or not isinstance(record["container"], str):
        return False
    if type(port) is not int or not 1 <= port <= 65535:
        return False
    return _is_host(record["bind"])


def _is_host(bind: object) -> bool:
    """A host name or an IP address, and nothing else."""
    if not isinstance(bind, str):
        return False
    if len(bind) <= 253 and _HOST_NAME.fullmatch(bind):
        return True
    try:
        ipaddress.IPv6Address(bind)
    except ValueError:
        return False
    return "%" not in bind  # a zone id is free text
