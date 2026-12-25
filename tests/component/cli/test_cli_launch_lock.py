"""One launch of a run at a time (H.2): `start` and `resume` hold `launch.lock` in the run's
config directory, taken before the callbacks' launch lock.

The docker script and `ralphctl` are those of test_cli_start_on_event.py. A `ralphctl` that has
to wait is a process of its own, and the kernel says what it waits for.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shlex
import shutil
from pathlib import Path

import pytest

from ralphd.cli import main as cli_main
from ralphd.engine import state
from tests.component.cli.test_cli_start_on_event import Desk, desk  # noqa: F401
from tests.component.cli.test_cli_start_on_event import lock_is_held as file_is_locked
from tests.event_wait import wait_bound, wait_for_event


def lock_file(desk: Desk) -> Path:
    return desk.cdir() / "launch.lock"


def lock_is_held(path: Path) -> bool:
    """Held, by the file that is at `path` now: a released launch lock leaves none."""
    return path.exists() and file_is_locked(path)


def blocked_on(pid: int, path: Path | None = None) -> bool:
    """Whether the kernel lists the process as waiting for a `flock`, on `path` if given."""
    for line in Path("/proc/locks").read_text().splitlines():
        fields = line.split()
        if fields[1] != "->" or fields[2] != "FLOCK" or fields[5] != str(pid):
            continue
        if path is None or (path.exists()
                            and fields[6].rsplit(":", 1)[1] == str(path.stat().st_ino)):
            return True
    return False


def wait_until_blocked(child, path: Path | None = None) -> None:
    wait_for_event(lambda: True if blocked_on(child.pid, path) else None,
                   what=f"a wait for the lock {path or ''}")


def output_of(child) -> tuple[int, str]:
    _out, err = child.communicate(timeout=wait_bound())
    return child.returncode, err


def start_argv(desk: Desk, registered: bool) -> list[str]:
    options = ["--on-event", desk.noting()] if registered else []
    return ["start", "--prd", str(desk.prd), "--llm", "none", "--run-id", "my-run", *options]


def holder_at_docker_run(desk: Desk, holder: str, registered: bool, mark: str):
    """A `start` or `resume` that docker holds at `docker run`; released, its container is
    `mark`ed `running` or `exited`."""
    if holder == "resume":
        assert desk.cli(*start_argv(desk, registered)).returncode == 0
        desk.mark("exited")
    held = desk.hold("on-run")
    desk.hook("on-run", (desk.dir / "on-run").read_text() + f"touch '{desk.dir / mark}'")
    first = desk.spawn(*(start_argv(desk, registered) if holder == "start"
                         else ["resume", "my-run"]))
    desk.marked(held)
    return first


@pytest.mark.parametrize("registered", [True, False], ids=["registered", "unregistered"])
@pytest.mark.parametrize("holder", ["start", "resume"])
def test_a_second_resume_waits_and_checks_the_running_container(desk, holder, registered):
    with desk.store.try_lock_process():  # the children start no process
        first = holder_at_docker_run(desk, holder, registered, "running")
        second = desk.spawn("resume", "my-run")
        wait_until_blocked(second, lock_file(desk))
        desk.release()
        first_code, first_err = output_of(first)
        code, err = output_of(second)

    assert first_code == 0, first_err
    assert code == 5 and "still running" in err, err
    assert len(desk.calls("run")) == (1 if holder == "start" else 2), "the holder's only"


@pytest.mark.parametrize("registered", [True, False], ids=["registered", "unregistered"])
@pytest.mark.parametrize("holder", ["start", "resume"])
def test_a_container_that_exits_at_once_does_not_let_a_second_resume_in(desk, holder,
                                                                        registered):
    """No running container refuses the second one here: only the lock keeps it out, until the
    first has written its records. It then finds the exited container and resumes."""
    with desk.store.try_lock_process():
        first = holder_at_docker_run(desk, holder, registered, "exited")
        second = desk.spawn("resume", "my-run")
        wait_until_blocked(second, lock_file(desk))
        desk.release()
        first_code, first_err = output_of(first)
        code, err = output_of(second)

    assert first_code == 0, first_err
    assert code == 0, err
    runs = len(desk.calls("run"))
    assert runs == (2 if holder == "start" else 3)
    calls = desk.calls()
    last_run = len(calls) - 1 - calls[::-1].index(desk.calls("run")[-1])
    assert any(c.startswith("rm ") for c in calls[:last_run]), "the exited one was removed"


def test_a_resume_that_waited_for_a_start_that_failed_exits_2(desk):
    held = desk.hold("on-run")
    desk.hook("on-run", (desk.dir / "on-run").read_text() + "echo no-room >&2; exit 125")
    first = desk.spawn(*start_argv(desk, False))
    desk.marked(held)
    second = desk.spawn("resume", "my-run")
    wait_until_blocked(second, lock_file(desk))
    desk.release()
    first_code, first_err = output_of(first)
    code, err = output_of(second)

    assert first_code == 1 and "no-room" in first_err, first_err
    assert code == 2 and "no intact launch record" in err, err
    assert len(desk.calls("run")) == 1
    assert not desk.rdir().exists() and not desk.cdir().exists()


@pytest.mark.parametrize("registered", [True, False], ids=["registered", "unregistered"])
def test_a_resume_waits_for_a_failed_start_that_already_removed_the_run_directory(
        desk, monkeypatch, registered):
    """"Run not found" is a check too: it is made under the lock, not before it."""
    desk.hook("on-run", "echo no-room >&2; exit 125")
    rmtree = shutil.rmtree
    second = []

    def remove(path, *args, **kwargs):
        rmtree(path, *args, **kwargs)
        if Path(path) == desk.rdir():
            assert not desk.rdir().exists() and lock_is_held(lock_file(desk))
            second.append(desk.spawn("resume", "my-run"))
            wait_until_blocked(second[0], lock_file(desk))

    monkeypatch.setattr(cli_main.shutil, "rmtree", remove)
    with desk.store.try_lock_process():
        first = desk.cli(*start_argv(desk, registered))
        [child] = second
        code, err = output_of(child)

    assert first.returncode == 1 and "no-room" in first.stderr, first.stderr
    assert code == 2 and "no intact launch record" in err, err
    assert len(desk.calls("run")) == 1
    assert not desk.rdir().exists()
    assert list(desk.cdir().parent.iterdir()) == []


def test_a_failed_start_gives_the_lock_up_with_the_config_directory(desk, monkeypatch):
    """The directory goes in one step: a `resume` that comes while it is emptied waits for
    nothing, and puts no lock file into it."""
    desk.hook("on-run", "echo no-room >&2; exit 125")
    rmtree = shutil.rmtree
    seen = []

    def remove(path, *args, **kwargs):
        if Path(path).parent == desk.cdir().parent:
            assert (Path(path) / "job.yaml").exists(), "nothing of it is removed yet"
            seen.append(output_of(desk.spawn("resume", "my-run")))
            assert not desk.cdir().exists()
        rmtree(path, *args, **kwargs)

    monkeypatch.setattr(cli_main.shutil, "rmtree", remove)
    first = desk.cli(*start_argv(desk, False))

    assert first.returncode == 1 and "no-room" in first.stderr, first.stderr
    [(code, err)] = seen
    assert code == 3 and "run my-run not found" in err, err
    assert list(desk.cdir().parent.iterdir()) == []


def spoil(desk: Desk, how: str) -> None:
    """Remove or damage records in the config directory of a run that was started."""
    namespace = desk.cdir() / "namespace.json"
    if how == "no-launch-record":
        (desk.cdir() / "launch.json").unlink()
    elif how == "prefix-lost":
        namespace.unlink()
    elif how == "prefix-damaged":
        namespace.write_text("{")
    else:
        assert how == "whole"


def around_the_first_lock(monkeypatch, *, before=None, after=None, made=True) -> None:
    """Act at the moment this process first asks for a launch lock, or has asked for it. The
    lock `start` takes to clear a deleted run's records, before it makes the run directory,
    counts only with `made=False`."""
    take = cli_main._take_launch_lock
    acts = [(before, after)]

    def taking(run_id):
        there = cli_main.run_root(run_id).exists() or not made
        first, then = acts.pop() if acts and there else (None, None)
        if first:
            first()
        lock = take(run_id)
        if then:
            then()
        return lock

    monkeypatch.setattr(cli_main, "_take_launch_lock", taking)


def files(desk: Desk) -> dict[Path, bytes]:
    """Every record of the run: its directory's, its config's and the callbacks'."""
    return {path: path.read_bytes()
            for top in (desk.rdir(), desk.cdir(), desk.store.root)
            for path in top.rglob("*")
            if path.is_file() and not path.name.endswith("lock")}


def only_inspected(calls: list[str]) -> None:
    """Docker may be asked about the run's container, and is told to do nothing."""
    assert all(call.startswith("inspect ") for call in calls), calls


@pytest.mark.parametrize("registered", [True, False], ids=["registered", "unregistered"])
@pytest.mark.parametrize("left", [None, "whole", "no-launch-record", "prefix-lost",
                                  "prefix-damaged"])
@pytest.mark.parametrize("prefix", ["ralphd", "acme"])
def test_a_resume_before_a_start_has_its_lock_exits_2(desk, monkeypatch, prefix, left,
                                                      registered):
    """`start` has made its directories and holds no lock yet. What a deleted run of the id left
    in the config directory, usable or not, makes no run to resume: `start` has removed its
    records by then. Another prefix than `ralphd` has no record there yet, which refuses no run
    that is none."""
    monkeypatch.setenv("RALPHD_LABEL_PREFIX", prefix)
    if left:
        assert desk.cli(*start_argv(desk, False)).returncode == 0
        shutil.rmtree(desk.rdir())
        spoil(desk, left)
    before = desk.calls()
    seen = []

    def resume():
        assert desk.cdir().is_dir() and not lock_file(desk).exists()
        assert (desk.cdir() / "prd.md").exists() == bool(left)
        if registered:  # a callback someone adds once the run has its directory
            added = desk.spawn("on-event", "my-run", "--exec", desk.noting())
            assert output_of(added)[0] == 0
            assert desk.registrations()
        there, held = sorted(desk.cdir().iterdir()), files(desk)
        asked = desk.calls()
        seen.append(output_of(desk.spawn("resume", "my-run", "--iterations", "+3")))
        assert sorted(desk.cdir().iterdir()) == there and not list(desk.rdir().iterdir())
        assert files(desk) == held
        only_inspected(desk.calls()[len(asked):])

    around_the_first_lock(monkeypatch, before=resume)
    with desk.store.try_lock_process():
        started = desk.cli(*start_argv(desk, registered))

    [(code, err)] = seen
    assert code == 2 and "no intact launch record" in err, err
    assert "is not complete" in err and "Traceback" not in err, err
    assert started.returncode == 0, started.stderr
    assert len(desk.calls("run")) == len([c for c in before if c.startswith("run ")]) + 1
    assert (desk.cdir() / "launch.json").exists()


@pytest.mark.parametrize("setting", ["environment", "config-file"])
@pytest.mark.parametrize("made", ["run-directory", "both-directories"])
def test_a_start_killed_with_only_its_directories_made_leaves_no_run(desk, monkeypatch, made,
                                                                     setting):
    if setting == "environment":
        monkeypatch.setenv("RALPHD_LABEL_PREFIX", "acme")
    else:
        (desk.registry / "config.yaml").write_text("label_prefix: acme\n")
    desk.rdir().mkdir(parents=True)
    if made == "both-directories":
        desk.cdir().mkdir(parents=True)

    result = desk.cli("resume", "my-run")

    assert result.returncode == 2, result.stderr
    assert "is not complete" in result.stderr, result.stderr
    assert files(desk) == {}
    only_inspected(desk.calls())


def test_a_start_that_ends_before_docker_run_leaves_no_run_to_resume(desk, monkeypatch):
    """It has written records, the prefix first: a resume does not ask for that one."""
    monkeypatch.setenv("RALPHD_LABEL_PREFIX", "acme")
    unnamed = ["--workspace", str(desk.dir), "--workspace", str(desk.registry)]
    assert desk.cli(*start_argv(desk, False), *unnamed).returncode == 2
    assert (desk.cdir() / "job.yaml").exists() and not list(desk.rdir().iterdir())
    held, before = files(desk), desk.calls()

    result = desk.cli("resume", "my-run")

    assert result.returncode == 2, result.stderr
    assert "is not complete" in result.stderr, result.stderr
    assert files(desk) == held
    only_inspected(desk.calls()[len(before):])


def test_a_start_does_not_clear_the_records_of_one_that_came_first(desk, monkeypatch):
    """Both found what a deleted run left; the other one has launched by the time this one
    has the lock to clear it."""
    assert desk.cli(*start_argv(desk, False)).returncode == 0
    shutil.rmtree(desk.rdir())
    others, held = [], {}

    def other_start():
        others.append(output_of(desk.spawn(*start_argv(desk, False))))
        held.update(files(desk))

    around_the_first_lock(monkeypatch, before=other_start, made=False)

    result = desk.cli(*start_argv(desk, False))

    [(code, err)] = others
    assert code == 0, err
    assert result.returncode == 2 and "already exists" in result.stderr, result.stderr
    assert held and files(desk) == held
    assert len(desk.calls("run")) == 2


def docker_answers(desk: Desk, prefix: str, answer: str) -> None:
    """From now on docker finds a container of another installation under every name, running or
    exited, or fails without saying whether there is one."""
    reply = (json.dumps([{"Id": "f" * 64, "State": {"Running": answer != "another-exited"},
                          "Config": {"Labels": {f"{prefix}.run": "my-run"}},
                          "HostConfig": {"Binds": ["/elsewhere/runs/my-run:/run/ralphd"]}}])
             if answer != "none" else "")
    (desk.dir / "docker").write_text(
        f"#!/bin/sh\necho \"$*\" >> {shlex.quote(str(desk.dir / 'calls'))}\n"
        f"echo {shlex.quote(reply)}\nexit {0 if reply else 1}\n")


@pytest.mark.parametrize("answer", ["another-running", "another-exited", "none"])
@pytest.mark.parametrize("prefix", ["ralphd", "acme"])
def test_what_docker_says_about_the_name_makes_no_run_of_a_half_made_start(desk, monkeypatch,
                                                                           prefix, answer):
    monkeypatch.setenv("RALPHD_LABEL_PREFIX", prefix)
    desk.rdir().mkdir(parents=True)
    desk.cdir().mkdir(parents=True)
    docker_answers(desk, prefix, answer)

    result = desk.cli("resume", "my-run")

    assert result.returncode == 2, result.stderr
    assert "is not complete" in result.stderr, result.stderr
    assert files(desk) == {} and desk.calls("inspect")
    only_inspected(desk.calls())


def record_reads_and_docker_calls(monkeypatch, desk) -> list[str]:
    """What `resume` does about its launch record and docker, in order."""
    seen = []
    read, sh = cli_main.read_launch_record, cli_main.sh

    def reading(*args, **kwargs):
        seen.append("record")
        return read(*args, **kwargs)

    def running(argv, *args, **kwargs):
        seen.append(argv[1])
        return sh(argv, *args, **kwargs)

    monkeypatch.setattr(cli_main, "read_launch_record", reading)
    monkeypatch.setattr(cli_main, "sh", running)
    return seen


@pytest.mark.parametrize("emptied", [False, True], ids=["files", "emptied"])
@pytest.mark.parametrize("record", ["intact", "missing", "damaged", "missing-with-job-yaml"])
@pytest.mark.parametrize("found", ["running", "prefix-lost", "prefix-damaged", "another-running",
                                   "another-exited", "none"])
def test_an_established_run_is_refused_with_5_whatever_its_launch_record(
        desk, monkeypatch, found, record, emptied):
    """H.2's order: the running container, F.2 and F.3, and only then the launch record, which is
    read after a refusal of F.2's record alone, to name both (H.3). An empty run directory, or a
    lost launch record, makes no half-made start of the run."""
    monkeypatch.setenv("RALPHD_LABEL_PREFIX", "ops.team_7")
    assert desk.cli(*start_argv(desk, True)).returncode == 0
    if emptied:
        shutil.rmtree(desk.rdir())
        desk.rdir().mkdir()
    if record == "damaged":
        (desk.cdir() / "launch.json").write_text("{")
    elif record != "intact":
        (desk.cdir() / "launch.json").unlink()
    if record == "missing-with-job-yaml":
        (desk.cdir() / "job.yaml").unlink()
    if found.startswith("prefix-"):
        spoil(desk, found)
    elif found == "running":
        desk.mark(found)
    else:
        docker_answers(desk, "ops.team_7", found)
    held = files(desk)
    seen = record_reads_and_docker_calls(monkeypatch, desk)

    result = desk.cli("resume", "my-run", "--iterations", "+3")

    said = {"running": "still running", "none": "cannot tell whether",
            "another-running": "is not the container of run",
            "another-exited": "is not the container of run"}
    assert result.returncode == 5, result.stderr
    assert said.get(found, "label prefix of run my-run is not known") in result.stderr
    assert files(desk) == held
    # a damaged prefix record leaves no name to ask docker about
    assert seen == {"prefix-lost": ["inspect", "record"],
                    "prefix-damaged": ["record"]}.get(found, ["inspect"])
    both = found.startswith("prefix-") and record != "intact"
    assert ("no intact launch record" in result.stderr) == both, result.stderr


@pytest.mark.parametrize("record", ["intact", "missing"])
def test_an_emptied_run_directory_needs_an_intact_launch_record_or_the_choice(
        desk, monkeypatch, record):
    monkeypatch.setenv("RALPHD_LABEL_PREFIX", "acme")
    assert desk.cli(*start_argv(desk, True)).returncode == 0
    shutil.rmtree(desk.rdir())
    desk.rdir().mkdir()
    if record == "missing":
        (desk.cdir() / "launch.json").unlink()
    desk.mark("exited")
    held = files(desk)
    seen = record_reads_and_docker_calls(monkeypatch, desk)

    result = desk.cli("resume", "my-run")

    assert seen[:2] == ["inspect", "record"], seen
    if record == "intact":
        assert result.returncode == 0, result.stderr
        return
    assert result.returncode == 2, result.stderr
    assert "no intact launch record" in result.stderr and "is empty" in result.stderr
    assert files(desk) == held and set(seen) == {"inspect", "record"}


@pytest.mark.parametrize("intact", [True, False], ids=["record", "no-record"])
@pytest.mark.parametrize("refusal", ["still running", "label prefix of run my-run is not known"],
                         ids=["running", "prefix-record"])
def test_an_established_run_under_another_prefix_is_still_refused_with_5(desk, monkeypatch,
                                                                         refusal, intact):
    monkeypatch.setenv("RALPHD_LABEL_PREFIX", "acme")
    assert desk.cli(*start_argv(desk, False)).returncode == 0
    if not intact:
        (desk.cdir() / "launch.json").unlink()
    if refusal.startswith("label"):  # lost, and no container settles it
        (desk.cdir() / "namespace.json").unlink()
    else:
        desk.mark("running")
    held, runs = files(desk), desk.calls("run")

    result = desk.cli("resume", "my-run")

    assert result.returncode == 5 and refusal in result.stderr, result.stderr
    assert files(desk) == held and desk.calls("run") == runs and not desk.calls("rm ")


def test_a_running_container_is_refused_with_5_although_the_job_emptied_its_run_directory(desk):
    """The run's own container shows that it was launched, whatever records are left."""
    assert desk.cli(*start_argv(desk, False)).returncode == 0
    shutil.rmtree(desk.rdir())
    desk.rdir().mkdir()
    (desk.cdir() / "launch.json").unlink()
    desk.mark("running")
    held, runs = files(desk), desk.calls("run")

    result = desk.cli("resume", "my-run")

    assert result.returncode == 5 and "still running" in result.stderr, result.stderr
    assert files(desk) == held and desk.calls("run") == runs and not desk.calls("rm ")


def test_a_resume_that_found_no_config_directory_to_lock_exits_2(desk, monkeypatch):
    """`start` had made the run directory only. By the time the resume checks, that `start` has
    written its records, but the resume holds no lock."""
    desk.rdir().mkdir(parents=True)
    desk.mark("exited")
    started = []
    around_the_first_lock(monkeypatch, after=lambda: started.append(
        output_of(desk.spawn(*start_argv(desk, False)))))

    result = desk.cli("resume", "my-run")

    [(code, err)] = started
    assert code == 0, err
    assert result.returncode == 2, result.stderr
    assert "no intact launch record" in result.stderr and "is under way" in result.stderr
    assert len(desk.calls("run")) == 1, "the start's only"


@pytest.mark.parametrize("fails", [False, True], ids=["up", "failed"])
def test_a_start_that_waited_for_another_start_of_the_id_is_refused(desk, monkeypatch, fails):
    """Both found the id free. The second one leaves alone what the first one made."""
    if fails:
        desk.hook("on-run", "echo no-room >&2; exit 125")
    others = []
    around_the_first_lock(monkeypatch, before=lambda: others.append(
        output_of(desk.spawn(*start_argv(desk, False)))))

    result = desk.cli(*start_argv(desk, False))

    [(code, err)] = others
    assert code == (1 if fails else 0), err
    assert result.returncode == 2, result.stderr
    assert "run my-run already exists" in result.stderr
    assert len(desk.calls("run")) == 1
    for left in (desk.rdir() / "host.json", desk.cdir() / "launch.json"):
        assert left.exists() == (not fails)


def test_a_resume_of_a_run_whose_directory_was_deleted_finds_no_run(desk):
    assert desk.cli(*start_argv(desk, False)).returncode == 0
    shutil.rmtree(desk.rdir())
    before = desk.calls()

    result = desk.cli("resume", "my-run")

    assert result.returncode == 3 and "run my-run not found" in result.stderr, result.stderr
    assert desk.calls() == before
    assert desk.cdir().exists() and not lock_file(desk).exists()


@pytest.mark.parametrize("holder", ["start", "resume"])
def test_the_launch_lock_is_taken_before_the_callbacks_one(desk, holder):
    if holder == "resume":
        assert desk.cli(*start_argv(desk, True)).returncode == 0
        desk.mark("exited")
    before = len(desk.calls())
    with desk.store.try_lock_process(), desk.store.launch_lock(desk.run()):
        child = desk.spawn(*(start_argv(desk, True) if holder == "start"
                             else ["resume", "my-run"]))
        wait_until_blocked(child)
        assert lock_is_held(lock_file(desk))
        assert not [c for c in desk.calls()[before:] if c.startswith(("inspect", "run "))]
    code, err = output_of(child)

    assert code == 0, err


@contextlib.contextmanager
def held_by_another(path: Path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def test_a_refused_resume_leaves_no_lock_file(desk):
    assert desk.cli(*start_argv(desk, False)).returncode == 0
    assert not lock_file(desk).exists()
    desk.mark("running")

    result = desk.cli("resume", "my-run")

    assert result.returncode == 5, result.stderr
    assert not lock_file(desk).exists()


def test_a_resume_gives_up_on_a_lock_held_past_the_limit(desk, monkeypatch):
    assert desk.cli(*start_argv(desk, True)).returncode == 0
    desk.mark("exited")
    before = desk.calls()
    job = (desk.cdir() / "job.yaml").read_bytes()
    launches = desk.launches()
    monkeypatch.setattr(state, "LAUNCH_LOCK_LIMIT_S", 0.05)

    with held_by_another(lock_file(desk)):
        result = desk.cli("resume", "my-run", "--iterations", "+3")

    assert result.returncode == 5, result.stderr
    assert "another launch of run my-run holds its launch lock" in result.stderr
    assert "try again when that ends" in result.stderr
    assert desk.calls() == before, "nothing was asked before the lock"
    assert (desk.cdir() / "job.yaml").read_bytes() == job
    assert desk.launches() == launches


def test_a_start_gives_up_on_a_lock_held_past_the_limit(desk, monkeypatch):
    """A config directory left by a deleted run of the id, whose lock another process holds."""
    desk.cdir().mkdir(parents=True)
    monkeypatch.setattr(state, "LAUNCH_LOCK_LIMIT_S", 0.05)

    with held_by_another(lock_file(desk)):
        result = desk.cli(*start_argv(desk, False))

    assert result.returncode == 5, result.stderr
    assert "holds its launch lock" in result.stderr
    assert not desk.calls("run")
    assert not (desk.cdir() / "launch.json").exists()


@pytest.mark.parametrize("holder", ["start", "resume"])
def test_the_lock_is_free_while_the_run_is_followed(desk, monkeypatch, holder):
    if holder == "resume":
        assert desk.cli(*start_argv(desk, False)).returncode == 0
        desk.mark("exited")
    held: list[bool] = []
    monkeypatch.setattr(cli_main, "_follow_to_the_end",
                        lambda args, run_id: held.append(lock_is_held(lock_file(desk))))
    monkeypatch.setattr(cli_main, "_no_detach_exit_code", lambda *a: 0)

    argv = start_argv(desk, False) if holder == "start" else ["resume", "my-run"]
    result = desk.cli(*argv, "--no-detach")

    assert result.returncode == 0, result.stderr
    assert held == [False]


@pytest.mark.parametrize("holder", ["start", "resume"])
def test_the_lock_is_held_until_host_json_is_written(desk, monkeypatch, holder):
    if holder == "resume":
        assert desk.cli(*start_argv(desk, False)).returncode == 0
        desk.mark("exited")
    held: list[bool] = []
    write = cli_main.write_in_run_dir

    def noting(rdir, name, *args, **kwargs):
        if name == "host.json":
            held.append(lock_is_held(lock_file(desk)))
        return write(rdir, name, *args, **kwargs)

    monkeypatch.setattr(cli_main, "write_in_run_dir", noting)
    argv = start_argv(desk, False) if holder == "start" else ["resume", "my-run"]

    result = desk.cli(*argv)

    assert result.returncode == 0, result.stderr
    assert held == [True]
    assert not lock_is_held(lock_file(desk))


# -- automatic resume (`doctor --fix`) ----------------------------------------

def dangling(desk: Desk, run_id: str = "my-run") -> None:
    """The run is recorded running; the docker script's container has exited."""
    desk.mark("exited")
    (desk.rdir(run_id) / "status.json").write_text(json.dumps({"state": "running"}))


def swept(child) -> tuple[dict, str]:
    """What a `doctor --fix --json` child says of its sweep."""
    out, err = child.communicate(timeout=wait_bound())
    assert out, err
    return json.loads(out)["autoResume"], err


@pytest.mark.parametrize("mark", ["running", "exited"], ids=["up", "exits-at-once"])
@pytest.mark.parametrize("registered", [True, False], ids=["registered", "unregistered"])
def test_a_resume_waits_for_automatic_resume_and_checks_afresh(desk, registered, mark):
    assert desk.cli(*start_argv(desk, registered)).returncode == 0
    dangling(desk)
    with desk.store.try_lock_process():  # the children start no process
        held = desk.hold("on-run")
        # the job container's `run -d` only: `doctor`'s own probes are `run --rm`
        desk.hook("on-run", f'if [ "$2" = -d ]; then {(desk.dir / "on-run").read_text().strip()}; '
                            f"touch '{desk.dir / mark}'; fi")
        first = desk.spawn("--json", "doctor", "--fix")
        desk.marked(held)
        second = desk.spawn("resume", "my-run")
        wait_until_blocked(second, lock_file(desk))
        desk.release()
        sweep, first_err = swept(first)
        code, err = output_of(second)

    assert sweep["resumed"] == ["my-run"], first_err
    if mark == "running":
        assert code == 5 and "still running" in err, err
        assert len(desk.calls("run -d")) == 2, "the start's and the sweep's"
    else:  # nothing runs: only the lock kept it out, and it then resumes
        assert code == 0, err
        assert len(desk.calls("run -d")) == 3


def test_automatic_resume_does_not_wait_for_a_held_lock_and_goes_on(desk):
    for run_id in ("my-run", "other-run"):
        argv = ["start", "--prd", str(desk.prd), "--llm", "none", "--run-id", run_id]
        assert desk.cli(*argv).returncode == 0
        dangling(desk, run_id)

    with held_by_another(lock_file(desk)):  # my-run's, which the sweep comes to first
        # a sweep that waited would not end within the bound: the lock is not given up
        sweep, err = swept(desk.spawn("--json", "doctor", "--fix"))

    assert sweep["busy"] == ["my-run"], err
    assert sweep["resumed"] == ["other-run"] and sweep["failed"] == [], err
    assert not (desk.rdir() / "auto-resume.json").exists()
    assert len(desk.calls("run -d")) == 3, "the two starts and other-run's resume"


def test_the_report_names_a_busy_run(desk):
    assert desk.cli(*start_argv(desk, False)).returncode == 0
    dangling(desk)

    with held_by_another(lock_file(desk)):
        result = desk.cli("doctor", "--fix")

    assert "not auto-resumed: busy" in result.stdout, result.stdout
    assert "0 failed, 1 busy" in result.stdout
