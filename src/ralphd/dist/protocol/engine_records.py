"""The engine's records in a run dir (PRD P.1 engine, P.2 line 4), and how the engine is started.

The engine writes them, and the launcher and the worker read them:

* ``identity.json``: the identity record of the engine that last took the run's lock (pid, ``/proc``
  start time, argv, assignment id, epoch, run-root marker) with, once it has exited, its exit record
  (assignment id, outcome, final mark) under ``exit``;
* ``events/<epoch>.jsonl``: the source, one canonical JSON value per line, an event's seq being its
  line number;
* ``events/<epoch>.mark``: how far the source is durable: the source's device and inode, the byte
  length, the event count and the chained SHA-256 of those lines.

The device and inode are decimal strings: an inode can exceed the codec's 2^53. The chain starts at
`EMPTY_CHAIN` and every line, its newline included, extends it (`chain_hash`).

The launcher starts an engine as its engine command with one argument appended, `launch_argument`.
"""

from __future__ import annotations

import hashlib
import os
from typing import Any

from ralphd.dist.protocol import codec
from ralphd.dist.protocol.frames import array_of, object_of

IDENTITY_FILE = "identity.json"
EVENTS_DIR = "events"

OUTCOMES: tuple[str, ...] = ("succeeded", "failed", "aborted")

EMPTY_CHAIN = hashlib.sha256(b"").hexdigest()


def _outcome(value: Any) -> str:
    text = codec.STR.check(value)
    if text not in OUTCOMES:
        raise codec.CodecError("not_allowed_value", repr(text))
    return text


MARK_FIELDS: dict[str, codec.Field] = {
    "device": codec.STR,
    "inode": codec.STR,
    "length": codec.UINT,
    "count": codec.UINT,
    "chain": codec.STR,
}
EXIT_FIELDS: dict[str, codec.Field] = {
    "assignment": codec.STR,
    "outcome": codec.Field("outcome", _outcome),
    "mark": object_of(MARK_FIELDS),
}
IDENTITY_FIELDS: dict[str, codec.Field] = {
    "pid": codec.POS,
    "start_time": codec.UINT,
    "argv": array_of(codec.STR),
    "assignment": codec.STR,
    "epoch": codec.POS,
    "marker": codec.STR,
    "exit": codec.nullable(object_of(EXIT_FIELDS)),
}
LAUNCH_FIELDS: dict[str, codec.Field] = {
    "run_dir": codec.STR,
    "assignment": codec.STR,
    "epoch": codec.POS,
    "marker": codec.STR,
    "payload": codec.STR,
}


def identity_path(run_dir: str | os.PathLike[str]) -> str:
    return os.path.join(os.fspath(run_dir), IDENTITY_FILE)


def events_dir(run_dir: str | os.PathLike[str]) -> str:
    return os.path.join(os.fspath(run_dir), EVENTS_DIR)


def source_path(run_dir: str | os.PathLike[str], epoch: int) -> str:
    return os.path.join(events_dir(run_dir), f"{epoch}.jsonl")


def mark_path(run_dir: str | os.PathLike[str], epoch: int) -> str:
    return os.path.join(events_dir(run_dir), f"{epoch}.mark")


def chain_hash(previous: str, line: bytes) -> str:
    """The chain after `line` (its newline included) on a chain that stood at `previous`."""
    return hashlib.sha256(bytes.fromhex(previous) + line).hexdigest()


def proc_start_time(pid: int) -> int | None:
    """The process's start time in clock ticks since boot, or ``None`` when there is no such pid.

    With the pid it names one process: a recycled pid has another start time.
    """
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            data = handle.read()
    except (FileNotFoundError, ProcessLookupError):
        return None
    # the command name, field 2, may hold spaces and parentheses: fields are counted after its last
    return int(data.rpartition(b")")[2].split()[19])


def launch_argument(*, run_dir: str, assignment: str, epoch: int, marker: str, payload: str) -> str:
    return codec.canonical_dumps(
        {"run_dir": run_dir, "assignment": assignment, "epoch": epoch, "marker": marker, "payload": payload}
    ).decode("utf-8")


def read_launch_argument(text: str) -> dict[str, Any]:
    return codec.decode_object(text, LAUNCH_FIELDS)
