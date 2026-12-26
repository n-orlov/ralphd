"""The engine's records in a run dir (PRD P.1 engine, P.2 line 4), and how the engine is started.

The engine writes them, and the launcher and the worker read them:

* ``identity.json``: the identity record of the engine that last took the run's lock (pid, ``/proc``
  start time, argv, assignment id, epoch, run-root marker) with, once it has exited, its exit record
  (assignment id, outcome, final mark) under ``exit``;
* ``events/<epoch>.jsonl``: the source, one canonical JSON value per line, an event's seq being its
  line number;
* ``events/<epoch>.mark``: how far the source is durable: the source's device and inode, the byte
  length, the event count and the chained SHA-256 of those lines;
* ``inbox/<epoch>/<name>.json``: one command for the engine of that epoch, written by `send_command`;
* ``replies/<epoch>/<name>.json``: the engine's reply to the command of the same name.

The launcher and the worker also read the **run-root marker**, `<run root>/.installation`: the one
record holding the identity of the installation that owns the run root (P.4). Its identity and the run
root's device and inode are what the two compare before they talk (P.5).

A command's file is named by the SHA-256 of its id, which is the client's choice and may be any
string. A command without a reply says nothing about whether it was applied. The arguments and the
result are canonical JSON text, so they may nest deeper than a record does.

The device and inode are decimal strings: an inode can exceed the codec's 2^53. The chain starts at
`EMPTY_CHAIN` and every line, its newline included, extends it (`chain_hash`).

The launcher starts an engine as its engine command with one argument appended, `launch_argument`.
"""

from __future__ import annotations

import hashlib
import os
from typing import Any

from ralphd.dist.protocol import codec
from ralphd.dist.protocol.durable import REAL, Filesystem, write_record
from ralphd.dist.protocol.frames import array_of, object_of, one_of

IDENTITY_FILE = "identity.json"
EVENTS_DIR = "events"
INBOX_DIR = "inbox"
REPLIES_DIR = "replies"
RUN_ROOT_MARKER = ".installation"

OUTCOMES: tuple[str, ...] = ("succeeded", "failed", "aborted")

ANSWERS: tuple[str, ...] = ("ok", "refused")

EMPTY_CHAIN = hashlib.sha256(b"").hexdigest()

MARK_FIELDS: dict[str, codec.Field] = {
    "device": codec.STR,
    "inode": codec.STR,
    "length": codec.UINT,
    "count": codec.UINT,
    "chain": codec.STR,
}
EXIT_FIELDS: dict[str, codec.Field] = {
    "assignment": codec.STR,
    "outcome": one_of(OUTCOMES),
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
RUN_ROOT_MARKER_FIELDS: dict[str, codec.Field] = {"identity": codec.STR}
COMMAND_FIELDS: dict[str, codec.Field] = {
    "command": codec.STR,
    "assignment": codec.STR,
    "epoch": codec.POS,
    "kind": codec.STR,
    "arguments": codec.STR,  # canonical JSON
}
REPLY_FIELDS: dict[str, codec.Field] = {
    "command": codec.STR,
    "assignment": codec.STR,  # the replying engine's own, as is the epoch
    "epoch": codec.POS,
    "answer": one_of(ANSWERS),
    "result": codec.STR,  # canonical JSON: what the command returned, or the word it was refused with
}
LAUNCH_FIELDS: dict[str, codec.Field] = {
    "run_dir": codec.STR,
    "assignment": codec.STR,
    "epoch": codec.POS,
    "marker": codec.STR,
    "payload": codec.STR,
}


def _true(value: Any) -> bool:
    if value is not True:
        raise codec.CodecError("not_allowed_value", "history")
    return value


# in a launch argument and in a launcher's `start`: there, and ``true``, when the engine records its
# run's history (PRD C.8); an assignment without it is a1's
HISTORY_FIELDS: dict[str, codec.Field] = {"history": codec.Field("true", _true)}


def is_run_id(run: str) -> bool:
    """One directory name directly under the run root, none of the run root's own dot files."""
    return bool(run) and not run.startswith(".") and "/" not in run and "\0" not in run and len(
        run.encode("utf-8")
    ) <= 255


def run_root_marker_path(run_root: str | os.PathLike[str]) -> str:
    return os.path.join(os.fspath(run_root), RUN_ROOT_MARKER)


def run_root_place(run_root: str | os.PathLike[str]) -> dict[str, str]:
    """Which directory `run_root` is: its device and inode, whatever path reaches it."""
    found = os.stat(run_root)
    return {"device": str(found.st_dev), "inode": str(found.st_ino)}


def identity_path(run_dir: str | os.PathLike[str]) -> str:
    return os.path.join(os.fspath(run_dir), IDENTITY_FILE)


def events_dir(run_dir: str | os.PathLike[str]) -> str:
    return os.path.join(os.fspath(run_dir), EVENTS_DIR)


def source_path(run_dir: str | os.PathLike[str], epoch: int) -> str:
    return os.path.join(events_dir(run_dir), f"{epoch}.jsonl")


def mark_path(run_dir: str | os.PathLike[str], epoch: int) -> str:
    return os.path.join(events_dir(run_dir), f"{epoch}.mark")


def inbox_dir(run_dir: str | os.PathLike[str], epoch: int) -> str:
    return os.path.join(os.fspath(run_dir), INBOX_DIR, str(epoch))


def replies_dir(run_dir: str | os.PathLike[str], epoch: int) -> str:
    return os.path.join(os.fspath(run_dir), REPLIES_DIR, str(epoch))


def command_name(command: str) -> str:
    return hashlib.sha256(command.encode("utf-8")).hexdigest() + ".json"


def reply_path(run_dir: str | os.PathLike[str], epoch: int, command: str) -> str:
    return os.path.join(replies_dir(run_dir, epoch), command_name(command))


def make_epoch_dir(path: str, fs: Filesystem = REAL) -> None:
    """Make an inbox or replies directory in an existing run dir, durably."""
    fs.make_dir(path)
    parent = os.path.dirname(path)
    fs.fsync_dir(parent)
    fs.fsync_dir(os.path.dirname(parent))


def send_command(
    run_dir: str | os.PathLike[str],
    *,
    inbox: int,
    command: str,
    assignment: str,
    epoch: int,
    kind: str,
    arguments: str = "{}",
    fs: Filesystem = REAL,
) -> None:
    """Put a command, durably, in the inbox of epoch `inbox`'s engine.

    `assignment` and `epoch` are the ones the command is bound to: the engine refuses it when they are
    not its own. Sending the same command again changes nothing.
    """
    directory = inbox_dir(run_dir, inbox)
    make_epoch_dir(directory, fs)
    record = {
        "command": command, "assignment": assignment, "epoch": epoch, "kind": kind, "arguments": arguments,
    }
    write_record(os.path.join(directory, command_name(command)), record, fs)


def chain_hash(previous: str, line: bytes) -> str:
    """The chain after `line` (its newline included) on a chain that stood at `previous`."""
    return hashlib.sha256(bytes.fromhex(previous) + line).hexdigest()


def _proc_stat(pid: int) -> list[bytes] | None:
    """The fields of `/proc/<pid>/stat` from the state (field 3) on, ``None`` when there is no such pid."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            data = handle.read()
    except (FileNotFoundError, ProcessLookupError):
        return None
    # the command name, field 2, may hold spaces and parentheses: fields are counted after its last
    return data.rpartition(b")")[2].split()


def proc_start_time(pid: int) -> int | None:
    """The process's start time in clock ticks since boot, or ``None`` when there is no such pid.

    With the pid it names one process: a recycled pid has another start time.
    """
    fields = _proc_stat(pid)
    return None if fields is None else int(fields[19])


# PF_EXITING of the kernel's task flags
_EXITING = 0x4


def proc_exiting(pid: int) -> bool:
    """Whether the process of that pid is on its way out or has ended and is not reaped.

    On its way out it shows no descriptor any more, and a lock taken on one may not be released yet.
    """
    fields = _proc_stat(pid)
    return fields is not None and bool(int(fields[6]) & _EXITING)


def proc_running(pid: int, start_time: int) -> bool:
    """Whether the process of that pid and start time has not ended. A zombie has: it holds no lock."""
    fields = _proc_stat(pid)
    return fields is not None and int(fields[19]) == start_time and fields[0] not in (b"Z", b"X")


def launch_argument(
    *, run_dir: str, assignment: str, epoch: int, marker: str, payload: str, history: bool = False
) -> str:
    value = {"run_dir": run_dir, "assignment": assignment, "epoch": epoch, "marker": marker, "payload": payload}
    if history:
        value["history"] = True
    return codec.canonical_dumps(value).decode("utf-8")


def read_launch_argument(text: str) -> dict[str, Any]:
    value = codec.decode(text)
    fields = LAUNCH_FIELDS
    if isinstance(value, dict) and "history" in value:
        fields = {**LAUNCH_FIELDS, **HISTORY_FIELDS}
    return codec.decode_object(value, fields)
