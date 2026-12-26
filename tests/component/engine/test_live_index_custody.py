"""What the live render index asks of a transcript for each streamed line."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ralphd.log_merge import beneath_run_dir
from ralphd.render_index import LiveRenderIndex
from tests.open_probe import observe_opens

LINE = json.dumps({"type": "message_end", "message": {"content": []}}) + "\n"


@pytest.fixture
def transcript(tmp_path) -> Path:
    path = tmp_path / "runs" / "r1" / "iterations" / "0001" / "output.jsonl"
    path.parent.mkdir(parents=True)
    return path


def _poisoned(index: LiveRenderIndex) -> bool:
    return index.snapshot()["poisoned"]


def test_a_streamed_line_opens_no_file(transcript, monkeypatch):
    """A line is stamped through the writer's own handle, so its cost holds no open."""
    index, opened = LiveRenderIndex(), []
    with open(transcript, "a") as out:
        observe_opens(monkeypatch, lambda path, _file: opened.append(path))
        for _ in range(3):
            index.append(out, LINE, transcript)

    assert opened == []
    assert not _poisoned(index)
    assert transcript.read_text() == LINE * 3


def test_a_file_that_takes_the_transcripts_place_is_not_stamped(transcript):
    """The other file arrives between the check of custody and the stamp, with the same size."""
    index = LiveRenderIndex()
    other = transcript.with_name("other")
    other.write_text(LINE * 2)
    before = other.stat().st_mtime_ns
    with open(transcript, "a") as out:
        index.append(out, LINE, transcript)

        class Replacing:
            write, fileno = out.write, out.fileno

            def flush(self):
                out.flush()
                other.replace(transcript)

        index.append(Replacing(), LINE, transcript)
        assert transcript.stat().st_mtime_ns == before

        index.append(out, LINE, transcript)

    assert _poisoned(index)


@pytest.mark.parametrize("path,run_dir,name", [
    ("/s/runs/r1/iterations/0001/output.jsonl", "/s/runs/r1", "iterations/0001/output.jsonl"),
    ("/s/runs/r1/iterations/0001", "/s/runs/r1", "iterations/0001"),
    ("/s/iterations/r1/iterations/0001/a", "/s/iterations/r1", "iterations/0001/a"),
    ("/s/runs/r1/iterations", "/s/runs/r1", "iterations"),
    ("/s/my-iterations/x/output.jsonl", "/s/my-iterations/x", "output.jsonl"),
    ("iterations/0001/output.jsonl", ".", "iterations/0001/output.jsonl"),
    ("/iterations/0001/output.jsonl", "/", "iterations/0001/output.jsonl"),
    ("output.jsonl", ".", "output.jsonl"),
])
def test_the_run_directory_above_a_file_of_an_iteration(path, run_dir, name):
    assert beneath_run_dir(Path(path)) == (Path(run_dir), name)
