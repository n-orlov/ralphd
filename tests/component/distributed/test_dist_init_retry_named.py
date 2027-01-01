"""A retry of `--init` (A.3) over stores that have their names: it removes them in order and makes them
anew, and interrupted a second time at each of its steps it is finished by the next, with the same two
ids. Here the retry is killed over two stores that have their names; with a power loss:
`test_dist_init_retry_named_power_lost.py`; over a renamed ready mark: `test_dist_init_retry_renamed.py`;
over an unfinished store: `test_dist_init_retry.py`.
"""

from __future__ import annotations

from pathlib import Path

from tests.component.distributed.test_dist_init import NAMING
from tests.component.distributed.test_dist_init_retry import (
    interrupted_at_each_step,
    left_by_the_first,
    retries,
)

# the step at which the first `--init` was killed: after the catalogue's name, and after the ready
# mark's, which is not yet synced
LEFT = {
    "both-stores-named": (NAMING[5], None),
    "the-ready-mark-renamed": (NAMING[6], None),
}


# what this module runs
WHICHES, LOSSES_HERE = ("both-stores-named",), ("killed",)


@retries(WHICHES, LOSSES_HERE)
def test_a_retry_that_is_interrupted_at_each_step_is_finished_by_the_next(tmp_path, which, loss, part):
    interrupted_at_each_step(tmp_path, LEFT[which], loss, part)


def test_a_retry_removes_the_catalogue_before_the_journal_each_removal_durable(tmp_path):
    world = left_by_the_first(tmp_path / "world", LEFT["both-stores-named"])
    world.again()
    after_reading = world.fs.steps[world.fs.steps.index(("list_dir", "marks")):]
    ordered = [one for one in after_reading if one[0] in ("unlink", "fsync_dir", "rename_new")]
    removals = ordered[:ordered.index(("rename_new", "journal/journal.jsonl"))]
    assert removals == [
        ("fsync_dir", "marks"),  # the mark, and then the stores' names
        ("fsync_dir", "journal"), ("fsync_dir", "state"),
        ("fsync_dir", "journal"),  # the temporary files
        ("fsync_dir", "state"),
        ("fsync_dir", "state"),  # the catalogue's side files
        ("unlink", "state/catalogue.db"), ("fsync_dir", "state"),
        ("unlink", "journal/journal.jsonl"), ("fsync_dir", "journal"),
    ]


def test_a_retry_removes_the_side_files_of_the_catalogue_it_removes(tmp_path):
    world = left_by_the_first(tmp_path / "world", LEFT["both-stores-named"])
    for suffix in ("-shm", "-journal"):
        Path(f"{world.paths.catalogue}{suffix}").write_bytes(b"")
    ids = world.ids()
    answer = world.again()
    removed = [path for operation, path in world.fs.steps if operation == "unlink"]
    assert removed == ["state/catalogue.db-shm", "state/catalogue.db-journal",
                       "state/catalogue.db", "journal/journal.jsonl"]
    world.finished(answer, ids)
