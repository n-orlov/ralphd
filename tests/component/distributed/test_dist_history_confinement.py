"""What a history operation may read of a run directory (PRD E.4): a name or a link that leads out of
the operation's own files, a special file, a1's files and the fake engine's, a credential file, and a
link swapped between the check and the open [``path_confined``]."""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import quote

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.protocol import engine_records
from ralphd.dist.protocol.durable import Filesystem
from ralphd.dist.worker import confine, history
from ralphd.testing.distfake import engine
from tests.component.distributed.test_dist_guards_history import NOTES, SECRET, Records, Runs
from tests.component.distributed.test_dist_history_reads import reading, world, written  # noqa: F401
from tests.component.distributed.test_dist_worker_start import node  # noqa: F401 - a fixture

pytestmark = pytest.mark.component

# each operation that reads one file of a fixed name, and that name
FIXED = {"status": "status.json", "tasks": "tasks.json", "documents": "notes.md"}
# a1's files and the fake engine's in a run directory, and credential files there
A1_FILES = (
    engine_records.IDENTITY_FILE, ".lock",
    f"{engine_records.EVENTS_DIR}/1.jsonl", f"{engine_records.EVENTS_DIR}/1.mark",
    f"{engine_records.INBOX_DIR}/1/command.json", f"{engine_records.REPLIES_DIR}/1/command.json",
    engine.ORACLE_FILE, f"{engine.BARRIER_DIR}/1/command.reached", f"{engine.BARRIER_DIR}/1/command.release",
    ".creds/github.env", "node.key",
)


def _place(run: Path, name: str) -> Path:
    path = run / name
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _link(run: Path, name: str, target: str) -> None:
    path = _place(run, name)
    path.unlink(missing_ok=True)
    path.symlink_to(target)


@pytest.mark.parametrize("name", A1_FILES)
async def test_a_file_of_a1_s_or_the_fake_engine_s_or_a_credential_is_not_found(world, node, name: str) -> None:
    async with reading(world, node) as api_:
        written(node)
        _place(api_.run_dir, name).write_bytes(SECRET)

        assert await api_.refused(f"documents/{quote(name, safe='')}") == (404, "not_found")
        for operation, own in FIXED.items():
            _link(api_.run_dir, own, name)
            path = operation if operation != "documents" else f"documents/{own}"
            assert await api_.refused(path) == (404, "not_found")
        listed = (await api_.get("documents"))[2]
        assert b'"notes.md"' not in listed
        await api_.freed()


def _outward(api_, own: str, kind: str) -> str | None:
    """Put at `own` what `kind` says; the name to ask the documents for instead, if one."""
    run = api_.run_dir
    outside = run.parent.parent / "secret"
    outside.write_bytes(SECRET)
    path = run / own
    path.unlink()
    if kind == "a_link_up_and_out":
        path.symlink_to("../../secret")
    elif kind == "an_absolute_link_out":
        path.symlink_to(outside)
    elif kind == "a_chain_of_links_out":
        _link(run, "one", "two")
        _link(run, "two", str(outside))
        path.symlink_to("one")
    elif kind == "a_link_to_another_run":
        written(api_.node, "run-2")
        path.symlink_to(f"../run-2/{own}")
    elif kind == "a_link_through_a_directory_link":
        _link(run, "out", "../..")
        path.symlink_to("out/secret")
    elif kind == "a_link_to_another_operation_s_file":
        path.symlink_to("iterations/0001/output.jsonl")
    elif kind == "a_loop_of_links":
        path.symlink_to(own)
    elif kind == "a_fifo":
        os.mkfifo(path)
    elif kind == "a_link_to_a_fifo":
        os.mkfifo(run / "pipe")
        path.symlink_to("pipe")
    elif kind == "a_directory":
        path.mkdir()
    elif kind == "a_device":
        path.symlink_to("/dev/zero")
    return None


@pytest.mark.parametrize("kind", [
    "a_link_up_and_out", "an_absolute_link_out", "a_chain_of_links_out", "a_link_to_another_run",
    "a_link_through_a_directory_link", "a_link_to_another_operation_s_file", "a_loop_of_links",
    "a_fifo", "a_link_to_a_fifo", "a_directory", "a_device",
])
async def test_what_leads_out_of_the_operation_s_files_or_is_no_file_is_not_found(world, node, kind: str) -> None:
    async with reading(world, node) as api_:
        written(node)
        for operation, own in FIXED.items():
            _outward(api_, own, kind)
            path = operation if operation != "documents" else f"documents/{own}"
            assert await api_.refused(path) == (404, "not_found"), path
            (api_.run_dir / own).rmdir() if kind == "a_directory" else (api_.run_dir / own).unlink()
            for made in ("one", "two", "out", "pipe"):
                (api_.run_dir / made).unlink(missing_ok=True)
            (api_.run_dir / own).write_bytes(NOTES)
        await api_.freed()


@pytest.mark.parametrize("name", [
    "../run-1/notes.md", "..", "./notes.md", "artifacts/../notes.md", "notes.md/", "/etc/hostname",
    "notes.md%00", "",
])
async def test_a_name_that_is_no_plain_document_is_not_found(world, node, name: str) -> None:
    async with reading(world, node) as api_:
        written(node)
        asked = "%00".join(quote(part, safe="") for part in name.split("%00"))

        assert await api_.refused(f"documents/{asked}") == (404, "not_found")


def test_a_link_among_the_operation_s_own_files_is_served(tmp_path) -> None:
    runs = Runs(tmp_path)
    (runs.run / "debt.md").write_bytes(NOTES)
    (runs.run / "notes.md").symlink_to("debt.md")
    (runs.run / "review-findings.md").symlink_to(runs.run / "debt.md")  # absolute, and inside the run
    (runs.run / "sub").mkdir()
    (runs.run / "composite-prd.md").symlink_to("sub/../debt.md")

    for name in history.DOCUMENTS:
        assert runs.read("documents", name) == NOTES


def test_a_run_directory_that_is_a_link_is_not_followed(tmp_path) -> None:
    runs = Runs(tmp_path)
    runs.run.rmdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "status.json").write_bytes(SECRET)
    runs.run.symlink_to(elsewhere)

    assert runs.read("status") == "not_found"


def test_an_absent_file_of_a_run_that_records_no_history_is_not_recorded(tmp_path) -> None:
    runs = Runs(tmp_path)
    body = history.File(
        history.Run(str(runs.root), Records(records_history=False), {"run": "run-1", "assignments": ["a-1"]},
                    Filesystem()),
        "status.json", lambda place: place == ("status.json",),
    )
    with pytest.raises(Exception, match="not_recorded"):
        body.head()


# --- the check and the open are one step ---------------------------------------------------------------


class Swapping(Filesystem):
    """Runs `swap` once, when the walk is about to do `step` with the entry `name`."""

    def __init__(self, step: str, name: str, swap) -> None:
        self.step, self.name, self.swap = step, name, swap
        self.swapped = False

    def _at(self, step: str, name: str) -> None:
        if (step, name) == (self.step, self.name) and not self.swapped:
            self.swapped = True
            self.swap()

    def read_link_at(self, name: str, directory: int) -> str:
        self._at("read_link", name)
        return super().read_link_at(name, directory)

    def open_at(self, name: str, flags: int, directory: int) -> int:
        self._at("open", name)
        return super().open_at(name, flags, directory)


def _nested(place: tuple[str, ...]) -> bool:
    return place[0] == "artifacts"


def _served(runs: Runs, name: str, fs: Swapping, own=_nested) -> bytes | str:
    try:
        fd, status = confine.open_confined(str(runs.root), "run-1", name, own, fs)
    except (confine.Outside, FileNotFoundError):
        return "404"
    finally:
        assert fs.swapped
    try:
        return os.read(fd, status.st_size + 1)
    finally:
        os.close(fd)


def _replaced_by_link(path: Path, target: str | Path) -> None:
    path.rename(path.with_name(f"{path.name}.was"))
    path.symlink_to(target)


@pytest.mark.parametrize("swap", [
    "the_file_for_a_link_out", "the_directory_for_a_link_out", "the_directory_once_it_is_held",
    "the_target_of_a_link_for_a_link_out", "a_link_before_it_is_read", "the_file_for_a_fifo",
])
def test_a_link_swapped_between_the_check_and_the_open_gets_the_checked_file_or_nothing(
    tmp_path, swap: str
) -> None:
    runs = Runs(tmp_path)
    artifacts = runs.run / "artifacts"
    (artifacts / "deep").mkdir(parents=True)
    (artifacts / "deep" / "file").write_bytes(NOTES)
    outside = tmp_path / "outside"
    (outside / "deep").mkdir(parents=True)
    (outside / "file").write_bytes(SECRET)
    (outside / "deep" / "file").write_bytes(SECRET)

    name, expected = "artifacts/deep/file", "404"
    if swap == "the_file_for_a_link_out":
        fs = Swapping("open", "file", lambda: _replaced_by_link(artifacts / "deep" / "file", outside / "file"))
    elif swap == "the_directory_for_a_link_out":
        fs = Swapping("open", "deep", lambda: _replaced_by_link(artifacts / "deep", outside))
    elif swap == "the_directory_once_it_is_held":
        fs = Swapping("open", "file", lambda: _replaced_by_link(artifacts / "deep", outside / "deep"))
        expected = NOTES
    elif swap == "the_target_of_a_link_for_a_link_out":
        (artifacts / "link").symlink_to("deep/file")
        fs = Swapping("open", "file", lambda: _replaced_by_link(artifacts / "deep" / "file", outside / "file"))
        name = "artifacts/link"
    elif swap == "a_link_before_it_is_read":
        (artifacts / "link").symlink_to("deep/file")

        def point_out() -> None:
            (artifacts / "link").unlink()
            (artifacts / "link").symlink_to(outside / "file")

        fs = Swapping("read_link", "link", point_out)
        name = "artifacts/link"
    else:
        def pipe() -> None:
            (artifacts / "deep" / "file").unlink()
            os.mkfifo(artifacts / "deep" / "file")

        fs = Swapping("open", "file", pipe)

    assert _served(runs, name, fs) == expected


def test_a_document_swapped_as_it_is_opened_is_not_found(tmp_path) -> None:
    """The same through the worker's operation, whose filesystem is the worker's."""
    runs = Runs(tmp_path)
    (runs.run / "notes.md").write_bytes(NOTES)
    fs = Swapping("open", "notes.md", lambda: _replaced_by_link(runs.run / "notes.md", runs.outside))

    assert runs.read("documents", "notes.md", fs=fs) == "not_found" and fs.swapped
