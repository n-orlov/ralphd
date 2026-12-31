"""An `events` frame rests on the assignment record of the run chosen for it, so that record is read at
each turn: one that became unreadable since the link read the records is found there (PRD A.4, C.1). Its
run gets no further frame, no outcome is sent once it was found, and every other run keeps its turns, until
it reads well.

Reports take turns with the runs, so one may leave between two turns of the affected run, before the
second has found its record damaged.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.testing.distfake import manifests
from tests.component.distributed.test_dist_worker_unreadable import Worker, worker  # noqa: F401 - a fixture

pytestmark = pytest.mark.component

OTHER = 9  # the number of a run that has events and whose files are well


class Damage:
    """The affected run and another have three events each to send and the unaffected one is finished,
    on a link that has read every record. `strike` damages the affected run's record."""

    def __init__(self, worker: Worker, how: str) -> None:  # noqa: F811
        self.worker, self.how = worker, how
        self.other = f"run-{OTHER}"
        self.path = Path(worker.records._assignment_path(worker.affected))

    async def ready(self) -> None:
        records = self.worker.records
        await records.accept(manifests.assignment_frame(OTHER))
        await self.worker.session.publish()
        assert self.worker.sent == []
        for run in (self.worker.run, self.other):  # the affected run's turn is the first
            for seq in (1, 2, 3):
                await records.buffer_event({
                    "run": run, "epoch": 1, "seq": seq, "device": "1", "inode": "2", "start": seq - 1, "end": seq,
                    "sha256": "0" * 64, "chain": "0" * 64,
                })
        done = {"epoch": 1, "outcome": "succeeded", "evidence": "child", "final": 0}
        await records.finish(self.worker.unaffected, {"assignment": self.worker.unaffected, **done})

    def strike(self) -> None:
        self.held = self.path.read_bytes()
        another = Path(self.worker.records._assignment_path(self.worker.unaffected)).read_bytes()
        self.path.write_bytes(self.held[:-5] if self.how == "cut_short" else another)

    def sent(self, run: str) -> list[int]:
        return [one["events"][0]["seq"] for one in self.worker.sent if one["type"] == "events" and one["run"] == run]

    def outcomes(self) -> int:
        """How many `finished` frames were handed over, repeats among them."""
        return sum(one["type"] == "finished" for one in self.worker.sent)

    async def held_until_it_reads(self, before: list[int], *, reported: int = 0) -> None:
        """Only `before` of the affected run was sent, and `reported` reports, which left before the damage
        was found: no other and no repeat of one, now or at the next intervals. Then the rest of the run
        and the report."""
        for _ in range(3):
            assert self.worker.records.found_unreadable() and self.outcomes() == reported
            assert set(self.sent(self.worker.run)) == set(before) and set(self.sent(self.other)) == {1, 2, 3}
            await self.worker.interval()
        self.path.write_bytes(self.held)
        await self.worker.interval()
        assert set(self.sent(self.worker.run)) == {1, 2, 3}
        assert self.worker.reported() == {self.worker.unaffected}


@pytest.fixture(params=["cut_short", "another_runs"])
async def damage(worker, request) -> Damage:  # noqa: F811
    found = Damage(worker, request.param)
    await found.ready()
    return found


async def test_a_record_damaged_before_its_runs_first_turn_is_found_there(damage) -> None:
    damage.strike()
    await damage.worker.session.publish()
    await damage.held_until_it_reads([])


async def test_a_record_damaged_between_two_turns_of_its_run_is_found_at_the_second(damage) -> None:
    send = damage.worker.session.send

    async def struck_after_the_first(message: str) -> None:
        await send(message)
        if len(damage.worker.sent) == 1:
            damage.strike()

    damage.worker.session.send = struck_after_the_first
    await damage.worker.session.publish()
    assert damage.sent(damage.worker.run) == [1]
    # the report's turn came between the two of the affected run, when nothing had been found yet
    assert [one["type"] for one in damage.worker.sent[:3]] == ["events", "events", "finished"]
    await damage.held_until_it_reads([1], reported=1)
