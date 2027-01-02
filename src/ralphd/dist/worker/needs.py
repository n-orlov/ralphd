"""Which files of the authority directory a worker's scan cannot do without (PRD P.6, P.13).

A scan fails for a permit with a read error, of an unfinished assignment, and for any other file there
that cannot be read or is damaged and is needed to complete a record, decide a start or take a refusal's
stop [``needed_file_fails_scan``]. A file whose assignment cannot be told is needed too. A damaged permit
alone fails no scan: it counts as ``consumed``.

**What is needed ends** [``need_ends``]. For an unfinished record it ends when the record is finished, so
no file of a finished one is read for it. A file whose failed check barred the acceptance of an assignment
is needed as well, also where every record is finished [``barred_acceptance_needs_file``]: until a look
has made it durable and read it as good, or established that it is not there, the worker restarts or the
installation is retired. Only its path is kept, in memory, and nothing of a need is stored.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import NamedTuple

from ralphd.dist.protocol import authority_dir, seam
from ralphd.dist.protocol.durable import UnreadableRecord


class Looked(NamedTuple):
    """What one look at the authority directory found (`Needs.look`)."""

    stored: authority_dir.Survey
    failed: list[str]  # the needed files and directories that cannot be read


@dataclass
class Needs:
    """What one worker process keeps in memory of what is needed."""

    _barred: set[str] = field(default_factory=set)  # the paths whose failed check barred an acceptance

    def bar(self, path: str) -> None:
        """The check of `path` failed, so that an assignment was not accepted."""
        if seam.enabled("barred_acceptance_needs_file"):
            self._barred.add(path)

    def retired(self) -> None:
        """The installation is retired: nothing is accepted any more, so no file is needed for that."""
        if seam.enabled("need_ends"):
            self._barred.clear()

    def look(
        self,
        held: authority_dir.Held,
        unfinished: Mapping[str, tuple[str, int, str]],
        finished: Callable[[str], bool],
        pending: set[str],
    ) -> Looked:
        """Read, under the authority lock, what completes the records and what the unfinished ones need.

        `unfinished` holds the run, epoch and assignment of each unfinished record, under the name its
        files have, and `pending` the runs of those whose start is still to be decided.
        `finished(name)` says that the record of that name is finished: nothing is needed of it, and its
        files fail nothing and are read only for its aborts and where another's start rests on them. What
        the directory stores without a finished record is unfinished, and pending, as well."""
        ended = finished if seam.enabled("need_ends") else lambda name: False
        stored = held.survey(ended)
        failed = list(stored.unread)
        open_ones = {assignment: (run, epoch) for run, epoch, assignment in unfinished.values()}
        pending = pending | {one["run"] for one in stored.assignments if one["assignment"] not in open_ones}
        open_ones.update((one["assignment"], (one["run"], one["epoch"])) for one in stored.assignments)
        for run in sorted(pending):
            try:  # a start rests on every assignment and refusal of its run, of a finished record too
                held.fence(run)
            except UnreadableRecord as exc:
                failed.append(exc.path)
        if open_ones:
            failed += stored.unread_retirements  # it could bar or stop any of them
        for assignment, (run, epoch) in open_ones.items():
            # each of these is known by its name, and looked at by it
            for kind, names in (
                (authority_dir.ASSIGNMENT, {"run": run, "assignment": assignment}),
                (authority_dir.REFUSAL, {"run": run, "assignment": assignment}),
                (authority_dir.FLOOR, {"run": run}),
            ):
                try:
                    record = held.read(kind, **names)
                except UnreadableRecord as exc:
                    failed.append(exc.path)
                    continue
                if kind == authority_dir.REFUSAL and record is not None and record not in stored.refusals:
                    stored.refusals.append(record)
            try:
                held.permit(run, epoch, assignment)  # a damaged one is `consumed`, and fails nothing
            except UnreadableRecord as exc:
                failed.append(exc.path)
        if stored.retirements:
            self.retired()
        for path in sorted(self._barred):
            try:
                held.look(path)
            except UnreadableRecord:
                failed.append(path)
            else:
                if seam.enabled("need_ends"):
                    self._barred.discard(path)
        if not seam.enabled("needed_file_fails_scan"):
            failed = []
        return Looked(stored, sorted(set(failed)))
