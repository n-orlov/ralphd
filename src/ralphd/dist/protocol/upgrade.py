"""The format marks of a node's two directories, and the refusal of an undrained a1 one (PRD C.8).

The state directory and the run root each hold a mark of their own. A fresh ``--init`` makes both
with the directories. A directory without its mark is a1's: the process that keeps it, the worker or
the launcher, refuses to start over it until it is drained, and marks it once that check has passed.
A marked directory is never checked again.
"""

from __future__ import annotations

import os
from collections.abc import Iterable

from ralphd.dist.protocol.durable import REAL, Filesystem, write_record

FORMAT = 2
STATE_MARK = "format.json"  # in the state directory
RUN_ROOT_MARK = ".format.json"  # in the run root, where no run id starts with a dot
UNDRAINED = "upgrade_needs_drain"


def is_marked(path: str) -> bool:
    return os.path.lexists(path)


def write_mark(path: str, fs: Filesystem = REAL) -> None:
    write_record(path, {"format": FORMAT}, fs)


def cause(assignment: str, run: str, state: str) -> str:
    return f"assignment {assignment} of run {run} is {state}"


# the words all three processes refuse with: what is not drained, and what to do about unsettled work
NOT_DRAINED = "is a1's and is not drained"
UPGRADE_STEPS = "Start the old version again, let each run finish or abort it, then upgrade"


def refusal(causes: Iterable[str]) -> str:
    """The words the worker and the launcher refuse with, each cause named."""
    return (
        f"this directory {NOT_DRAINED}: {'; '.join(causes)}. {UPGRADE_STEPS}. A held run can never be "
        "drained: such an installation stays on the old version"
    )
