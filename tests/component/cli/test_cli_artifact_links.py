"""`ralphctl artifacts` follows no link below the run directory (PRD B.1, B.3).

A job may leave a link in `artifacts/`: `ls` names it and marks it, `show` answers
as for a file that does not exist and says that it is a link, and `pull` copies the
regular files and names what it skipped. The copy a link leads to holds `MARKER`,
which may reach no answer. A name is text: a backslash is a character like any
other, and an absolute name or one with `..` is refused before anything is opened.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from ralphd.engine import state
from tests.conftest import call_ralphctl_in_process

RUN = "linked1"
MARKER = "OUTSIDE-MARKER-7d21"
REPORT = "# Reflection\n\nall of it inside the run\n"

# the path below the run directory that becomes a link -> the names `ls` shows then
PLACES = {
    "file": ("artifacts/reflection/report.md", {"reflection/report.md": True, "top.txt": False}),
    "subdirectory": ("artifacts/reflection", {"reflection": True, "top.txt": False}),
    "artifacts": ("artifacts", {"artifacts": True}),
}


@pytest.fixture
def ctl(tmp_path, capsys):
    registry = tmp_path / "registry"
    run_dir = registry / "runs" / RUN
    (run_dir / "artifacts" / "reflection").mkdir(parents=True)
    (run_dir / "status.json").write_text(json.dumps({"runId": RUN, "state": "succeeded"}))
    (run_dir / "artifacts" / "reflection" / "report.md").write_text(REPORT)
    (run_dir / "artifacts" / "top.txt").write_text("top\n")

    def call(*argv: str, cwd: Path | None = None):
        return call_ralphctl_in_process(["artifacts", RUN, *argv], capsys=capsys, cwd=cwd,
                                        env={**os.environ, "RALPHD_REGISTRY": str(registry)})

    def as_json(*argv: str):
        return call_ralphctl_in_process(["--json", "artifacts", RUN, *argv], capsys=capsys,
                                        env={**os.environ, "RALPHD_REGISTRY": str(registry)})

    call.run_dir, call.as_json = run_dir, as_json
    return call


def link_outside(tmp_path: Path, run_dir: Path, name: str) -> Path:
    """Replace `run_dir/name` with a link to a copy of it elsewhere, whose files hold the marker."""
    path, copy = run_dir / name, tmp_path / "outside" / name
    copy.parent.mkdir(parents=True, exist_ok=True)
    if path.is_dir():
        shutil.copytree(path, copy)
        for file in (p for p in copy.rglob("*") if p.is_file()):
            file.write_text(f"{MARKER}\n")
        (copy / f"{MARKER}.txt").write_text(f"{MARKER}\n")
        shutil.rmtree(path)
    else:
        copy.write_text(f"{MARKER}\n")
        path.unlink()
    path.symlink_to(copy)
    return copy


@pytest.mark.parametrize("place", sorted(PLACES))
def test_ls_names_a_link_without_size_or_target(tmp_path, ctl, place):
    name, listed = PLACES[place]
    link_outside(tmp_path, ctl.run_dir, name)

    plain, machine = ctl("ls"), ctl.as_json("ls")

    assert plain.returncode == machine.returncode == 0, plain.stderr + machine.stderr
    assert MARKER not in plain.stdout + plain.stderr + machine.stdout
    entries = {e["path"]: e for e in json.loads(machine.stdout)["artifacts"]}
    assert {path: e["kind"] == "link" for path, e in entries.items()} == listed
    for path, is_link in listed.items():
        if is_link:
            entry = entries[path]
            assert entry["bytes"] is None and entry["exists"] is False
            assert str(tmp_path / "outside") not in json.dumps(entry)
            line = next(row for row in plain.stdout.splitlines() if row.endswith(path))
            assert line.split()[0] == "(link)" and line.split()[-1] == path
            assert entry["file"] == str(ctl.run_dir / name)
    assert state.NO_ARTIFACTS not in plain.stdout


def test_every_listed_name_of_a_link_can_be_asked_for(tmp_path, ctl):
    link_outside(tmp_path, ctl.run_dir, "artifacts")

    shown = ctl("show", "artifacts")

    assert shown.returncode == 1, shown.stdout + shown.stderr
    assert state.ARTIFACT_LINK in shown.stderr and MARKER not in shown.stdout + shown.stderr


@pytest.mark.parametrize("place", sorted(PLACES))
def test_show_answers_as_for_a_missing_file_and_says_it_is_a_link(tmp_path, ctl, place):
    link_outside(tmp_path, ctl.run_dir, PLACES[place][0])

    for shown in (ctl("show", "report"), ctl.as_json("show", "reflection/report.md")):
        assert shown.returncode == 1, shown.stdout + shown.stderr
        assert MARKER not in shown.stdout + shown.stderr
        assert "has no artifacts/reflection/report.md" in shown.stderr
        assert state.ARTIFACT_LINK in shown.stderr


@pytest.mark.parametrize("place", sorted(PLACES))
def test_pull_copies_the_regular_files_and_names_the_link(tmp_path, ctl, place):
    name, _listed = PLACES[place]
    link_outside(tmp_path, ctl.run_dir, name)
    dest = tmp_path / "pulled"

    pulled = ctl("pull", str(dest))

    assert pulled.returncode == 0, pulled.stderr
    assert f"skipped a link: {name}\n" in pulled.stderr
    copied = sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*"))
    assert copied == {"file": ["reflection", "top.txt"], "subdirectory": ["top.txt"], "artifacts": []}[place]
    assert MARKER not in pulled.stdout + pulled.stderr
    assert not any(MARKER in p.read_text() for p in dest.rglob("*") if p.is_file())


def test_a_fifo_is_neither_listed_nor_copied_nor_waited_for(tmp_path, ctl):
    os.mkfifo(ctl.run_dir / "artifacts" / "pipe")
    dest = tmp_path / "pulled"

    listed, shown, pulled = ctl("ls"), ctl("show", "pipe"), ctl("pull", str(dest))

    assert listed.returncode == pulled.returncode == 0, pulled.stderr
    assert "pipe" not in listed.stdout and not (dest / "pipe").exists()
    assert shown.returncode == 1 and "has no artifacts/pipe" in shown.stderr


def test_pull_keeps_mode_and_time_and_adds_to_a_directory_that_exists(tmp_path, ctl):
    source = ctl.run_dir / "artifacts" / "top.txt"
    source.chmod(0o750)
    os.utime(source, ns=(1_600_000_000_000_000_000, 1_600_000_000_000_000_000))
    (ctl.run_dir / "artifacts" / "empty").mkdir()
    dest = tmp_path / "pulled"
    dest.mkdir()
    (dest / "kept.txt").write_text("kept\n")
    (dest / "top.txt").write_text("an older and longer copy\n")

    assert ctl("pull", str(dest)).returncode == 0

    assert (dest / "top.txt").read_text() == "top\n"
    assert (dest / "top.txt").stat().st_mode & 0o777 == 0o750
    assert (dest / "top.txt").stat().st_mtime_ns == 1_600_000_000_000_000_000
    assert (dest / "kept.txt").read_text() == "kept\n" and (dest / "empty").is_dir()


def test_pull_into_the_artifacts_directory_itself_empties_nothing(ctl):
    pulled = ctl("pull", cwd=ctl.run_dir)

    assert pulled.returncode == 1, pulled.stdout
    assert "the same file" in pulled.stderr
    assert (ctl.run_dir / "artifacts" / "top.txt").read_text() == "top\n"


def test_pull_names_a_directory_too_deep_to_walk(tmp_path, ctl, monkeypatch):
    monkeypatch.setattr(state, "RUN_DIR_WALK_PATH_MAX", len("reflection"))

    pulled = ctl("pull", str(tmp_path / "pulled"))

    assert pulled.returncode == 1, pulled.stdout
    assert "artifacts/reflection: its path is too long" in pulled.stderr
    assert (tmp_path / "pulled" / "top.txt").read_text() == "top\n"


def test_a_name_with_backslashes_is_listed_shown_and_copied_under_that_name(tmp_path, ctl):
    name = "reflection\\report.md"
    (ctl.run_dir / "artifacts" / name).write_text("its own content\n")
    dest = tmp_path / "pulled"

    listed = json.loads(ctl.as_json("ls").stdout)["artifacts"]
    shown = ctl("show", name)
    pulled = ctl("pull", str(dest))

    entry = next(e for e in listed if e["path"] == name)
    assert entry["key"] is None and entry["bytes"] == len("its own content\n")
    assert shown.returncode == 0, shown.stderr
    assert f"artifact:  {name}\n" in shown.stdout and "its own content" in shown.stdout
    assert pulled.returncode == 0 and (dest / name).read_text() == "its own content\n"


@pytest.mark.parametrize("name", ["/etc/passwd", "../status.json", "reflection/../../status.json",
                                  "artifacts/../status.json", ".."])
def test_an_absolute_or_dotdot_name_is_refused_before_anything_is_opened(ctl, monkeypatch, name):
    def opened(*args, **kwargs):
        raise AssertionError(f"opened for a refused name: {args!r}")

    for helper in ("open_in_run_dir", "stat_in_run_dir", "list_run_dir", "run_dir_kind"):
        monkeypatch.setattr(state, helper, opened)

    shown = ctl("show", name)

    assert shown.returncode == 2, shown.stdout + shown.stderr
    assert "not an artifact name" in shown.stderr
