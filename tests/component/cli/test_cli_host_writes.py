"""`ralphctl`'s writes into a run directory follow no symlink the job planted there (H.4), and
the move of legacy tokens out of it reads none (H.1)."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from ralphd.cli import main as cli
from ralphd.engine.state import (
    OPERATOR_TERMINATION_FILE,
    write_in_run_dir,
    write_launch_record,
)
from tests.component.cli.test_cli_resume import _seed_run
from tests.docker_boundary import InProcessCtl, add_job_container, fake_docker_installed

RUN = "r1"


@pytest.fixture
def ctl(tmp_path, monkeypatch, capsys):
    with fake_docker_installed(monkeypatch, tmp_path) as fake:
        yield InProcessCtl(tmp_path, capsys, fake)


def _outside(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "outside"
    path.write_text(text)
    return path


def _plant(target: Path, outside: Path) -> None:
    target.unlink(missing_ok=True)
    target.symlink_to(outside)


def _assert_replaced(target: Path, outside: Path, before: str) -> dict:
    """The link is gone, a regular file stands in its place and the file it named is as it was."""
    assert stat.S_ISREG(os.lstat(target).st_mode)
    assert outside.read_text() == before
    assert [p.name for p in target.parent.iterdir() if p.name.endswith(".tmp")] == []
    return json.loads(target.read_text())


def _ok(result):
    assert result.returncode == 0, result.stderr
    return result


# ------------------------------------------------------------------------- the five writes
def test_start_replaces_a_link_planted_as_host_json(ctl, tmp_path, monkeypatch):
    outside = _outside(tmp_path, "outside")
    target = ctl.registry / "runs" / RUN / "host.json"
    docker_run = ctl.fake._run

    def run_then_plant(args):
        answer = docker_run(args)
        _plant(target, outside)     # what the job can do as soon as its container is up
        return answer

    monkeypatch.setattr(ctl.fake, "_run", run_then_plant)

    _ok(ctl.start(RUN))

    assert _assert_replaced(target, outside, "outside")["runId"] == RUN


def test_resume_replaces_a_link_planted_as_host_json(ctl, tmp_path):
    rdir, cdir = _seed_run(ctl, RUN)
    write_launch_record(cdir, RUN, {
        "schema": 1, "runId": RUN, "workspace": None, "workspaces": {}, "network": None,
        "mountSources": {},
        "image": {"image": "ralphd:dev", "imageId": None, "imageSource": "pinned",
                  "imageHash": None, "imageBase": None, "imageDockerfile": None}})
    target = rdir / "host.json"
    before = target.read_text()
    outside = _outside(tmp_path, before)
    _plant(target, outside)

    _ok(ctl.run("resume", RUN))

    assert "recordOffset" in _assert_replaced(target, outside, before)


def test_doctor_fix_replaces_a_link_planted_as_auto_resume_json(ctl, tmp_path):
    _ok(ctl.start(RUN, "--auto-resume"))
    rdir = ctl.registry / "runs" / RUN
    (rdir / "status.json").write_text(
        json.dumps({"state": "running", "schemaVersion": 1, "iterationsUsed": 0}))
    outside = _outside(tmp_path, "{}")
    target = rdir / "auto-resume.json"
    _plant(target, outside)

    report = ctl.run("--json", "doctor", "--fix")

    assert json.loads(report.stdout)["autoResume"]["resumed"] == [RUN], report.stderr
    assert _assert_replaced(target, outside, "{}")["attempts"] == 1


def test_status_replaces_a_link_planted_as_the_startup_failure_file(ctl, tmp_path):
    rdir, _cdir = _seed_run(ctl, RUN)
    (rdir / "status.json").unlink()
    add_job_container(ctl.fake, ctl.registry, RUN, state="exited")
    # not a JSON object, so it is not taken for an already recorded failure
    outside = _outside(tmp_path, "outside")
    target = rdir / cli.STARTUP_FAILURE_FILE
    _plant(target, outside)

    _ok(ctl.run("status", RUN))

    assert "recordedAt" in _assert_replaced(target, outside, "outside")


def test_repair_set_state_replaces_a_link_planted_as_status_json(ctl, tmp_path):
    rdir, _cdir = _seed_run(ctl, RUN)
    before = json.dumps({"state": "running", "schemaVersion": 1})
    outside = _outside(tmp_path, before)
    outside.chmod(0o644)
    target = rdir / "status.json"
    _plant(target, outside)

    _ok(ctl.run("repair", RUN, "--set-state", "failed"))

    assert _assert_replaced(target, outside, before)["state"] == "failed"
    assert stat.S_IMODE(os.lstat(target).st_mode) == 0o600
    assert stat.S_IMODE(outside.stat().st_mode) == 0o644


# ------------------------------------------------------------------------- repair's audit entry
def _linked(events: Path, outside: Path) -> None:
    events.symlink_to(outside)


def _dangling(events: Path, outside: Path) -> None:
    events.symlink_to(outside.with_name("nowhere"))


def _pipe(events: Path, outside: Path) -> None:
    os.mkfifo(events)


def _a_directory(events: Path, outside: Path) -> None:
    events.mkdir()


@pytest.mark.parametrize("mode", [[], ["--set-state", "failed"], ["--env", "A=b"]],
                         ids=["diagnose", "set-state", "env"])
@pytest.mark.parametrize("plant", [_linked, _dangling, _pipe, _a_directory],
                         ids=["a link", "a dangling link", "a pipe", "a directory"])
def test_repair_exits_2_and_changes_nothing_without_a_usable_event_log(
        ctl, tmp_path, plant, mode):
    rdir, cdir = _seed_run(ctl, RUN)
    before = _state_and_wiring(rdir, cdir)
    outside = _outside(tmp_path, "outside")
    (rdir / "events.jsonl").unlink(missing_ok=True)
    plant(rdir / "events.jsonl", outside)

    result = ctl.run("repair", RUN, *mode)

    assert result.returncode == 2, result.stdout + result.stderr
    assert "events.jsonl" in result.stderr
    assert _state_and_wiring(rdir, cdir) == before
    assert outside.read_text() == "outside"
    assert not outside.with_name("nowhere").exists()


def _state_and_wiring(rdir: Path, cdir: Path) -> list[str | None]:
    paths = (rdir / "status.json", cdir / "env-wiring.json")
    return [path.read_text() if path.exists() else None for path in paths]


def test_the_audit_entry_itself_follows_no_link(rdir, tmp_path, capsys):
    outside = _outside(tmp_path, "outside")
    (rdir / "events.jsonl").symlink_to(outside)

    with pytest.raises(SystemExit) as refused:
        cli._append_run_event(rdir, "repair", action="diagnose")

    assert refused.value.code == 2
    assert "events.jsonl" in capsys.readouterr().err
    assert outside.read_text() == "outside"


@pytest.mark.parametrize("earlier", [None, '{"id": 4, "type": "state"}\n'],
                         ids=["a new file", "a file with entries"])
def test_the_audit_entry_goes_to_a_regular_or_new_event_log(rdir, earlier):
    events = rdir / "events.jsonl"
    if earlier is not None:
        events.write_text(earlier)

    cli._append_run_event(rdir, "repair", action="diagnose")

    text = events.read_text()
    assert text.startswith(earlier or "")
    assert json.loads(text.splitlines()[-1])["id"] == (1 if earlier is None else 5)


# ------------------------------------------------------------------------- the operator's marker
def test_stop_records_the_termination_without_writing_through_a_link(
        ctl, tmp_path, monkeypatch):
    rdir, _cdir = _seed_run(ctl, RUN)
    outside = _outside(tmp_path, "outside")
    target = rdir / OPERATOR_TERMINATION_FILE
    for name in (target, target.with_name(target.name + ".tmp")):
        _plant(name, outside)
    monkeypatch.setattr(cli.time, "sleep", lambda _seconds: None)

    _ok(ctl.run("stop", RUN, "--force"))

    assert outside.read_text() == "outside"
    assert stat.S_ISREG(os.lstat(target).st_mode)
    recorded = json.loads(target.read_text())
    assert (recorded["action"], recorded["source"]) == ("stop", "cli")


# ------------------------------------------------------------------------- the helper alone
@pytest.fixture
def rdir(tmp_path):
    path = tmp_path / "run"
    path.mkdir()
    return path


def test_the_helper_writes_below_a_real_directory_of_a_run_directory_behind_a_link(rdir, tmp_path):
    (rdir / "sub").mkdir()
    (tmp_path / "registry-link").symlink_to(rdir)

    write_in_run_dir(tmp_path / "registry-link", "sub/file", "new")

    assert (rdir / "sub" / "file").read_text() == "new"
    assert os.listdir(rdir / "sub") == ["file"]


@pytest.mark.parametrize("name", ["sub/file", "real/sub/file"])
def test_the_helper_refuses_a_directory_on_the_way_that_is_a_link(rdir, tmp_path, name):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "file").write_text("outside")
    link = rdir / Path(name).parent
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(elsewhere)

    with pytest.raises(OSError):
        write_in_run_dir(rdir, name, "new")

    assert (elsewhere / "file").read_text() == "outside"
    assert os.listdir(elsewhere) == ["file"]


@pytest.mark.parametrize("name", ["", "/etc/file", "../file", "sub/../file", "sub//file", "."])
def test_the_helper_refuses_a_name_that_is_not_below_the_run_directory(rdir, name):
    with pytest.raises(ValueError):
        write_in_run_dir(rdir, name, "new")


@pytest.mark.parametrize("planted", ["file", "link"])
def test_the_helper_leaves_the_predictable_tmp_name_alone(rdir, tmp_path, planted):
    outside = _outside(tmp_path, "outside")
    tmp = rdir / "startup-failure.json.tmp"
    if planted == "file":
        tmp.write_text("planted")
    else:
        tmp.symlink_to(outside)

    write_in_run_dir(rdir, "startup-failure.json", "new")

    assert (rdir / "startup-failure.json").read_text() == "new"
    assert outside.read_text() == "outside"
    assert tmp.is_symlink() == (planted == "link")
    assert tmp.read_text() == ("planted" if planted == "file" else "outside")


def test_the_helper_takes_a_new_temporary_name_each_time_and_creates_it_exclusively(
        rdir, monkeypatch):
    opened = []
    real_open = os.open

    def recording_open(path, flags, mode=0o777, *, dir_fd=None):
        if str(path).endswith(".tmp"):
            opened.append((str(path), flags))
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", recording_open)

    write_in_run_dir(rdir, "file", "one")
    write_in_run_dir(rdir, "file", "two")

    assert len({name for name, _flags in opened}) == 2
    assert all(flags & os.O_EXCL and flags & os.O_CREAT for _name, flags in opened)


def test_the_helper_leaves_no_temporary_file_when_the_rename_fails(rdir):
    (rdir / "file").mkdir()

    with pytest.raises(OSError):
        write_in_run_dir(rdir, "file", "new")

    assert os.listdir(rdir) == ["file"]


# ------------------------------------------------------------------------- legacy tokens
def _move_tokens(tmp_path: Path, monkeypatch, rdir: Path) -> Path:
    monkeypatch.setenv("RALPHD_REGISTRY", str(tmp_path / "registry"))
    cli._migrate_legacy_control_creds(RUN, rdir)
    return tmp_path / "registry" / "control" / RUN


def _record_reads(monkeypatch) -> list[int]:
    """The inode of every file `os.read` is called on from here on."""
    inodes = []
    real_read = os.read

    def recording_read(fd, count):
        inodes.append(os.fstat(fd).st_ino)
        return real_read(fd, count)

    monkeypatch.setattr(os, "read", recording_read)
    return inodes


@pytest.mark.parametrize("target_exists", [True, False])
def test_a_symlinked_control_token_is_deleted_and_not_read(
        rdir, tmp_path, monkeypatch, target_exists):
    outside = tmp_path / "outside"
    if target_exists:
        outside.write_text("not-the-jobs-to-copy")
    (rdir / ".control-token").symlink_to(outside)
    reads = _record_reads(monkeypatch)

    ccdir = _move_tokens(tmp_path, monkeypatch, rdir)

    assert not os.path.lexists(rdir / ".control-token")
    assert os.listdir(ccdir) == []
    assert outside.exists() == target_exists
    if target_exists:
        assert outside.stat().st_ino not in reads
        assert outside.read_text() == "not-the-jobs-to-copy"


def _oversized(path: Path) -> None:
    path.write_text("x" * (cli.LEGACY_TOKEN_LIMIT + 1))


def _directory(path: Path) -> None:
    path.mkdir()
    (path / "inside").write_text("x")


@pytest.mark.parametrize("plant", [_oversized, _directory, os.mkfifo],
                         ids=["over 4 KiB", "a directory", "a pipe"])
def test_anything_but_a_small_regular_file_is_deleted_unread(
        rdir, tmp_path, monkeypatch, plant):
    plant(rdir / ".control-token")
    (rdir / ".api-token").write_text("api-tok")
    planted, token = ((rdir / name).stat().st_ino for name in (".control-token", ".api-token"))
    reads = _record_reads(monkeypatch)

    ccdir = _move_tokens(tmp_path, monkeypatch, rdir)

    assert token in reads
    assert planted not in reads
    assert os.listdir(rdir) == []
    assert os.listdir(ccdir) == [".api-token"]
    assert (ccdir / ".api-token").read_text() == "api-tok"


def test_a_small_regular_file_that_is_not_text_is_deleted_and_not_moved(
        rdir, tmp_path, monkeypatch):
    (rdir / ".control-token").write_bytes(b"\xff\xfe")

    ccdir = _move_tokens(tmp_path, monkeypatch, rdir)

    assert os.listdir(rdir) == []
    assert os.listdir(ccdir) == []


def test_a_token_that_grows_after_its_size_was_checked_is_read_no_further(
        rdir, tmp_path, monkeypatch):
    token = rdir / ".control-token"
    token.write_text("tok")
    inode = token.stat().st_ino
    real_fstat = os.fstat

    def fstat_then_grow(fd):
        found = real_fstat(fd)
        if found.st_ino == inode:
            with token.open("a") as out:
                out.write("x" * cli.LEGACY_TOKEN_LIMIT)
        return found

    monkeypatch.setattr(os, "fstat", fstat_then_grow)

    ccdir = _move_tokens(tmp_path, monkeypatch, rdir)

    assert (ccdir / ".control-token").read_text() == "tok"
    assert os.listdir(rdir) == []


def test_a_token_of_exactly_4_kib_is_moved(rdir, tmp_path, monkeypatch):
    assert cli.LEGACY_TOKEN_LIMIT == 4096
    (rdir / ".control-token").write_text("x" * 4096)

    ccdir = _move_tokens(tmp_path, monkeypatch, rdir)

    assert (ccdir / ".control-token").read_text() == "x" * 4096
    assert stat.S_IMODE((ccdir / ".control-token").stat().st_mode) == 0o600
    assert os.listdir(rdir) == []
