"""The witnesses of the guards of the history reads: ``path_confined``, with the run directory it and the
confinement's tests are made of, and ``last_byte_waits_for_end`` (PRD E.4)."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs, nominated

needs.require_websockets()

from ralphd.dist.worker import confine, history, reading
from tests.component.distributed.test_dist_history_reads import raw, reading as api_reading, world, written  # noqa: F401
from tests.component.distributed.test_dist_worker_start import node  # noqa: F401 - a fixture

pytestmark = pytest.mark.component

SECRET = b"not for any reader\n"
NOTES = b"# Notes\n"


class Records:
    """A worker's records, as far as a history read asks them: assignment ``a-1`` of run-1."""

    def __init__(self, *, records_history: bool = True) -> None:
        self.records_history = records_history

    def assignment_in_turns(self, assignment: str, limit: int) -> Generator[bytes, None, dict | None]:
        yield from ()  # read in its first turn
        return {"run": "run-1", "history": self.records_history} if assignment == "a-1" else None


class Runs:
    """A run root with run-1, and beside the run root a file that is none of its history."""

    def __init__(self, directory: Path) -> None:
        self.root = directory / "runs"
        self.run = self.root / "run-1"
        self.run.mkdir(parents=True)
        self.outside = directory / "secret"
        self.outside.write_bytes(SECRET)

    def read(self, operation: str, name: str | None = None, **fs) -> bytes | str:
        """The body the worker's operation answers, or the reason it refuses with."""
        arguments = {"run": "run-1", "assignments": ["a-1"], **({} if name is None else {"name": name})}
        body = history.operations(str(self.root), Records(), **fs)[operation](arguments)
        try:
            length, _ = body.head()
            said = b""
            while len(said) < length:
                said += body.read(length - len(said))
            body.check()
            return said
        except reading.Refused as refused:
            return refused.reason
        finally:
            body.close()


@pytest.mark.parametrize("variant", ["links_and_names_out_of_an_operation_s_files"])
def test_guard_path_confined(tmp_path, variant: str) -> None:
    runs = Runs(tmp_path)
    (runs.run / "identity.json").write_bytes(SECRET)
    (runs.run / "status.json").symlink_to("../../secret")
    (runs.run / "tasks.json").symlink_to("identity.json")
    (runs.run / "notes.md").write_bytes(NOTES)

    with nominated.transition():
        served = [
            runs.read("status"),
            runs.read("tasks"),
            runs.read("documents", "identity.json"),
            runs.read("documents", "../../secret"),
            runs.read("documents", str(runs.outside)),
        ]

    assert served == ["not_found"] * 5, "service: a file outside the operation's own was served"
    assert runs.read("documents", "notes.md") == NOTES


@pytest.mark.parametrize("variant", ["an_error_after_the_last_data_frame"])
async def test_guard_last_byte_waits_for_end(world, node, monkeypatch, variant: str) -> None:
    async with api_reading(world, node) as api_:
        written(node)

        def changed(body):
            raise reading.Refused(reading.CHANGED)

        monkeypatch.setattr(history.Window, "check", changed)

        with nominated.transition():
            status, headers, body = await raw(api_.port, "/api/v1/runs/run-1/logs", api_.bearer)

        assert status == 200 and len(body) < int(headers["content-length"]), (
            "service: a cut body was passed off as whole"
        )
        await api_.freed()


def test_a_refusal_of_the_confinement_is_of_no_file(tmp_path) -> None:
    runs = Runs(tmp_path)
    with pytest.raises(confine.Outside):
        confine.open_confined(str(runs.root), "run-1", "identity.json", lambda place: place == ("notes.md",))
    with pytest.raises(FileNotFoundError):
        confine.open_confined(str(runs.root), "run-1", "notes.md", lambda place: place == ("notes.md",))
