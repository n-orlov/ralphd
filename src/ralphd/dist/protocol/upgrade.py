"""The format marks of a node's two directories, and the refusals over them (PRD C.8, B.5).

The state directory and the run root each hold a mark of their own, the record ``{"format": n}``. A
fresh ``--init`` makes both with the directories. The process that keeps a directory, the worker or
the launcher, judges its mark before it syncs, writes or dials anything [``judge``], by the format that
process is of:

* `FORMAT`, what the processes are of: a mark is judged by its existence alone. A directory without
  one is a1's and is refused until it is drained, then marked;
* `READ_FORMAT`, which only a constructor argument gives: the value is read [``format_value_read``].
  Its own goes on; b1's is refused until it is drained by b1's own check, then raised; no mark is
  a1's and is refused, as are a newer and an unreadable one. So a directory is there only with its
  mark: a run root that a launcher has to make gets its name with the mark in it [`make_marked`].
"""

from __future__ import annotations

import contextlib
import errno
import os
from collections.abc import Callable, Iterable

from ralphd.dist.protocol import codec, private, seam
from ralphd.dist.protocol.durable import (
    REAL,
    Filesystem,
    UnreadableRecord,
    is_absent,
    read_record,
    write_record,
)

FORMAT = 2
READ_FORMAT = 3  # the first whose value is read
B1_FORMAT = 2
STATE_MARK = "format.json"  # in the state directory
RUN_ROOT_MARK = ".format.json"  # in the run root, where no run id starts with a dot
UNDRAINED = "upgrade_needs_drain"
MARK_MISSING = "format_mark_missing"
MARK_NEWER = "format_mark_newer"
MARK_UNREADABLE = "format_mark_unreadable"
MARK_REFUSALS: tuple[str, ...] = (MARK_MISSING, MARK_NEWER, MARK_UNREADABLE)


class Refused(Exception):
    """The directory is not this process's to keep; `reason` is the stable word for why."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


def write_mark(path: str, fs: Filesystem = REAL, *, value: int = FORMAT) -> None:
    write_record(path, {"format": value}, fs)


def _value(path: str, own: int, fs: Filesystem) -> int:
    """The value of the mark at `path` for a process of format `own`: b1's or its own. `Refused` for no
    mark, for a newer one and for one that cannot be read as either."""
    try:
        record = read_record(path, fs=fs)
        if record is None:
            raise Refused(
                MARK_MISSING,
                f"{os.path.dirname(path)} has no format mark: it is a1's, and b1's version upgrades it first,"
                f" or it is a run root that holds nothing yet, which the worker's `--init` marks. {UNCHANGED}",
            )
        # the value first: a newer format may hold what this one refuses
        found = codec.POS.check(record.get("format"))
        if found <= own and (found not in (B1_FORMAT, own) or record != {"format": found}):
            raise codec.CodecError("not_allowed_value", "format")
    except (UnreadableRecord, codec.CodecError) as exc:
        raise Refused(MARK_UNREADABLE, f"the format mark {path} cannot be read: {exc}. {UNCHANGED}") from None
    if found > own:
        raise Refused(MARK_NEWER, f"{path} is of format {found}, newer than this version's {own}. {UNCHANGED}")
    return found


def look(path: str, own: int, fs: Filesystem = REAL) -> int | None:
    """The value of the mark at `path`, or `Refused`; ``None`` where a process of format `own` does not
    go by the value."""
    if own >= READ_FORMAT and seam.enabled("format_value_read"):
        return _value(path, own, fs)
    return None


def _confirm(path: str, fs: Filesystem) -> None:
    """The mark at `path` and its name are made durable: its writer may have failed to sync them."""
    try:
        fd = fs.open_append(path)
        try:
            fs.fsync(fd)
        finally:
            fs.close(fd)
        fs.fsync_dir(os.path.dirname(path))
    except OSError as exc:
        raise Refused(
            MARK_UNREADABLE, f"the format mark {path} cannot be made durable: {exc}. {UNCHANGED}"
        ) from None


def judge(path: str, own: int, undrained: Callable[[], list[str]], fs: Filesystem = REAL) -> bool:
    """Whether the directory whose mark is at `path` still needs the mark of `own`, for a process of that
    format that may keep it; `Refused` where it may not. Nothing is changed either way: the mark is read
    first, and only one that is `own` is made durable. `undrained` is the drain check of that directory:
    each cause that keeps it from being upgraded."""
    found = look(path, own, fs)
    if found == own:
        _confirm(path, fs)
        return False
    if found is None and not is_absent(path, fs):
        return False
    if causes := undrained():
        raise Refused(UNDRAINED, b1_refusal(causes) if own >= READ_FORMAT else refusal(causes))
    return True


def admit(path: str, own: int, undrained: Callable[[], list[str]], fs: Filesystem = REAL) -> None:
    """`judge`, and the mark of `own` where the directory needs it. `OSError` where writing that fails."""
    if judge(path, own, undrained, fs):
        write_mark(path, fs, value=own)


def make_marked(run_root: str, own: int, fs: Filesystem = REAL) -> None:
    """Make the run root, where there is none, closed to group and others and with the mark of `own`:
    both under the temporary name ``.<name>.tmp`` beside it, synced and only then named, so that an end
    of the process leaves no run root without its mark. What an earlier try left there is used again. A
    run root that is there, or that another launcher makes meanwhile, is left as it is."""
    try:
        if not is_absent(run_root, fs):
            return
    except OSError as exc:
        raise Refused(MARK_UNREADABLE, f"the run root {run_root} cannot be looked at: {exc}. {UNCHANGED}") from None
    parent, name = os.path.split(run_root)
    private.make_directories(parent, fs=fs)
    temporary = os.path.join(parent, f".{name}.tmp")
    with private.creating_closed():
        fs.make_dir(temporary, 0o700)
    if (why := private.problem([temporary])) is not None:  # not one that this made
        raise PermissionError(errno.EACCES, why, temporary)
    mark = os.path.join(temporary, RUN_ROOT_MARK)
    try:
        write_mark(mark, fs, value=own)
        fs.rename_new(temporary, run_root)
    except (FileExistsError, FileNotFoundError):
        if is_absent(run_root, fs):
            raise
        with contextlib.suppress(OSError):  # another launcher's is there; this one may be that one's too
            fs.unlink(mark)
            os.rmdir(temporary)
        return
    fs.fsync_dir(parent)


def cause(assignment: str, run: str, state: str) -> str:
    return f"assignment {assignment} of run {run} is {state}"


UNCHANGED = "Nothing in the directory has been changed"

# the words all three processes refuse with: what is not drained, and what to do about unsettled work
NOT_DRAINED = "is a1's and is not drained"
UPGRADE_STEPS = "Start the old version again, let each run finish or abort it, then upgrade"


def refusal(causes: Iterable[str]) -> str:
    """The words the worker and the launcher refuse with, each cause named."""
    return (
        f"this directory {NOT_DRAINED}: {'; '.join(causes)}. {UPGRADE_STEPS}. A held run can never be "
        "drained: such an installation stays on the old version"
    )


# B.5's order of the upgrade from b1, as all three processes' refusals give it
B1_ORDER = (
    "The order of the upgrade: submit nothing more and drain with b1 running, since only its processes can"
    " finish their work; then stop all of b1's processes, controller, workers and launchers, keep them from"
    " starting again, and see that none is left; upgrade the controller first, with every worker and launcher"
    " still stopped; upgrade no state directory or run root until the controller has passed its drain check"
    " and finished the upgrade, and until then run no new worker's `identity`, `join` or `join --rotate` over"
    " an existing state directory"
)


def b1_refusal(causes: Iterable[str]) -> str:
    """The words a worker and a launcher of format 3 refuse b1's undrained directory with."""
    return (
        f"this directory is b1's and is not drained: {'; '.join(causes)}. {UNCHANGED}. {B1_ORDER}. A"
        " controller that refused `upgrade_needs_drain` has upgraded nothing, and b1 may run again to finish"
        " the drain. A controller that has finished its upgrade owes no result from this machine: end its"
        " remaining engines by hand, keep the old directories out of use, and remove its old registration"
        " with `remove_node` before reusing the name, which gives up resume of its old runs; then set up a"
        " new installation with a new state directory and run root, by `register` or by `join` with a newly"
        " issued token"
    )
